"""
PostgreSQL stopped, nameless and frozen while the API answers requests (D74, S-5.4).

The whole API runs in this process behind a real HTTP server, on the test
server's container, which the tests stop and start
(``TEST_POSTGRES_CONTAINER``, ``tests/postgres.py``). Only the embedding
model is replaced. Nothing else may use the same server meanwhile.

The fault proxy arrives at step 7 (D77).
"""

from __future__ import annotations

import os
import threading
import time
from collections import Counter
from dataclasses import dataclass

import httpx
import numpy as np
import pytest
import uvicorn

from sec_semantic_search.api.session import SESSION_COOKIE
from sec_semantic_search.config import get_settings
from sec_semantic_search.core import IngestResult
from sec_semantic_search.ingest.runner import store_processed_filing
from sec_semantic_search.pipeline.orchestrator import ProcessedFiling
from sec_semantic_search.search import SearchEngine
from tests.postgres import HOST_NAME, host_names, point_settings_at, server_container, until

pytestmark = [pytest.mark.decision("D74"), pytest.mark.security]

OUTAGE_SECONDS = 60.0

#: "Within about 2 s": the 2 s wait plus, at worst, the 1 s connection check.
ANSWER_WITHIN_SECONDS = 3.5

#: How soon after the server accepts connections again requests succeed.
RECOVER_WITHIN_SECONDS = 5.0

KEY = "outage-test-api-key"
PASSWORD = "outage test password"
CLIENTS = 8


@dataclass(frozen=True)
class _Api:
    url: str
    session: str


class _Model:
    """Stands in for the embedding model; every text gets the same vector."""

    def embed_query_for_chromadb(self, query, lock_timeout=None):
        return [[1.0] + [0.0] * 767]


@pytest.fixture
def container():
    """The server's container, running again and ready however the test ends."""
    server = server_container(os.environ)
    yield server
    for command in ("unpause", "start"):
        try:
            server.run(command)
        except Exception:  # noqa: BLE001 - not paused, or already running
            pass
    server.wait_until_ready()


@pytest.fixture
def names(role_database, monkeypatch):
    """The API reaches the server by a name whose lookup a test can make hang."""
    real = role_database.target(role_database.roles.app).host
    with host_names(real, monkeypatch) as names:
        yield names


@pytest.fixture
def api(container, names, role_database, tmp_path, monkeypatch, sample_filing_id, sample_segments):
    """The API with one filing stored, the shared API key required and an admin signed in."""
    from sec_semantic_search.api.app import create_app

    settings = get_settings()
    point_settings_at(role_database, tmp_path, monkeypatch)
    monkeypatch.setattr(settings.database, "host", HOST_NAME)
    monkeypatch.setattr(settings.database, "chroma_path", str(tmp_path / "chroma"))
    monkeypatch.setattr(settings.api, "key", KEY)
    for category in ("search", "ingest", "delete", "general"):
        # Counted, so an outage reaches the limits too, but never reached.
        monkeypatch.setattr(settings.api, f"rate_limit_{category}", 1_000_000)

    app = create_app()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error", lifespan="on")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    assert until(lambda: server.started, timeout=40), "the API did not start"
    try:
        from sec_semantic_search.core.types import Chunk

        state = app.state
        segment = sample_segments[0]
        chunk = Chunk(
            content=segment.content[:60],
            path=segment.path,
            content_type=segment.content_type,
            filing_id=sample_filing_id,
            chunk_index=0,
            segment_index=0,
        )
        assert store_processed_filing(
            ProcessedFiling(
                filing_id=sample_filing_id,
                chunks=[chunk],
                embeddings=np.array(_Model().embed_query_for_chromadb("")),
                ingest_result=IngestResult(
                    filing_id=sample_filing_id,
                    segment_count=len(sample_segments),
                    chunk_count=1,
                    duration_seconds=0.0,
                ),
                segments=sample_segments,
            ),
            registry=state.registry,
            chroma=state.chroma,
        )
        state.search_engine = SearchEngine(
            embedder=_Model(), chroma_client=state.chroma, registry=state.registry
        )
        port = server.servers[0].sockets[0].getsockname()[1]
        accounts = state.accounts
        accounts.set_password(accounts.create_first_admin("jane").token, PASSWORD)
        session = accounts.open_session(accounts.verify_password("jane", PASSWORD))
        yield _Api(f"http://127.0.0.1:{port}", session)
    finally:
        server.should_exit = True
        thread.join(timeout=15)


#: One request per route that reads the database: method, path, body, healthy answer.
REQUESTS = (
    ("GET", "/api/filings/", None, 200),
    ("GET", "/api/filings/0000320193-24-000001", None, 200),
    ("GET", "/api/status/", None, 200),
    ("GET", "/api/auth/session", None, 200),
    ("POST", "/api/search/", {"query": "smartphones"}, 200),
    ("GET", "/api/ingest/tasks/pruned-long-ago", None, 404),
    ("GET", "/api/no-such-route", None, 404),  # only its limit, by address, reads it
)


@dataclass(frozen=True)
class Answer:
    started: float
    seconds: float
    path: str
    status: int
    healthy: bool
    unavailable: bool


