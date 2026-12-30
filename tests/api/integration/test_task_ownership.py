"""
Whose ingest tasks an account sees, watches and cancels (D3), and what
becomes of them when the account is disabled or deleted (D65).

Real accounts, sessions and task history on a real server, and the real
``TaskManager``. Its one slot is taken for the whole test, so every task
stays pending and nothing is fetched.
"""

import logging
import time
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from sec_semantic_search.api.app import create_app
from sec_semantic_search.api.session import SESSION_COOKIE
from sec_semantic_search.api.tasks import TaskManager, TaskState
from sec_semantic_search.config import get_settings
from sec_semantic_search.core import DELETED_USER_ID
from sec_semantic_search.database.rate_counters import RateCounters
from tests.helpers import OWNER

pytestmark = [pytest.mark.security, pytest.mark.decision("D3")]

PASSWORD = "correct horse battery"
OWN = "https://testserver"
MISSING = "0" * 32


@pytest.fixture
def api(accounts, registry, monkeypatch):
    for bucket in ("search", "ingest", "delete", "general"):
        monkeypatch.setattr(get_settings().api, f"rate_limit_{bucket}", 0)
    app = create_app()
    app.state.accounts = accounts
    app.state.rate_counters = RateCounters(accounts._pool)
    app.state.edgar_identities = MagicMock()
    app.state.edgar_identities.get.return_value = OWNER
    manager = TaskManager(registry, MagicMock(), MagicMock(), MagicMock())
    manager._gpu_semaphore.acquire()
    app.state.task_manager = manager
    yield app
    for info in manager._tasks.values():
        info.cancel_event.set()
    manager._gpu_semaphore.release()
    manager.shutdown()


@pytest.fixture
def people(api, accounts) -> dict[str, TestClient]:
    """An admin and two users, each signed in in a browser of their own."""
    accounts.set_password(accounts.create_first_admin("admin").token, PASSWORD)
    for name in ("anna", "bert"):
        accounts.set_password(accounts.invite(name, "user").token, PASSWORD)
    return {name: signed_in(api, name) for name in ("admin", "anna", "bert")}


def signed_in(api, name: str) -> TestClient:
    client = TestClient(api, base_url=OWN, headers={"origin": OWN}, raise_server_exceptions=False)
    answer = client.post("/api/auth/sign-in", json={"username": name, "password": PASSWORD})
    assert answer.status_code == 200, answer.text
    return client


def ingest(client: TestClient, route: str = "add") -> str:
    answer = client.post(f"/api/ingest/{route}", json={"tickers": ["AAPL"]})
    assert answer.status_code == 202, answer.text
    return answer.json()["task_id"]


def listed(client: TestClient) -> dict[str, bool]:
    """The tasks a client is shown, and which of them it is told are its own."""
    body = client.get("/api/ingest/tasks").json()
    assert body["total"] == len(body["tasks"])
    return {task["task_id"]: task["own"] for task in body["tasks"]}


def watch(api, client: TestClient, task_id: str) -> tuple[list[dict], int | None]:
    """What the progress WebSocket sends first, and the code it closes with, if it does."""
    cookie = f"{SESSION_COOKIE}={client.cookies[SESSION_COOKIE]}"
    stranger = TestClient(api, base_url=OWN)
    headers = {"origin": OWN, "cookie": cookie}
    path = f"wss://testserver/ws/ingest/{task_id}"
    with stranger.websocket_connect(path, headers=headers) as ws:
        first = ws.receive_json()
        if first["type"] == "snapshot":
            return [first], None
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        return [first], closed.value.code


def as_if_missing(answer, task_id: str, missing) -> None:
    """The same answer as for a task that never existed: not even that it exists."""
    assert answer.status_code == missing.status_code == 404
    assert answer.text.replace(task_id, MISSING) == missing.text


def finish_and_forget(manager: TaskManager, *task_ids: str) -> None:
    """End tasks and let the manager move them to the history in PostgreSQL."""
    for task_id in task_ids:
        info = manager._tasks[task_id]
        info.state, info.completed_at = TaskState.COMPLETED, datetime(2026, 1, 1, tzinfo=UTC)
    manager._prune_stale_tasks()
    assert not set(task_ids) & set(manager._tasks)


