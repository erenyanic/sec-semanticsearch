"""
Unit tests for TaskManager worker internals.

Covers the previously untested static/internal methods:
    - per_form_count() — the listing count per form
    - _rollback() — success and error tolerance
    - _push() — WebSocket message queuing
    - _execute() — a cancel at a moment when the ingest loop does not look,
      and a full store
"""

from datetime import date
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from sec_semantic_search.api.tasks import TaskManager, TaskState
from sec_semantic_search.config import EMBEDDING_DIMENSION, get_settings
from sec_semantic_search.core.exceptions import DatabaseError, FetchError
from sec_semantic_search.core.types import (
    Chunk,
    ContentType,
    FilingIdentifier,
    IngestResult,
    Segment,
)
from sec_semantic_search.database import ChromaDBClient
from sec_semantic_search.ingest import FilingPrefetcher, per_form_count
from sec_semantic_search.ingest.runner import store_processed_filing
from sec_semantic_search.pipeline import ProcessedFiling
from sec_semantic_search.pipeline.fetch import FilingInfo
from tests.helpers import make_task_info

# -----------------------------------------------------------------------
# per_form_count() — shared by the CLI and the API
# -----------------------------------------------------------------------


class TestPerFormCount:
    """per_form_count() determines how many filings to list per form."""

    def test_per_form_with_count(self):
        assert per_form_count("per_form", 3, has_filters=False) == 3

    def test_per_form_without_count(self):
        """per_form mode without count falls through to default (1)."""
        assert per_form_count("per_form", None, has_filters=False) == 1

    def test_latest_with_filters_no_count(self):
        """With date filters active and no explicit count, list all matching."""
        assert per_form_count("latest", None, has_filters=True) is None

    def test_latest_with_explicit_count(self):
        """Explicit count should be used even in 'latest' mode."""
        assert per_form_count("latest", 5, has_filters=False) == 5
        assert per_form_count("latest", 5, has_filters=True) == 5

    def test_default_returns_one(self):
        """No filters, no count, 'latest' mode → default to 1."""
        assert per_form_count("latest", None, has_filters=False) == 1


# -----------------------------------------------------------------------


# -----------------------------------------------------------------------
# _rollback()
# -----------------------------------------------------------------------


@pytest.fixture
def manager():
    """TaskManager with all dependencies mocked."""
    with patch.object(TaskManager, "_start_cleanup_timer"):
        mgr = TaskManager(
            registry=MagicMock(),
            chroma=MagicMock(),
            fetcher=MagicMock(),
            orchestrator=MagicMock(),
        )
    return mgr


class TestRollback:
    """_rollback() cleans up partially stored filings on cancel."""

    def test_rollback_deletes_stored_accessions(self, manager):
        info = make_task_info(state=TaskState.RUNNING)
        info._stored_accessions = ["ACC-001", "ACC-002"]

        manager._rollback(info)

        assert manager._chroma.delete_filing.call_count == 2
        assert manager._registry.remove_filing.call_count == 2
        manager._chroma.delete_filing.assert_any_call("ACC-001")
        manager._chroma.delete_filing.assert_any_call("ACC-002")
        manager._registry.remove_filing.assert_any_call("ACC-001")
        manager._registry.remove_filing.assert_any_call("ACC-002")

    def test_rollback_clears_accessions_list(self, manager):
        info = make_task_info(state=TaskState.RUNNING)
        info._stored_accessions = ["ACC-001"]

        manager._rollback(info)

        assert info._stored_accessions == []

    def test_rollback_empty_list_is_noop(self, manager):
        info = make_task_info(state=TaskState.RUNNING)
        info._stored_accessions = []

        manager._rollback(info)

        manager._chroma.delete_filing.assert_not_called()
        manager._registry.remove_filing.assert_not_called()

    def test_rollback_tolerates_database_error(self, manager):
        """If one rollback fails, it should still attempt the rest."""
        info = make_task_info(state=TaskState.RUNNING)
        info._stored_accessions = ["ACC-001", "ACC-002"]

        manager._chroma.delete_filing.side_effect = [
            DatabaseError("fail"),
            None,
        ]

        # Should not raise — errors are logged, not propagated.
        manager._rollback(info)
        assert manager._chroma.delete_filing.call_count == 2

    def test_rollback_chromadb_first_then_sqlite(self, manager):
        """Rollback must follow the same order as store: ChromaDB then SQLite."""
        info = make_task_info(state=TaskState.RUNNING)
        info._stored_accessions = ["ACC-001"]

        call_order = []
        manager._chroma.delete_filing.side_effect = lambda acc: call_order.append(("chroma", acc))
        manager._registry.remove_filing.side_effect = lambda acc: call_order.append(
            ("registry", acc)
        )

        manager._rollback(info)

        assert call_order == [("chroma", "ACC-001"), ("registry", "ACC-001")]


# -----------------------------------------------------------------------
# _push()
# -----------------------------------------------------------------------


