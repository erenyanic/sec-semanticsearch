"""
The EDGAR identity in the API: the profile's routes, and the ingest that runs
under it in today's in-memory runner (D68, D128).

An app of its own with real accounts, a real column key and the real task
manager; only SEC, the model and ChromaDB are stand-ins. How the identity is
stored is in ``tests/unit/test_edgar_identity.py``.
"""

import json
import logging
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import edgar
import pytest
from fastapi.testclient import TestClient
from psycopg_pool import PoolTimeout

from sec_semantic_search.api.app import create_app
from sec_semantic_search.api.tasks import TaskManager, TaskState
from sec_semantic_search.config import get_settings
from sec_semantic_search.core import FetchError
from sec_semantic_search.core.types import FilingIdentifier, IngestResult
from sec_semantic_search.database.rate_counters import RateCounters
from sec_semantic_search.identity import EdgarIdentity, EdgarIdentityStore, TokenStore
from sec_semantic_search.ingest import IngestCancelled
from sec_semantic_search.pipeline import FilingFetcher, fetch
from sec_semantic_search.pipeline.fetch import FilingInfo
from tests.helpers import ADMIN, make_task_info
from tests.postgres import until

pytestmark = [pytest.mark.security, pytest.mark.decision("D68")]

PASSWORD = "correct horse battery"
OWN = "https://testserver"
PROFILE = "/api/profile/edgar-identity"
JANE = {"name": "Jane Q. Doe", "email": "jane.doe@example.com"}
JOHN = {"name": "John Roe", "email": "john@example.org"}
NONE = {"name": None, "email": None}
SERVER = ("Server Name", "server@example.net")
#: Parts of every identity here; none may show up where it does not belong.
SECRETS = ("Jane Q", "jane.doe", "John Roe", "john@", *SERVER)


class Sec:
    """Stands in for ``edgar.Company``: one 10-K per ticker.

    ``asked`` holds the identity edgartools would have sent with each request.
    """

    def __init__(self) -> None:
        self.asked: list[tuple[str, str, str]] = []
        self.numbers = {}

    def company(self, ticker: str):
        def request(kind: str):
            self.asked.append((kind, ticker, edgar.get_identity()))

        def get_filings(**_kwargs):
            request("list")
            number = self.numbers.setdefault(ticker, len(self.numbers) + 1)
            return [
                SimpleNamespace(
                    form="10-K",
                    filing_date=date(2024, 11, 1),
                    accession_no=f"0000320193-24-{number:06d}",
                    company=ticker,
                    html=lambda: request("fetch") or "<html></html>",
                )
            ]

        return SimpleNamespace(get_filings=get_filings, not_found=False)

    def identities(self, ticker: str) -> list[tuple[str, str]]:
        return [(kind, identity) for kind, asked, identity in self.asked if asked == ticker]


@pytest.fixture
def sec(monkeypatch) -> Sec:
    sec = Sec()
    monkeypatch.setattr(fetch, "Company", sec.company)
    monkeypatch.setenv("EDGAR_IDENTITY", "")  # put back after the test
    monkeypatch.setattr(get_settings().edgar, "identity_name", SERVER[0])
    monkeypatch.setattr(get_settings().edgar, "identity_email", SERVER[1])
    return sec


def _processed(filing_id: FilingIdentifier, _html: str, **_kwargs):
    result = IngestResult(filing_id=filing_id, segment_count=0, chunk_count=0, duration_seconds=0.1)
    return MagicMock(filing_id=filing_id, chunks=[], segments=[], ingest_result=result)