@pytest.mark.parametrize("route", ["add", "batch"])
def test_a_task_belongs_to_whoever_started_it(api, people, accounts, route):
    ids = {user.username: user.id for user in accounts.list_accounts()}
    for name, client in people.items():
        info = api.state.task_manager._tasks[ingest(client, route)]
        assert info.owner_id == ids[name]


def test_users_see_their_own_and_admins_all(people):
    tasks = {name: ingest(client) for name, client in people.items()}
    for name in ("anna", "bert"):
        assert listed(people[name]) == {tasks[name]: True}
    assert listed(people["admin"]) == {
        tasks["admin"]: True,
        tasks["anna"]: False,
        tasks["bert"]: False,
    }


def test_another_users_task_does_not_exist(api, people):
    task_id = ingest(people["anna"])
    bert, path = people["bert"], "/api/ingest/tasks/"
    as_if_missing(bert.get(path + task_id), task_id, bert.get(path + MISSING))
    as_if_missing(bert.delete(path + task_id), task_id, bert.delete(path + MISSING))
    assert not api.state.task_manager._tasks[task_id].cancel_event.is_set()

    assert people["anna"].get(path + task_id).json()["own"] is True
    assert people["anna"].delete(path + task_id).json()["status"] == "cancelling"
    assert api.state.task_manager._tasks[task_id].cancel_event.is_set()


def test_an_admin_reads_and_cancels_it(api, people):
    path = f"/api/ingest/tasks/{ingest(people['anna'])}"
    answer = people["admin"].get(path).json()
    assert (answer["own"], answer["tickers"]) == (False, ["AAPL"])
    assert people["admin"].delete(path).status_code == 200
    (info,) = api.state.task_manager._tasks.values()
    assert info.cancel_event.is_set()


@pytest.mark.decision("D128")
def test_only_the_owner_and_admins_watch_it(api, people):
    task_id = ingest(people["anna"])
    sent, code = watch(api, people["bert"], task_id)
    missing, missing_code = watch(api, people["bert"], MISSING)
    assert code == missing_code == 4404
    assert str(sent).replace(task_id, MISSING) == str(missing)
    for name in ("anna", "admin"):
        (snapshot,), code = watch(api, people[name], task_id)
        assert (snapshot["task_id"], snapshot["status"], code) == (task_id, "pending", None)


def test_the_same_once_it_is_history(api, people):
    """After 24 hours a task is read from PostgreSQL, with its owner."""
    task_id = ingest(people["anna"])
    finish_and_forget(api.state.task_manager, task_id)
    bert, path = people["bert"], "/api/ingest/tasks/"
    as_if_missing(bert.get(path + task_id), task_id, bert.get(path + MISSING))
    as_if_missing(bert.delete(path + task_id), task_id, bert.delete(path + MISSING))
    assert watch(api, bert, task_id)[1] == 4404
    for name, own in (("anna", True), ("admin", False)):
        answer = people[name].get(path + task_id)
        assert (answer.status_code, answer.json()["own"]) == (200, own), name
        assert people[name].delete(path + task_id).status_code == 409


@pytest.mark.decision("D65")
def test_a_deleted_accounts_tasks_are_the_admins(api, people, accounts):
    """Also when the account goes first and the task becomes history later."""
    early, late = ingest(people["anna"]), ingest(people["anna"])
    finish_and_forget(api.state.task_manager, early)
    anna = next(user.id for user in accounts.list_accounts() if user.username == "anna")
    assert people["admin"].delete(f"/api/users/{anna}").status_code == 204
    finish_and_forget(api.state.task_manager, late)

    accounts.set_password(accounts.invite("anna", "user").token, PASSWORD)
    newcomer = signed_in(api, "anna")  # the same name, another person
    for task_id in (early, late):
        path = f"/api/ingest/tasks/{task_id}"
        history = api.state.task_manager._registry.get_task_history(task_id)
        assert history["user_id"] == DELETED_USER_ID
        assert people["admin"].get(path).json()["own"] is False
        assert newcomer.get(path).status_code == people["bert"].get(path).status_code == 404