class TestPush:
    """_push() puts messages on the task's async queue for WebSocket streaming."""

    def test_message_placed_on_queue(self, manager):
        info = make_task_info()
        message = {"type": "step", "step": "Parsing"}

        manager._push(info, message)

        assert not info._message_queue.empty()
        assert info._message_queue.get_nowait() == {**message, "seq": 1}
        assert message == {"type": "step", "step": "Parsing"}  # caller's dict untouched

    def test_seq_increments_per_task(self, manager):
        first, second = make_task_info(task_id="a" * 12), make_task_info(task_id="b" * 12)
        manager._push(first, {"type": "step"})
        manager._push(first, {"type": "step"})
        manager._push(second, {"type": "step"})

        assert [first._message_queue.get_nowait()["seq"] for _ in range(2)] == [1, 2]
        assert second._message_queue.get_nowait()["seq"] == 1
        assert first._seq == 2

    def test_multiple_messages_fifo(self, manager):
        info = make_task_info()
        manager._push(info, {"type": "step", "step": "Parsing"})
        manager._push(info, {"type": "step", "step": "Embedding"})
        manager._push(info, {"type": "completed", "results": []})

        msgs = []
        while not info._message_queue.empty():
            msgs.append(info._message_queue.get_nowait())

        assert [m["type"] for m in msgs] == ["step", "step", "completed"]


@pytest.mark.security
@pytest.mark.decision("D65")
class TestACancelIsNeverMissed:
    """Disabling or deleting an account counts on it, wherever the worker is."""

    FILINGS = [
        FilingInfo("AAPL", "10-K", date(2024, 11, 1), f"0000320193-24-00000{i}", "Apple")
        for i in (1, 2)
    ]

    @pytest.fixture
    def info(self, manager):
        manager._registry.get_existing_accessions.return_value = set()
        manager._registry.count.return_value = 0
        manager._registry.register_filing_if_new.return_value = True
        manager._fetcher.list_available.return_value = self.FILINGS
        info = make_task_info(form_types=["10-K"], state=TaskState.RUNNING)
        yield info
        assert (info.state, info.error) == (TaskState.CANCELLED, None)

    @pytest.mark.parametrize("failing", [True, False])
    def test_during_a_listing_that_finds_nothing(self, manager, info, failing):
        def listing(*_args, **_kwargs):
            manager._cancel(info)
            if failing:
                raise FetchError("no answer")
            return []

        manager._fetcher.list_available.side_effect = listing
        manager._execute(info)
        manager._fetcher.fetch_filing_content.assert_not_called()

    def test_during_the_last_filing_which_then_fails(self, manager, info):
        """What the task stored before is rolled back all the same."""
        first, last = self.FILINGS

        def take(_prefetcher, filing):
            if filing is last:
                manager._cancel(info)
                raise FetchError("no answer")
            return filing.to_identifier(), "<html></html>"

        manager._orchestrator.process_filing.side_effect = lambda filing_id, *_, **__: MagicMock(
            filing_id=filing_id, segments=[]
        )
        with patch.object(FilingPrefetcher, "take", autospec=True, side_effect=take):
            manager._execute(info)
        manager._chroma.store_filing.assert_called_once()
        manager._chroma.delete_filing.assert_called_once_with(first.accession_number)
        manager._registry.remove_filing.assert_called_once_with(first.accession_number)


def _processed(filing_id: FilingIdentifier) -> ProcessedFiling:
    """A filing of one chunk, as the pipeline returns it."""
    part = {"path": "Part I", "content_type": ContentType.TEXT, "content": "Text."}
    return ProcessedFiling(
        filing_id=filing_id,
        segments=[Segment(**part, filing_id=filing_id, segment_index=0)],
        chunks=[Chunk(**part, filing_id=filing_id, chunk_index=0, segment_index=0)],
        embeddings=np.ones((1, EMBEDDING_DIMENSION), dtype=np.float32),
        ingest_result=IngestResult(filing_id, 1, 1, 0.1),
    )


@pytest.mark.security
@pytest.mark.decision("D128", "D3")
class TestAFullStore:
    """An ingest at the filing limit stops. It never deletes a filing to make room.

    Deleting filings is for admins only, and every user may ingest.
    """

    FILINGS = [
        FilingInfo("AAPL", "10-K", date(2024, 11, i), f"0000320193-24-00000{i}", "Apple")
        for i in (1, 2, 3)
    ]

    @pytest.mark.parametrize("free", [0, 1])
    def test_the_task_fails_and_every_stored_filing_stays(
        self, manager, registry, tmp_chroma_path, monkeypatch, free
    ):
        """On the real stores, full at the start or filled by the task's first filing."""
        chroma = ChromaDBClient(tmp_chroma_path)
        monkeypatch.setattr(manager, "_registry", registry)
        monkeypatch.setattr(manager, "_chroma", chroma)
        old = [
            FilingIdentifier("MSFT", "10-K", date(2023, 1, i), f"0000789019-23-00000{i}")
            for i in (1, 2)
        ]
        for filing_id in old:
            store_processed_filing(_processed(filing_id), registry=registry, chroma=chroma)
        monkeypatch.setattr(get_settings().database, "max_filings", len(old) + free)

        manager._fetcher.list_available.return_value = self.FILINGS
        manager._fetcher.fetch_filing_content.side_effect = lambda filing: (
            filing.to_identifier(),
            "<html></html>",
        )
        manager._orchestrator.process_filing.side_effect = lambda filing_id, *_, **__: _processed(
            filing_id
        )
        info = make_task_info(form_types=["10-K"], state=TaskState.RUNNING)

        manager._execute(info)

        assert info.state == TaskState.FAILED
        assert "Filing limit exceeded" in info.error
        kept = {f.accession_number for f in [*old, *self.FILINGS[:free]]}
        assert {f.accession_number for f in registry.list_filings()} == kept
        assert chroma.collection_count() == len(kept)
        messages = []
        while not info._message_queue.empty():
            messages.append(info._message_queue.get_nowait()["type"])
        assert messages.count("filing_done") == free
        assert messages[-1] == "failed"
        assert set(messages) <= {"step", "filing_done", "failed"}
