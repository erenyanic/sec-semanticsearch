"""
The sliding-window counters and the limits on failed sign-ins (D4, D25).

On a real server, as the app role. Time is moved by changing the stored
windows, never by waiting.
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from psycopg_pool import PoolTimeout

from sec_semantic_search.core import DatabaseUnavailableError
from sec_semantic_search.database import rate_counters as module
from sec_semantic_search.database.postgres import open_pool
from sec_semantic_search.database.rate_counters import (
    FAILED_WINDOW_SECONDS,
    REQUEST_WINDOW_SECONDS,
    Limit,
    LimitReachedError,
    RateCounters,
    digest,
)
from sec_semantic_search.identity import AccountStore, password_attempt
from sec_semantic_search.identity.attempts import PER_ADDRESS, PER_USERNAME
from tests.postgres import until

pytestmark = [pytest.mark.security, pytest.mark.decision("D25")]

PASSWORD = "correct horse battery"
#: The longest window, so that hardly any of it passes during a test.
THREE = Limit("failed_test", 3, FAILED_WINDOW_SECONDS)


@pytest.fixture
def rows(registry_database):
    """Read or change the table past the store, as the superuser."""

    def run(statement: str, *values):
        with registry_database.superuser() as conn:
            cursor = conn.execute(statement, values)
            return cursor.fetchall() if cursor.description else cursor.rowcount

    return run


def used_up(counters: RateCounters, *limits) -> LimitReachedError | None:
    try:
        counters.count(*limits)
    except LimitReachedError as exc:
        return exc
    return None


class TestCounting:
    def test_up_to_the_limit_for_each_subject_and_bucket(self, counters):
        for _ in range(3):
            counters.count((THREE, "a"))
        refusal = used_up(counters, (THREE, "a"))
        assert refusal is not None and 1 <= refusal.retry_after <= 2 * THREE.seconds
        assert used_up(counters, (THREE, "b")) is None
        assert used_up(counters, (Limit("failed_other", 3, THREE.seconds), "a")) is None

    def test_a_refused_request_is_not_counted(self, counters, rows):
        """Otherwise a client that keeps asking would never get back in."""
        for _ in range(10):
            used_up(counters, (THREE, "a"))
        assert rows("SELECT sum(count) FROM rate_counters") == [(3,)]

    def test_simultaneous_requests_never_exceed_it(self, counters):
        with ThreadPoolExecutor(12) as threads:
            results = list(threads.map(lambda _: used_up(counters, (THREE, "a")), range(60)))
        assert results.count(None) == 3

    def test_two_processes_share_one_count(self, counters, registry_database):
        """Two pools, as two API processes have; the first one's end loses nothing."""
        other = open_pool(registry_database.target(registry_database.roles.app), max_size=2)
        try:
            RateCounters(other).count((THREE, "a"))
            RateCounters(other).count((THREE, "a"))
        finally:
            other.close()
        counters.count((THREE, "a"))
        assert used_up(counters, (THREE, "a"))

    def test_a_request_that_waited_sees_the_one_before_it(self, counters, rows, registry_database):
        """The last place is taken while a second request waits for the same row."""
        counters.count((THREE, "a"))
        counters.count((THREE, "a"))
        with ThreadPoolExecutor(1) as threads:
            with registry_database.superuser() as conn, conn.transaction():
                conn.execute("UPDATE rate_counters SET count = 3")
                waiting = threads.submit(used_up, counters, (THREE, "a"))
                assert until(
                    lambda: (
                        rows(
                            "SELECT count(*) FROM pg_stat_activity"
                            " WHERE wait_event_type = 'Lock' AND datname = current_database()"
                        )
                        == [(1,)]
                    )
                )
            assert waiting.result(timeout=5)
        assert rows("SELECT count FROM rate_counters") == [(3,)]

    @pytest.mark.parametrize(("before", "fits"), [(0, 100), (4, 97), (40, 70), (100, 25)])
    def test_the_previous_window_counts_by_what_is_left_of_it(self, counters, rows, before, fits):
        """Without it a client could send twice the limit around the change of window."""
        # A window so long that its first quarter has just passed, whatever the time.
        seconds = int(time.time() / 1000.25)
        limit = Limit("failed_test", 100, seconds)
        rows(
            "INSERT INTO rate_counters SELECT 'failed_test', 'a',"
            " date_bin(w, now(), 'epoch') - w, %s FROM make_interval(secs => %s) AS w",
            before,
            seconds,
        )
        done = 0
        while used_up(counters, (limit, "a")) is None:
            done += 1
        assert abs(done - fits) <= 1

    def test_a_full_previous_window_refuses_the_first_request_too(self, counters, rows):
        seconds = int(time.time() / 1000.25)
        rows(
            "INSERT INTO rate_counters SELECT 'failed_test', 'a',"
            " date_bin(w, now(), 'epoch') - w, 3 FROM make_interval(secs => %s) AS w",
            seconds,
        )
        assert used_up(counters, (Limit("failed_test", 3, seconds), "a"))

    def test_older_windows_do_not_count(self, counters, rows):
        for _ in range(3):
            counters.count((THREE, "a"))
        rows(
            "UPDATE rate_counters SET window_start = window_start - make_interval(secs => %s)",
            2 * THREE.seconds,
        )
        assert used_up(counters, (THREE, "a")) is None

    def test_all_limits_or_none(self, counters, rows):
        other = Limit("failed_other", 1, FAILED_WINDOW_SECONDS)
        counters.count((other, "x"))
        refusal = used_up(counters, (THREE, "a"), (other, "x"))
        assert refusal is not None and refusal.limit is other
        assert rows("SELECT count(*) FROM rate_counters WHERE subject = 'a'") == [(0,)]

    def test_giving_back(self, counters, rows):
        counted = counters.count((THREE, "a"))
        counters.give_back(counted)
        counters.give_back(counted)  # never below zero
        assert rows("SELECT count FROM rate_counters") == [(0,)]