def test_a_former_admin_sees_only_their_own_again(people, accounts):
    """The role is read on every request, also for a session that is open."""
    other = ingest(people["anna"])
    ids = {user.username: user.id for user in accounts.list_accounts()}
    accounts.set_role(ids["bert"], "admin")
    assert listed(people["bert"]) == {other: False}
    accounts.set_role(ids["bert"], "user")
    assert listed(people["bert"]) == {}


def account_id(accounts, name: str) -> int:
    return next(user.id for user in accounts.list_accounts() if user.username == name)


def offboard(admin: TestClient, action: str, user_id: int):
    path = f"/api/users/{user_id}"
    return admin.delete(path) if action == "delete" else admin.post(f"{path}/disable")


@pytest.fixture
def log(caplog):
    logger = logging.getLogger("sec_semantic_search")
    logger.addHandler(caplog.handler)
    yield lambda: caplog.text
    logger.removeHandler(caplog.handler)


@pytest.mark.decision("D65")
@pytest.mark.parametrize("action", ["disable", "delete"])
class TestOffboarding:
    def test_cancels_every_ingest_of_the_account(self, api, people, accounts, action, log):
        tasks = api.state.task_manager._tasks
        done, *active = [tasks[ingest(people["anna"])] for _ in range(3)]
        done.state = TaskState.COMPLETED
        others = [tasks[ingest(people[name])] for name in ("bert", "admin")]
        anna = account_id(accounts, "anna")
        assert offboard(people["admin"], action, anna).status_code == 204

        for info in active:
            assert info.cancel_event.is_set() and info.edgar_identity is None
        assert not done.cancel_event.is_set()
        for info in others:
            assert not info.cancel_event.is_set() and info.edgar_identity == OWNER
        owner = DELETED_USER_ID if action == "delete" else anna
        assert {info.owner_id for info in (done, *active)} == {owner}
        assert f"account=1 target={anna} ingests_cancelled=2 " in log()

    def test_the_worker_then_stops_without_asking_edgar(self, api, people, accounts, action):
        manager = api.state.task_manager
        info = manager._tasks[ingest(people["anna"])]
        offboard(people["admin"], action, account_id(accounts, "anna"))
        manager._gpu_semaphore.release()  # its turn comes
        for _ in range(500):
            if info.completed_at is not None:
                break
            time.sleep(0.01)
        manager._gpu_semaphore.acquire()
        assert info.state is TaskState.CANCELLED
        assert not manager._fetcher.method_calls

    def test_a_request_under_way_starts_no_ingest(self, api, people, accounts, action):
        """Its session was read before the change, which must not miss the task."""
        anna = account_id(accounts, "anna")

        def meanwhile(_account_id):
            assert offboard(people["admin"], action, anna).status_code == 204
            return OWNER

        api.state.edgar_identities.get.side_effect = meanwhile
        for route in ("add", "batch"):
            answer = people["anna"].post(f"/api/ingest/{route}", json={"tickers": ["AAPL"]})
            assert (answer.status_code, answer.json()["error"]) == (401, "not_signed_in")
        assert not api.state.task_manager._tasks

    def test_a_refused_one_cancels_nothing(self, api, people, accounts, action):
        info = api.state.task_manager._tasks[ingest(people["admin"])]
        answer = offboard(people["admin"], action, account_id(accounts, "admin"))
        assert (answer.status_code, answer.json()["error"]) == (409, "last_admin")
        assert not info.cancel_event.is_set() and info.edgar_identity == OWNER

    def test_only_an_admin_can(self, api, people, accounts, action):
        info = api.state.task_manager._tasks[ingest(people["anna"])]
        before = accounts.list_accounts()
        for name in ("anna", "bert"):
            answer = offboard(people["bert"], action, account_id(accounts, name))
            assert (answer.status_code, answer.json()["error"]) == (403, "admin_role_required")
        assert accounts.list_accounts() == before
        assert not info.cancel_event.is_set()