@pytest.fixture
def api(accounts, edgar_identities, registry, sec, monkeypatch):
    settings = get_settings().api
    for bucket in ("search", "ingest", "delete", "general"):
        monkeypatch.setattr(settings, f"rate_limit_{bucket}", 0)
    app = create_app()
    app.state.accounts = accounts
    app.state.edgar_identities = edgar_identities
    app.state.tokens = TokenStore(accounts._pool)
    app.state.rate_counters = RateCounters(accounts._pool)
    app.state.registry = registry
    for name in ("chroma", "search_engine", "embedder"):
        setattr(app.state, name, MagicMock())
    app.state.chroma.collection_count.return_value = 0
    app.state.search_engine.search.return_value = []
    orchestrator = MagicMock()
    orchestrator.process_filing.side_effect = _processed
    app.state.task_manager = TaskManager(
        registry=registry,
        chroma=app.state.chroma,
        fetcher=FilingFetcher(),
        orchestrator=orchestrator,
    )
    yield app
    app.state.task_manager.shutdown()


def signed_in(api, name: str) -> TestClient:
    client = TestClient(api, base_url=OWN, headers={"origin": OWN}, raise_server_exceptions=False)
    answer = client.post("/api/auth/sign-in", json={"username": name, "password": PASSWORD})
    assert answer.status_code == 200, answer.text
    return client


@pytest.fixture
def admin(api, accounts) -> TestClient:
    accounts.set_password(accounts.create_first_admin("jane").token, PASSWORD)
    return signed_in(api, "jane")


@pytest.fixture
def john(api, admin, accounts) -> TestClient:
    accounts.set_password(accounts.invite("john", "user").token, PASSWORD)
    return signed_in(api, "john")


@pytest.fixture
def log(caplog):
    """Every line any library logs, down to DEBUG."""
    ours, root = logging.getLogger("sec_semantic_search"), logging.getLogger()
    levels = ours.level, root.level
    ours.addHandler(caplog.handler)
    ours.setLevel(logging.DEBUG)
    root.setLevel(logging.DEBUG)
    yield lambda: caplog.text
    ours.setLevel(levels[0])
    root.setLevel(levels[1])
    ours.removeHandler(caplog.handler)


def error(response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]


def ingest(client: TestClient, *tickers: str, route: str = "batch", **headers):
    return client.post(f"/api/ingest/{route}", json={"tickers": tickers}, headers=headers)


def finished(api, response):
    assert response.status_code == 202, response.text
    info = api.state.task_manager._tasks[response.json()["task_id"]]
    assert until(lambda: info.completed_at is not None and info.edgar_identity is None)
    return info