@pytest.mark.parametrize("most", [1, 2, 10])
@pytest.mark.parametrize("elapsed", [0.0, 7.3, 30.0, 59.9])
def test_retry_after_is_the_first_second_that_works(most, elapsed):
    """Checked against the rule itself, one simulated second at a time."""
    limit = Limit("general", most)

    def fits(before: int, current: int, at: float) -> bool:
        while at >= 60:
            before, current, at = current, 0, at - 60
        return before * (1 - at / 60) + current + 1 <= most + 1e-9

    for before in range(most + 1):
        for current in range(most + 1):
            if fits(before, current, elapsed):
                continue
            wait = module._retry_after(limit, before, current, elapsed)
            assert fits(before, current, elapsed + wait), (before, current)
            assert wait == 1 or not fits(before, current, elapsed + wait - 1), (before, current)


class TestTheTable:
    def test_it_is_unlogged(self, rows):
        """No disk flush per request; a crash of the database empties it (D78)."""
        assert rows(
            "SELECT relpersistence::text FROM pg_class WHERE relname = 'rate_counters'"
        ) == [("u",)]

    @pytest.mark.decision("D69")
    def test_exact_rights(self, role_database):
        with role_database.superuser() as conn:
            rights = conn.execute(
                "SELECT pg_get_userbyid(a.grantee)::text,"
                " array_agg(a.privilege_type::text ORDER BY a.privilege_type::text)"
                " FROM pg_class AS c, aclexplode(c.relacl) AS a"
                " WHERE c.relname = 'rate_counters' AND a.grantee <> c.relowner GROUP BY 1"
            ).fetchall()
        assert rights == [(role_database.roles.app, ["DELETE", "INSERT", "SELECT", "UPDATE"])]


class TestCleaning:
    def test_only_windows_that_no_longer_count(self, counters, rows):
        for bucket, seconds in (
            ("general", REQUEST_WINDOW_SECONDS),
            ("failed_username", FAILED_WINDOW_SECONDS),
        ):
            for name, age in (("needed", 1.9), ("old", 2.1)):
                rows(
                    "INSERT INTO rate_counters VALUES (%s, %s,"
                    " now() - make_interval(secs => %s), 1)",
                    bucket,
                    name,
                    age * seconds,
                )
        assert counters.delete_old() == 2
        assert rows("SELECT DISTINCT subject FROM rate_counters") == [("needed",)]

    def test_one_process_at_a_time(self, counters, rows, registry_database):
        rows("INSERT INTO rate_counters VALUES ('general', 'old', now() - interval '1 day', 1)")
        with registry_database.superuser() as conn:
            conn.execute("SELECT pg_advisory_lock(%s)", [module._LOCK_KEY])
            started = time.monotonic()
            assert counters.delete_old() == 0
            assert time.monotonic() - started < 1  # it does not wait for the other
        assert counters.delete_old() == 1


@pytest.mark.decision("D74")
def test_an_unreachable_server_is_named_as_such():
    class Pool:
        def connection(self):
            raise PoolTimeout("no connection")

    counters = RateCounters(Pool())
    for call in (
        lambda: counters.count((THREE, "a")),
        lambda: counters.give_back([]),
        counters.delete_old,
    ):
        with pytest.raises(DatabaseUnavailableError):
            call()