def _ask(client: httpx.Client, request) -> Answer:
    method, path, body, expected = request
    started = time.monotonic()
    response = client.request(method, path, json=body)
    seconds = time.monotonic() - started
    unavailable = False
    if response.status_code == 503:
        detail = response.json()
        unavailable = (
            detail["error"] == "database_unavailable" and response.headers.get("retry-after") == "5"
        )
    return Answer(
        started, seconds, path, response.status_code, response.status_code == expected, unavailable
    )


def _client(api: _Api) -> httpx.Client:
    headers = {"X-API-Key": KEY, "Cookie": f"{SESSION_COOKIE}={api.session}"}
    return httpx.Client(base_url=api.url, headers=headers, timeout=30)


class _Load:
    """``CLIENTS`` clients, each asking every route in turn until stopped."""

    def __init__(self, api: _Api) -> None:
        self.answers: list[Answer] = []
        self.errors: list[str] = []
        self._stop = threading.Event()
        self._threads = [
            threading.Thread(target=self._run, args=(api, n), daemon=True) for n in range(CLIENTS)
        ]

    def _run(self, api: _Api, n: int) -> None:
        with _client(api) as client:
            while not self._stop.is_set():
                try:
                    self.answers.append(_ask(client, REQUESTS[n % len(REQUESTS)]))
                except Exception as exc:  # reported by the test
                    self.errors.append(repr(exc))
                n += 1
                self._stop.wait(0.05)

    def __enter__(self) -> _Load:
        for thread in self._threads:
            thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=40)


def test_a_stopped_server_gives_503_then_everything_recovers(api, container):
    """60 s without PostgreSQL: 503 in about 2 s, never 401, and no restart needed."""
    with _Load(api) as load:
        assert until(lambda: len(load.answers) >= 10 * CLIENTS, timeout=30)
        stopping = time.monotonic()
        container.run("stop")
        stopped = time.monotonic()
        time.sleep(OUTAGE_SECONDS)
        starting = time.monotonic()
        container.run("start")
        container.wait_until_ready()
        ready = time.monotonic()
        settled = ready + RECOVER_WITHIN_SECONDS
        assert until(
            lambda: sum(a.started > settled for a in load.answers) >= 10 * CLIENTS, timeout=40
        )

    assert load.errors == []
    before = [a for a in load.answers if a.started + a.seconds < stopping]
    during = [a for a in load.answers if stopped < a.started < starting - ANSWER_WITHIN_SECONDS]
    after = [a for a in load.answers if a.started > settled]

    assert before and all(a.healthy for a in before)
    # Every route was asked, and every one gave the one answer, in time.
    assert {a.path for a in during} == {path for _, path, _, _ in REQUESTS}
    assert [a for a in during if not a.unavailable] == []
    assert max(a.seconds for a in during) < ANSWER_WITHIN_SECONDS
    assert [a for a in after if not a.healthy] == []
    # The moments of change included: only the healthy answer or the 503.
    odd = [a for a in load.answers if not (a.healthy or a.unavailable)]
    assert odd == [], Counter(a.status for a in odd)
    assert 401 not in {a.status for a in load.answers}


def test_a_name_that_no_longer_resolves_does_not_delay_the_recovery(api, container, names):
    """On Podman looking up a stopped container takes 20 to 40 s, also after it is back."""
    with _Load(api) as load:
        assert until(lambda: len(load.answers) >= 2 * CLIENTS, timeout=30)
        names.hangs = True
        container.run("stop")
        stopped = time.monotonic()
        time.sleep(10)
        container.run("start")
        container.wait_until_ready()
        names.hangs = False  # for new lookups; those under way stay stuck
        ready = time.monotonic()
        settled = ready + RECOVER_WITHIN_SECONDS
        assert until(
            lambda: sum(a.started > settled for a in load.answers) >= 5 * CLIENTS, timeout=40
        )

    assert load.errors == []
    during = [a for a in load.answers if stopped < a.started < ready - ANSWER_WITHIN_SECONDS]
    assert during and [a for a in during if not a.unavailable] == []
    assert max(a.seconds for a in during) < ANSWER_WITHIN_SECONDS
    assert [a for a in load.answers if a.started > settled and not a.healthy] == []


def test_a_frozen_server_gives_503_too(api, container):
    """It still accepts data but never answers; the connection check gives up on it."""
    with _client(api) as client:
        assert all(_ask(client, request).healthy for request in REQUESTS)
        container.run("pause")
        try:
            answers = [_ask(client, request) for request in REQUESTS]
        finally:
            container.run("unpause")
        assert [a for a in answers if not a.unavailable] == []
        assert max(a.seconds for a in answers) < ANSWER_WITHIN_SECONDS
        assert until(
            lambda: all(_ask(client, request).healthy for request in REQUESTS),
            timeout=RECOVER_WITHIN_SECONDS,
        )


@pytest.mark.decision("D25", "D78")
def test_a_crash_resets_the_counts_and_a_restart_does_not(api, container):
    """The counters are not worth a disk flush: a crash empties them, accepted."""

    def guess() -> int:
        body = {"username": "jane", "password": "a wrong password"}
        return httpx.post(f"{api.url}/api/auth/sign-in", json=body, timeout=30).status_code

    def back(command: str) -> int:
        container.run(command)
        container.run("start")
        container.wait_until_ready()
        assert until(lambda: guess() != 503, timeout=RECOVER_WITHIN_SECONDS)
        return guess()

    assert [guess() for _ in range(11)] == [401] * 10 + [429]
    assert back("stop") == 429
    assert back("kill") == 401