class TestTheProfile:
    def test_set_edit_and_delete(self, john):
        assert john.get(PROFILE).json() == NONE
        assert john.post(PROFILE, json=JOHN).status_code == 204
        assert john.get(PROFILE).json() == JOHN
        edited = JOHN | {"name": "J. Roe"}
        assert john.post(PROFILE, json=edited).status_code == 204
        assert john.get(PROFILE).json() == edited
        assert john.delete(PROFILE).status_code == 204
        assert john.delete(PROFILE).status_code == 204
        assert john.get(PROFILE).json() == NONE

    def test_nobody_reaches_another_s(self, api, admin, john):
        """No parameter names an account, so the caller's own is the only one."""
        john.post(PROFILE, json=JOHN)
        assert admin.get(f"{PROFILE}?user_id=2&account_id=2").json() == NONE
        admin.post(PROFILE, json=JANE | {"user_id": 2, "account_id": 2, "id": 2})
        admin.delete(f"{PROFILE}?user_id=2")
        assert (admin.get(PROFILE).json(), john.get(PROFILE).json()) == (NONE, JOHN)

    def test_an_admin_sees_only_whether_it_is_set(self, admin, john):
        john.post(PROFILE, json=JOHN)
        answer = admin.get("/api/users/")
        seen = {user["username"]: user["edgar_identity_set"] for user in answer.json()["users"]}
        assert seen == {"jane": False, "john": True}
        assert not any(secret in answer.text for secret in SECRETS)

    @pytest.mark.parametrize(
        ("body", "refusal"),
        [
            ({"name": "I\u015f\u0131k Doe", "email": JOHN["email"]}, (400, "edgar_name_refused")),
            ({"name": "Doe\r\nX-Y: z", "email": JOHN["email"]}, (400, "edgar_name_refused")),
            ({"name": "Doe \ud800", "email": JOHN["email"]}, (422, "invalid_request")),
            ({"name": JOHN["name"], "email": "not-an-address"}, (400, "edgar_email_refused")),
            ({"name": JOHN["name"]}, (422, "invalid_request")),
            ({"name": JOHN["name"], "email": None}, (422, "invalid_request")),
            ({"name": "Doe" * 1000, "email": JOHN["email"]}, (422, "invalid_request")),
        ],
    )
    def test_a_refused_value_is_not_repeated_and_changes_nothing(self, john, body, refusal):
        john.post(PROFILE, json=JANE)
        # As a client can write it: a lone surrogate is an escape in JSON.
        headers = {"content-type": "application/json"}
        answer = john.post(PROFILE, content=json.dumps(body).encode(), headers=headers)
        assert error(answer) == refusal
        assert "Doe" not in answer.text and "not-an" not in answer.text
        assert "John" not in answer.text and "john@" not in answer.text
        assert john.get(PROFILE).json() == JANE

    def test_one_that_cannot_be_read_can_be_replaced(self, john, registry_database, log):
        john.post(PROFILE, json=JOHN)
        with registry_database.superuser() as conn:
            conn.execute("UPDATE users SET edgar_name = 'damaged' WHERE edgar_name IS NOT NULL")
        for answer in (john.get(PROFILE), ingest(john, "AAPL")):
            assert error(answer) == (500, "edgar_identity_unreadable")
            assert "Enter it again" in answer.json()["message"]
            assert "damaged" not in answer.text and "users." not in answer.text
        assert "users.edgar_name cannot be read" in log()
        assert john.post(PROFILE, json=JOHN).status_code == 204
        assert john.get(PROFILE).json() == JOHN


@pytest.mark.decision("D128")
class TestTheIngest:
    @pytest.mark.parametrize("route", ["add", "batch"])
    def test_runs_under_the_submitter_s_own(self, api, admin, john, sec, route):
        """Listing and fetch; never the server's, nor what a client sends in a header."""
        admin.post(PROFILE, json=JANE)
        john.post(PROFILE, json=JOHN)
        headers = {"X-Edgar-Name": "Somebody", "X-Edgar-Email": "some@body.example"}
        first = finished(api, ingest(admin, "AAPL", route=route, **headers))
        second = finished(api, ingest(john, "MSFT", route=route, **headers))
        assert (first.state, second.state) == (TaskState.COMPLETED, TaskState.COMPLETED)
        assert len(first.results) == len(second.results) == 1
        for ticker, person in (("AAPL", JANE), ("MSFT", JOHN)):
            asked = sec.identities(ticker)
            assert {kind for kind, _ in asked} == {"list", "fetch"}
            assert {identity for _, identity in asked} == {f"{person['name']} {person['email']}"}
        assert admin.get("/api/filings/").json()["total"] == 2

    def test_two_at_once_do_not_mix(self, api, admin, john, sec):
        admin.post(PROFILE, json=JANE)
        john.post(PROFILE, json=JOHN)
        started = [ingest(admin, "A", "B", "C"), ingest(john, "X", "Y", "Z")]
        for response in started:
            assert finished(api, response).state == TaskState.COMPLETED
        for tickers, person in (("ABC", JANE), ("XYZ", JOHN)):
            asked = {identity for t in tickers for _, identity in sec.identities(t)}
            assert asked == {f"{person['name']} {person['email']}"}

    @pytest.mark.parametrize("route", ["add", "batch"])
    def test_refused_without_one(self, api, john, sec, route):
        """Also with a server identity set, and with one in the headers."""
        headers = {"X-Edgar-Name": JOHN["name"], "X-Edgar-Email": JOHN["email"]}
        answer = ingest(john, "AAPL", route=route, **headers)
        assert error(answer) == (409, "edgar_identity_required")
        assert "under your account" in answer.json()["hint"]
        assert not any(secret in answer.text for secret in SECRETS)
        assert api.state.task_manager.list_tasks(ADMIN) == [] and sec.asked == []

    def test_a_change_during_the_ingest_counts_for_the_next(self, api, john, sec):
        """What the user sent with is what they had when they started."""
        john.post(PROFILE, json=JOHN)
        gpu = api.state.task_manager._gpu_semaphore
        gpu.acquire()
        started = ingest(john, "AAPL")
        john.delete(PROFILE)
        gpu.release()
        assert finished(api, started).state == TaskState.COMPLETED
        assert {i for _, i in sec.identities("AAPL")} == {f"{JOHN['name']} {JOHN['email']}"}
        assert error(ingest(john, "MSFT")) == (409, "edgar_identity_required")

    def test_an_outage_is_not_a_missing_identity(self, api, john):
        """Otherwise the user would be told to enter it again (D74)."""
        pool = MagicMock()
        pool.connection.side_effect = PoolTimeout("no connection")
        api.state.edgar_identities = EdgarIdentityStore(pool, MagicMock())
        assert error(ingest(john, "AAPL")) == (503, "database_unavailable")
        assert error(john.get(PROFILE)) == (503, "database_unavailable")

    def test_non_ingest_routes_do_not_require_identity(self, john):
        assert john.get("/api/status/").status_code == 200
        assert "edgar" not in john.get("/api/status/").text
        assert john.get("/api/filings/").status_code == 200
        assert john.get("/api/ingest/tasks").status_code == 200
        search = john.post("/api/search/", json={"query": "supply chain risk"})
        assert search.status_code == 200