@pytest.mark.decision("D4")
class TestFailedSignIns:
    def fail(self, counters, name="jane", address=None, times=1):
        for _ in range(times):
            with password_attempt(counters, name, address) as attempt:
                attempt.failed = True

    def locked(self, counters, name="jane", address=None) -> LimitReachedError | None:
        try:
            with password_attempt(counters, name, address):
                return None
        except LimitReachedError as exc:
            return exc

    def test_only_failures_count(self, counters):
        for _ in range(3 * PER_USERNAME.most):
            with password_attempt(counters, "jane", "192.0.2.1"):
                pass
        self.fail(counters, times=PER_USERNAME.most - 1)
        assert self.locked(counters) is None
        self.fail(counters)
        assert self.locked(counters).limit is PER_USERNAME
        assert self.locked(counters, "john") is None

    def test_an_error_is_not_a_failure(self, counters):
        """A busy server or an outage says nothing about the password."""
        for _ in range(PER_USERNAME.most + 1):
            with pytest.raises(RuntimeError):
                with password_attempt(counters, "jane"):
                    raise RuntimeError
        assert self.locked(counters) is None

    def test_guesses_sent_at_once_count_before_they_are_checked(self, counters):
        """Counted only after the check, all 40 would have been checked."""
        checked = []
        together = threading.Barrier(12)

        def guess(number):
            if number < 12:
                together.wait()
            try:
                with password_attempt(counters, "jane") as attempt:
                    checked.append(number)
                    time.sleep(0.05)
                    attempt.failed = True
            except LimitReachedError:
                pass

        with ThreadPoolExecutor(12) as threads:
            list(threads.map(guess, range(40)))
        assert len(checked) == PER_USERNAME.most

    @pytest.mark.parametrize("spelling", ["JANE", "  jane ", "Jane\n", "jAnE"])
    def test_every_spelling_of_a_username_counts_together(self, counters, spelling):
        self.fail(counters, spelling, times=PER_USERNAME.most)
        assert self.locked(counters, "jane")

    def test_a_spelling_that_finds_the_account_is_counted_with_it(self, accounts, counters):
        """U+212A is a "k" in lower case, so this one signs Kate in."""
        accounts.set_password(accounts.create_first_admin("kate").token, PASSWORD)
        assert accounts.verify_password("\u212aate", PASSWORD) is not None
        self.fail(counters, "\u212aate", times=PER_USERNAME.most)
        assert self.locked(counters, "kate")

    def test_the_address_is_a_second_guard(self, counters):
        """One password tried on many usernames never reaches a username's limit."""
        for number in range(PER_ADDRESS.most):
            self.fail(counters, f"user{number}", "192.0.2.1")
        assert self.locked(counters, "jane", "192.0.2.1").limit is PER_ADDRESS
        assert self.locked(counters, "jane", "192.0.2.2") is None

    @pytest.mark.parametrize("name", ["", "\0", "\ud800", "x" * 100_000])
    def test_any_text_can_be_counted(self, counters, name):
        self.fail(counters, name, "y" * 100_000)

    def test_a_new_password_clears_the_username(self, accounts, counters):
        """By link and by its owner; other usernames keep their count (owner, 2026-12-22)."""
        accounts.set_password(accounts.create_first_admin("jane").token, PASSWORD)
        jane = accounts.verify_password("jane", PASSWORD)

        def by_link():
            accounts.set_password(accounts.renew_link(jane.id).token, PASSWORD)

        def by_its_owner():
            accounts.change_password(
                accounts.verify_password("jane", PASSWORD), PASSWORD, PASSWORD[::-1]
            )

        self.fail(counters, "john", times=PER_USERNAME.most)
        for new_password in (by_link, by_its_owner):
            self.fail(counters, "jane", times=PER_USERNAME.most)
            assert self.locked(counters, "jane")
            new_password()
            assert self.locked(counters, "jane") is None
        assert self.locked(counters, "john")

    def test_a_refused_change_clears_nothing(self, accounts, counters):
        accounts.set_password(accounts.create_first_admin("jane").token, PASSWORD)
        jane = accounts.verify_password("jane", PASSWORD)
        self.fail(counters, "jane", times=PER_USERNAME.most)
        with pytest.raises(Exception, match="current password is wrong"):
            accounts.change_password(jane, "not the password", PASSWORD[::-1])
        assert self.locked(counters, "jane")

    def test_nothing_typed_is_stored(self, counters, rows):
        """People type their password into the username field."""
        self.fail(counters, PASSWORD, "192.0.2.77")
        text = str(rows("SELECT t::text FROM rate_counters AS t"))
        assert PASSWORD[:8] not in text and "192.0.2" not in text
        assert digest(PASSWORD) in text


def test_the_id_for_the_log(accounts: AccountStore):
    accounts.set_password(accounts.create_first_admin("jane").token, PASSWORD)
    jane = accounts.verify_password("jane", PASSWORD)
    assert accounts.account_id(" JANE") == jane.id
    assert accounts.account_id(PASSWORD) is None
    assert accounts.account_id("\0\ud800") is None