class TestNothingElseHoldsIt:
    def test_no_log_line_and_no_answer(self, api, admin, john, log, registry_database):
        """Set, read, used, refused, deleted; at every level, from every library."""
        john.post(PROFILE, json=JOHN)
        info = finished(api, ingest(john, "AAPL"))
        john.post(PROFILE, json=JOHN | {"email": "john@ here"})
        answers = [
            john.get("/api/ingest/tasks"),
            john.get(f"/api/ingest/tasks/{info.task_id}"),
            admin.get("/api/users/"),
        ]
        john.delete(PROFILE)
        assert "edgar_identity_set" in log() and "edgar_identity_deleted" in log()
        for text in (log(), repr(info), *(answer.text for answer in answers)):
            assert not any(secret in text for secret in SECRETS)
        with registry_database.superuser() as conn:
            history = conn.execute("SELECT task_history::text FROM task_history").fetchall()
        assert not any(secret in str(history) for secret in SECRETS)

    def test_set_identity_does_not_log_email(self):
        with (
            patch("sec_semantic_search.pipeline.fetch.logger") as logger,
            patch("sec_semantic_search.pipeline.fetch.set_identity"),
        ):
            FilingFetcher().set_identity("Sensitive Name", "sensitive@email.com")
        assert logger.method_calls
        assert "ensitive" not in str(logger.method_calls)

    def test_configure_identity_does_not_log_email(self, sec):
        """The CLI's, from the settings."""
        with (
            patch("sec_semantic_search.pipeline.fetch.logger") as logger,
            patch("sec_semantic_search.pipeline.fetch.set_identity") as set_identity,
        ):
            FilingFetcher()
        set_identity.assert_called_once_with(" ".join(SERVER))
        assert logger.method_calls
        assert not any(part in str(logger.method_calls) for part in SERVER)


@pytest.fixture
def manager():
    manager = TaskManager(
        registry=MagicMock(), chroma=MagicMock(), fetcher=MagicMock(), orchestrator=MagicMock()
    )
    yield manager
    manager.shutdown()


@pytest.mark.decision("D128")
class TestTheRunner:
    """edgartools has one identity per process, so each request sets it again."""

    def test_run_with_edgar_identity_applies_the_task_s_first(self, manager):
        info = make_task_info()
        info.edgar_identity = EdgarIdentity("Session User", "session@example.com")
        calls: list[object] = []
        manager._fetcher.set_identity.side_effect = lambda *identity: calls.append(
            (manager._edgar_lock.locked(), identity)
        )
        result = manager._run_with_edgar_identity(
            info, lambda: calls.append((manager._edgar_lock.locked(), "operation")) or "ok"
        )
        assert result == "ok"
        # Under one lock from the first to the second: another task's request
        # in between would change whose name this one goes out under.
        assert calls == [
            (True, ("Session User", "session@example.com")),
            (True, "operation"),
        ]

    def test_an_ended_task_asks_for_nothing_more(self, manager):
        """A late prefetch would otherwise go out under whoever came last."""
        info = make_task_info()
        info.edgar_identity = None
        operation = MagicMock()
        with pytest.raises(FetchError):
            manager._run_with_edgar_identity(info, operation)
        operation.assert_not_called()
        manager._fetcher.set_identity.assert_not_called()

    @pytest.mark.decision("D65")
    def test_a_cancelled_task_ends_as_cancelled(self, manager):
        """Its identity is gone already: that is no failure, and nothing is asked."""
        info = make_task_info()
        operation = MagicMock()
        manager._cancel(info)
        assert info.edgar_identity is None
        with pytest.raises(IngestCancelled):
            manager._run_with_edgar_identity(info, operation)
        operation.assert_not_called()
        manager._fetcher.set_identity.assert_not_called()

        # The worker passed its own check just before the cancel.
        info.state = TaskState.RUNNING
        manager._execute(info)
        assert (info.state, info.error) == (TaskState.CANCELLED, None)
        manager._fetcher.list_available.assert_not_called()

    @pytest.mark.parametrize("ending", ["completed", "failed", "cancelled", "cancelled in queue"])
    def test_the_identity_goes_with_the_task(self, manager, ending):
        info = make_task_info()
        if ending == "cancelled in queue":
            info.cancel_event.set()

        def execute(_info):
            assert info.edgar_identity is not None
            if ending == "failed":
                raise RuntimeError("boom")

        with patch.object(manager, "_execute", side_effect=execute) as run:
            manager._run_task(info)
        assert run.called == (ending != "cancelled in queue")
        assert info.edgar_identity is None

    def test_execute_runs_every_edgar_call_under_the_task_identity(self, manager):
        """Listing and every HTML fetch hold the EDGAR lock with this task's
        identity applied (the identity is process-global in edgartools)."""
        registry, fetcher = manager._registry, manager._fetcher
        registry.get_existing_accessions.return_value = set()
        registry.count.return_value = 0
        registry.register_filing_if_new.return_value = True
        info = make_task_info(tickers=["AAPL"], form_types=["10-K"], state=TaskState.RUNNING)
        identity = ("Session User", "session@example.com")
        info.edgar_identity = EdgarIdentity(*identity)

        applied: list[tuple] = []
        seen: list[tuple] = []
        fetcher.set_identity.side_effect = lambda name, email: applied.append((name, email))
        filings = [
            FilingInfo("AAPL", "10-K", date(2024, 11, 1), f"0000320193-24-00000{i}", "Apple")
            for i in (1, 2)
        ]

        def listing(*args, **kwargs):
            seen.append(("list", manager._edgar_lock.locked(), applied[-1]))
            return filings

        def fetch_one(fi):
            seen.append(("fetch", manager._edgar_lock.locked(), applied[-1]))
            return fi.to_identifier(), "<html></html>"

        fetcher.list_available.side_effect = listing
        fetcher.fetch_filing_content.side_effect = fetch_one
        manager._orchestrator.process_filing.side_effect = _processed

        with patch("sec_semantic_search.api.tasks.get_settings") as settings:
            settings.return_value.api.demo_mode = False
            settings.return_value.database.max_filings = 100
            manager._execute(info)

        assert seen == [
            ("list", True, identity),
            ("fetch", True, identity),
            ("fetch", True, identity),
        ]
        assert info.state == TaskState.COMPLETED
