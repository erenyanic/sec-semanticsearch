"""
Accounts, one-time links, passwords and sessions, on a real server (D1, D2, D12).

The store runs as the app role, as the API's does.
"""

import threading
from types import SimpleNamespace

import psycopg
import pytest
from typer.testing import CliRunner

from sec_semantic_search.cli.main import app as cli
from sec_semantic_search.core import DELETED_USER_ID, AccountError
from sec_semantic_search.database.schema import load_migrations
from sec_semantic_search.identity import (
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    Account,
    AccountStore,
    EdgarIdentity,
    PasswordCheckBusyError,
    passwords,
)
from tests.postgres import point_settings_at

pytestmark = [pytest.mark.security, pytest.mark.decision("D1")]

PASSWORD = "correct horse battery"
OTHER = "another long passphrase"


def enrolled(accounts: AccountStore, name: str, role="user", password=PASSWORD) -> int:
    """Create an account that has set its password, and return its ID."""
    if accounts.setup_complete():
        link = accounts.invite(name, role)
    else:
        assert role == "admin", "the first account is the admin"
        link = accounts.create_first_admin(name)
    accounts.set_password(link.token, password)
    return next(user.id for user in accounts.list_accounts() if user.username == name)


def refused(code: str):
    return pytest.raises(AccountError, check=lambda error: error.code == code)


class TestFirstAdmin:
    def test_refused_once_an_admin_exists(self, accounts):
        enrolled(accounts, "jane", "admin")
        with refused("setup_complete"):
            accounts.create_first_admin("mallory")
        assert [user.username for user in accounts.list_accounts()] == ["jane"]

    def test_an_unused_link_does_not_end_the_setup(self, accounts):
        """Otherwise a lost first link would block the installation for good."""
        lost = accounts.create_first_admin("jane")
        assert not accounts.setup_complete()
        second = accounts.create_first_admin("jane")
        with refused("invalid_link"):
            accounts.set_password(lost.token, PASSWORD)
        accounts.set_password(second.token, PASSWORD)
        assert accounts.setup_complete()

    def test_two_at_once_leave_one_admin(self, accounts):
        links, start = [], threading.Barrier(2)

        def create(name):
            start.wait()
            links.append(accounts.create_first_admin(name))

        _together(lambda: create("jane"), lambda: create("john"))
        assert len(accounts.list_accounts()) == 1
        works = 0
        for link in links:
            try:
                accounts.set_password(link.token, PASSWORD)
                works += 1
            except AccountError:
                pass
        assert works == 1


class TestTheLastAdmin:
    @pytest.mark.parametrize(
        "change",
        [
            lambda accounts, user: accounts.set_role(user, "user"),
            lambda accounts, user: accounts.disable(user),
            lambda accounts, user: accounts.delete(user),
        ],
        ids=["demote", "disable", "delete"],
    )
    def test_stays(self, accounts, change):
        jane = enrolled(accounts, "jane", "admin")
        enrolled(accounts, "user")
        # Neither counts as an admin who could take over.
        accounts.invite("invited", "admin")
        accounts.disable(enrolled(accounts, "disabled", "admin"))

        with refused("last_admin"):
            change(accounts, jane)
        account = accounts.verify_password("jane", PASSWORD)
        assert account is not None and account.is_admin

        enrolled(accounts, "second", "admin")
        change(accounts, jane)
        assert accounts.setup_complete()

    def test_two_admins_cannot_demote_each_other_at_once(self, accounts):
        jane = enrolled(accounts, "jane", "admin")
        john = enrolled(accounts, "john", "admin")
        for _ in range(10):
            errors = _together(
                lambda: accounts.set_role(jane, "user"), lambda: accounts.set_role(john, "user")
            )
            assert [error.code for error in errors] == ["last_admin"]
            admins = [user for user in accounts.list_accounts() if user.role == "admin"]
            assert len(admins) == 1
            for user in (jane, john):
                accounts.set_role(user, "admin")


class TestLinks:
    def test_works_once(self, accounts):
        link = accounts.create_first_admin("jane")
        assert accounts.set_password(link.token, PASSWORD) == "jane"
        with refused("invalid_link"):
            accounts.set_password(link.token, OTHER)
        assert accounts.verify_password("jane", OTHER) is None

    def test_two_uses_at_once_set_one_password(self, accounts):
        link = accounts.create_first_admin("jane")
        errors = _together(
            lambda: accounts.set_password(link.token, PASSWORD),
            lambda: accounts.set_password(link.token, OTHER),
        )
        assert [error.code for error in errors] == ["invalid_link"]
        worked = [p for p in (PASSWORD, OTHER) if accounts.verify_password("jane", p)]
        assert len(worked) == 1

    def test_expires_after_72_hours(self, accounts, registry_database):
        link = accounts.create_first_admin("jane")
        with registry_database.superuser() as conn:
            left = conn.execute("SELECT expires_at - created_at FROM enrolment_links").fetchone()
            assert left[0].total_seconds() == 72 * 3600
            conn.execute("UPDATE enrolment_links SET expires_at = now()")
        with refused("invalid_link"):
            accounts.set_password(link.token, PASSWORD)

    def test_a_new_link_cancels_the_old_one_and_the_password_stays(self, accounts):
        jane = enrolled(accounts, "jane", "admin")
        old, new = accounts.renew_link(jane), accounts.renew_link(jane)
        with refused("invalid_link"):
            accounts.set_password(old.token, OTHER)
        assert accounts.verify_password("jane", PASSWORD) is not None
        accounts.set_password(new.token, OTHER)
        assert accounts.verify_password("jane", PASSWORD) is None
        assert accounts.verify_password("jane", OTHER) is not None

    def test_a_disabled_account_has_none(self, accounts):
        enrolled(accounts, "jane", "admin")
        link = accounts.invite("john", "user")
        john = next(u.id for u in accounts.list_accounts() if u.username == "john")
        accounts.disable(john)
        with refused("invalid_link"):
            accounts.set_password(link.token, PASSWORD)
        with refused("account_disabled"):
            accounts.renew_link(john)
        accounts.enable(john)
        with refused("invalid_link"):
            accounts.set_password(link.token, PASSWORD)

    @pytest.mark.parametrize("token", ["", "wrong", "schlüssel", "\ud800", "\0"])
    def test_any_text_is_refused_cleanly(self, accounts, token):
        """S-1.4 b: a comparison that raises on non-ASCII text was a server error."""
        with refused("invalid_link"):
            accounts.set_password(token, PASSWORD)

    def test_repr_hides_the_token(self, accounts):
        link = accounts.create_first_admin("jane")
        assert link.token not in repr(link)


@pytest.mark.decision("D12")
class TestPasswords:
    def test_argon2id_with_its_own_salt(self):
        first, second = passwords.hash_password(PASSWORD), passwords.hash_password(PASSWORD)
        assert first.startswith("$argon2id$v=19$m=65536,t=3,p=4$")
        assert first != second
        assert passwords.verify_password(PASSWORD, first)
        assert not passwords.verify_password(PASSWORD + " ", first)

    @pytest.mark.parametrize("length", [0, MIN_PASSWORD_LENGTH - 1, MAX_PASSWORD_LENGTH + 1])
    def test_refused_length(self, accounts, length):
        link = accounts.create_first_admin("jane")
        with refused("password_refused"):
            accounts.set_password(link.token, "é" * length)
        accounts.set_password(link.token, "é" * MIN_PASSWORD_LENGTH)  # the link still works

    def test_the_minimum_is_the_owner_s(self):
        assert MIN_PASSWORD_LENGTH == 15

    def test_composed_and_decomposed_text_are_the_same_password(self):
        stored = passwords.hash_password("pr\u00e9sentation-2026")
        assert passwords.verify_password("pre\u0301sentation-2026", stored)

    def test_an_unknown_username_costs_a_check_too(self, accounts, monkeypatch):
        enrolled(accounts, "jane", "admin")
        accounts.invite("invited", "user")
        checked = []
        real = passwords.Argon2id.verify_phc_encoded

        def counting(password, stored):
            checked.append(stored.split("$")[3])
            return real(password, stored)

        passwords._unknown_account_hash()
        monkeypatch.setattr(passwords, "Argon2id", SimpleNamespace(verify_phc_encoded=counting))
        for name in ("jane", "invited", "nobody", "\0", "\ud800"):
            assert accounts.verify_password(name, OTHER) is None
        assert checked == ["m=65536,t=3,p=4"] * 5

    def test_only_a_few_are_checked_at_once(self, monkeypatch):
        """Each takes 64 MiB; the others wait, then get a 503."""
        monkeypatch.setattr(passwords, "_WAIT_SECONDS", 0.05)
        passwords._unknown_account_hash()
        held = [passwords._slot() for _ in range(passwords._MAX_CONCURRENT)]
        for slot in held:
            slot.__enter__()
        try:
            with pytest.raises(PasswordCheckBusyError):
                passwords.verify_password(PASSWORD, None)
        finally:
            for slot in held:
                slot.__exit__(None, None, None)
        assert not passwords.verify_password(PASSWORD, None)


@pytest.mark.decision("D2")
class TestSessions:
    def test_opens_and_closes(self, accounts):
        enrolled(accounts, "jane", "admin")
        account = accounts.verify_password(" Jane ", PASSWORD)
        first, second = accounts.open_session(account), accounts.open_session(account)
        assert accounts.session_account(first) == account
        accounts.close_session(first)
        assert accounts.session_account(first) is None
        assert accounts.session_account(second) == account

    def test_disable_ends_them_all_for_good(self, accounts):
        enrolled(accounts, "jane", "admin")
        john = enrolled(accounts, "john")
        account = accounts.verify_password("john", PASSWORD)
        tokens = [accounts.open_session(account) for _ in range(3)]
        accounts.disable(john)
        assert accounts.verify_password("john", PASSWORD) is None
        accounts.enable(john)
        assert [accounts.session_account(token) for token in tokens] == [None] * 3
        assert accounts.verify_password("john", PASSWORD) is not None

    def test_a_new_password_ends_them(self, accounts):
        jane = enrolled(accounts, "jane", "admin")
        token = accounts.open_session(accounts.verify_password("jane", PASSWORD))
        accounts.set_password(accounts.renew_link(jane).token, OTHER)
        assert accounts.session_account(token) is None

    def test_close_all_ends_only_the_account_s_own(self, accounts):
        enrolled(accounts, "jane", "admin")
        enrolled(accounts, "john")
        jane, john = (accounts.verify_password(name, PASSWORD) for name in ("jane", "john"))
        tokens = [accounts.open_session(john) for _ in range(3)]
        other = accounts.open_session(jane)
        accounts.close_all_sessions(john)
        assert [accounts.session_account(token) for token in tokens] == [None] * 3
        assert accounts.session_account(other) == jane

    @pytest.mark.decision("D11")
    def test_one_opens_without_a_password(self, accounts, registry_database):
        """Single sign-on can later prove who someone is in the password's place."""
        enrolled(accounts, "jane", "admin")
        accounts.invite("john", "user")
        assert accounts.verify_password("john", PASSWORD) is None
        with registry_database.superuser() as conn:
            row = conn.execute(
                "SELECT id, username, role, updated_at FROM users WHERE username = 'john'"
            ).fetchone()
        proven = Account(*row)
        assert accounts.session_account(accounts.open_session(proven)) == proven

    @pytest.mark.decision("D11")
    @pytest.mark.parametrize("change", ["disable and enable", "reset", "delete"])
    def test_none_opens_for_an_account_that_changed_since_it_was_proven(self, accounts, change):
        enrolled(accounts, "jane", "admin")
        john = enrolled(accounts, "john")
        proven = accounts.verify_password("john", PASSWORD)
        if change == "reset":
            accounts.set_password(accounts.renew_link(john).token, OTHER)
        elif change == "delete":
            accounts.delete(john)
        else:
            accounts.disable(john)
            accounts.enable(john)
        assert accounts.open_session(proven) is None

    def test_the_role_is_read_each_time(self, accounts):
        jane = enrolled(accounts, "jane", "admin")
        enrolled(accounts, "john", "admin")
        token = accounts.open_session(accounts.verify_password("jane", PASSWORD))
        accounts.set_role(jane, "user")
        assert accounts.session_account(token).role == "user"

    @pytest.mark.parametrize("token", ["wrong", "schlüssel", "\ud800", "\0"])
    def test_any_text_is_no_session(self, accounts, token):
        assert accounts.session_account(token) is None

    @pytest.mark.decision("D9")
    @pytest.mark.decision("D130")
    def test_no_time_limit(self, accounts, registry_database):
        """D130: unlimited unless an admin sets a limit (step 3)."""
        enrolled(accounts, "jane", "admin")
        token = accounts.open_session(accounts.verify_password("jane", PASSWORD))
        with registry_database.superuser() as conn:
            conn.execute("UPDATE sessions SET created_at = now() - interval '10 years'")
        assert accounts.session_account(token) is not None


class TestUsernames:
    def test_capitals_do_not_make_another_account(self, accounts):
        enrolled(accounts, "jane", "admin")
        with refused("username_taken"):
            accounts.invite("JANE", "user")

    @pytest.mark.parametrize(
        "name", ["", "a", "a" * 65, "-jane", "ja ne", "jané", "jane\n1", "<b>jane</b>", "ja\0ne"]
    )
    def test_refused(self, accounts, name):
        with refused("username_refused"):
            accounts.create_first_admin(name)

    def test_an_e_mail_address_is_one(self, accounts):
        assert accounts.create_first_admin("Jane.Doe@example.com").username == (
            "jane.doe@example.com"
        )


class TestWhatIsStored:
    def test_no_token_and_no_password(self, accounts, registry_database):
        link = accounts.create_first_admin("jane")
        accounts.set_password(link.token, PASSWORD)
        session = accounts.open_session(accounts.verify_password("jane", PASSWORD))
        unused = accounts.invite("john", "user")
        with registry_database.superuser() as conn:
            text = "".join(
                str(conn.execute(f"SELECT t::text FROM {table} AS t").fetchall())
                for table in ("users", "password_credentials", "enrolment_links", "sessions")
            )
        for secret in (link.token, session, unused.token, PASSWORD):
            # A part of it, as text or as bytes, would be too much already.
            assert secret[:12] not in text
            assert secret[:12].encode().hex() not in text

    @pytest.mark.decision("D69")
    def test_exact_rights(self, role_database):
        with role_database.superuser() as conn:
            rows = conn.execute(
                "SELECT c.relname::text, pg_get_userbyid(a.grantee)::text,"
                " array_agg(a.privilege_type::text ORDER BY a.privilege_type::text)"
                " FROM pg_class AS c, aclexplode(c.relacl) AS a"
                " WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r'"
                " AND a.grantee <> c.relowner AND c.relname = ANY(%s) GROUP BY 1, 2",
                [["users", "password_credentials", "enrolment_links", "sessions"]],
            ).fetchall()
        everything = ["DELETE", "INSERT", "SELECT", "UPDATE"]
        app = role_database.roles.app
        assert {(table, role, tuple(rights)) for table, role, rights in rows} == {
            ("users", app, tuple(everything)),
            ("password_credentials", app, ("INSERT", "SELECT", "UPDATE")),
            ("enrolment_links", app, tuple(everything)),
            ("sessions", app, ("DELETE", "INSERT", "SELECT")),
        }

    @pytest.mark.decision("D2")
    def test_sessions_survive_a_crash(self, role_database):
        """A logged table, not UNLOGGED, which a crash would empty."""
        with role_database.superuser() as conn:
            kinds = conn.execute(
                "SELECT DISTINCT relpersistence::text FROM pg_class WHERE relname = ANY(%s)",
                [["users", "password_credentials", "enrolment_links", "sessions"]],
            ).fetchall()
        assert kinds == [("p",)]

    def test_the_table_refuses_an_unknown_role_or_status(self, registry_database, accounts):
        accounts.create_first_admin("jane")
        with registry_database.superuser() as conn:
            for column in ("role", "status"):
                with pytest.raises(psycopg.errors.CheckViolation):
                    conn.execute(f"UPDATE users SET {column} = 'root'")


@pytest.mark.decision("D65")
class TestOffboarding:
    @pytest.fixture
    def john(self, accounts):
        enrolled(accounts, "jane", "admin")
        enrolled(accounts, "john")
        return accounts.verify_password("john", PASSWORD)

    @staticmethod
    def of(conn, table: str, user_id: int) -> int:
        column = "id" if table == "users" else "user_id"
        return conn.execute(
            f"SELECT count(*) FROM {table} WHERE {column} = %s", [user_id]
        ).fetchone()[0]

    @pytest.mark.parametrize("action", ["disable", "delete"])
    def test_everything_ends_in_one_transaction_or_nothing(
        self, accounts, john, action, monkeypatch, registry_database
    ):
        tokens = [accounts.open_session(john) for _ in range(3)]
        accounts.renew_link(john.id)

        def fails(*_args):
            raise RuntimeError("at the last step")

        last = "_cancel_links" if action == "disable" else "_keep_an_admin"
        with monkeypatch.context() as patched, pytest.raises(RuntimeError):
            patched.setattr(accounts, last, fails)
            getattr(accounts, action)(john.id)
        assert [accounts.session_account(token) for token in tokens] == [john] * 3

        getattr(accounts, action)(john.id)
        with registry_database.superuser() as conn:
            assert self.of(conn, "sessions", john.id) == 0
            # Used links stay for a disabled account, as history.
            unused = "SELECT count(*) FROM enrolment_links WHERE used_at IS NULL"
            assert conn.execute(unused).fetchone() == (0,)
            left = int(action == "disable")
            for table in ("users", "password_credentials", "enrolment_links"):
                assert self.of(conn, table, john.id) == left, table

    @pytest.mark.decision("D68")
    def test_the_edgar_identity_goes_with_delete_only(
        self, accounts, john, edgar_identities, registry_database
    ):
        edgar_identities.set(john.id, EdgarIdentity("John Roe", "john@example.com"))
        accounts.disable(john.id)
        assert edgar_identities.get(john.id) is not None
        accounts.delete(john.id)
        assert edgar_identities.get(john.id) is None
        with registry_database.superuser() as conn:
            left = "SELECT count(*) FROM users WHERE edgar_name IS NOT NULL OR username = 'john'"
            assert conn.execute(left).fetchone() == (0,)

    @pytest.mark.parametrize("action", ["disable", "delete"])
    def test_waits_for_what_the_account_is_doing(self, accounts, john, action):
        change = threading.Thread(target=getattr(accounts, action), args=[john.id])
        with accounts.while_active(john):
            change.start()
            change.join(0.3)
            assert change.is_alive()
            assert accounts.verify_password("john", PASSWORD) is not None
        change.join(5)
        assert not change.is_alive()
        with refused("account_changed"), accounts.while_active(john):
            pytest.fail("the account is gone")


@pytest.mark.decision("D65")
class TestTheDeletedUser:
    """The placeholder every reference to a deleted account passes to."""

    def test_what_names_an_account_goes_with_it_or_passes_to_the_placeholder(self, role_database):
        """Whatever table a later migration adds: none may keep a delete from working."""
        with role_database.superuser() as conn:
            references = conn.execute(
                "SELECT conrelid::regclass::text, attname::text, confdeltype::text,"
                " attnotnull, pg_get_expr(adbin, adrelid)"
                " FROM pg_constraint JOIN pg_attribute"
                " ON attrelid = conrelid AND attnum = ANY(conkey)"
                " LEFT JOIN pg_attrdef ON adrelid = attrelid AND adnum = attnum"
                " WHERE contype = 'f' AND confrelid = 'users'::regclass"
            ).fetchall()
        own = {"password_credentials", "enrolment_links", "sessions"}
        assert {table for table, *_ in references} == own | {"task_history", "api_tokens"}
        for table, column, on_delete, required, default in references:
            if table in own:
                assert on_delete == "c", table
            else:
                passes_on = (on_delete, required, default) == ("d", True, str(DELETED_USER_ID))
                assert passes_on, f"{table}.{column}"

    def test_it_is_no_account(self, accounts):
        with refused("username_refused"):
            accounts.create_first_admin("deleted user")
        jane = enrolled(accounts, "jane", "admin")
        assert jane != DELETED_USER_ID
        assert [user.username for user in accounts.list_accounts()] == ["jane"]
        assert accounts.verify_password("deleted user", PASSWORD) is None
        for refusal, change in (
            ("username_refused", lambda: accounts.invite("deleted user", "user")),
            ("username_refused", lambda: accounts.renew_link_for("deleted user")),
            ("account_disabled", lambda: accounts.renew_link(DELETED_USER_ID)),
            ("account_not_found", lambda: accounts.enable(DELETED_USER_ID)),
            ("account_not_found", lambda: accounts.disable(DELETED_USER_ID)),
            ("account_not_found", lambda: accounts.set_role(DELETED_USER_ID, "admin")),
            ("account_not_found", lambda: accounts.delete(DELETED_USER_ID)),
        ):
            with refused(refusal):
                change()

    @pytest.mark.parametrize(
        "change",
        ["role = 'admin'", "status = 'active'", "username = 'john'", "edgar_name = 'x'"],
    )
    def test_the_table_keeps_it_as_it_is(self, registry_database, change):
        with registry_database.superuser() as conn, pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(f"UPDATE users SET {change} WHERE id = {DELETED_USER_ID}")

    def test_it_survives_a_repeated_setup(self, accounts, registry_database):
        """The command replaces an admin who never used their link."""
        accounts.create_first_admin("jane")
        accounts.create_first_admin("mary")
        with registry_database.superuser() as conn:
            rows = conn.execute("SELECT username FROM users ORDER BY id").fetchall()
        assert rows == [("deleted user",), ("mary",)]

    @pytest.mark.decision("D54")
    def test_the_migration_takes_over_what_is_there(self, roles_only):
        """Accounts stay; what a delete had left without one gets the placeholder."""
        migrations = load_migrations()
        roles_only.migrate(migrations[:7])
        with roles_only.superuser() as conn:
            conn.execute("INSERT INTO users (username, role) VALUES ('jane', 'admin')")
            for task, user in (("old", None), ("hers", 1)):
                conn.execute(
                    "INSERT INTO task_history (task_id, status, form_types, results, user_id)"
                    " VALUES (%s, 'completed', '[]', '[]', %s)",
                    [task, user],
                )
            conn.execute(
                "INSERT INTO api_tokens (name, permission, token_hash)"
                " VALUES ('scraper', 'x', sha256('x'))"
            )
        roles_only.migrate(migrations[:8])
        with roles_only.superuser() as conn:
            tasks = conn.execute("SELECT task_id, user_id FROM task_history").fetchall()
            assert dict(tasks) == {"old": DELETED_USER_ID, "hers": 1}
            assert conn.execute("SELECT created_by FROM api_tokens").fetchone() == (0,)
            conn.execute("DELETE FROM users WHERE username = 'jane'")
            left = conn.execute("SELECT DISTINCT user_id FROM task_history").fetchall()
            assert left == [(DELETED_USER_ID,)]


class TestChangingThePassword:
    @pytest.fixture
    def john(self, accounts):
        enrolled(accounts, "jane", "admin")
        enrolled(accounts, "john")
        return accounts.verify_password("john", PASSWORD)

    def test_ends_every_other_session_and_opens_one(self, accounts, john):
        other_user = accounts.open_session(accounts.verify_password("jane", PASSWORD))
        old = [accounts.open_session(john) for _ in range(2)]
        token = accounts.change_password(john, PASSWORD, OTHER)
        assert [accounts.session_account(each) for each in old] == [None, None]
        assert accounts.session_account(token).username == "john"
        assert accounts.session_account(other_user).username == "jane"
        assert accounts.verify_password("john", PASSWORD) is None
        assert accounts.verify_password("john", OTHER) is not None

    def test_a_wrong_current_password_changes_nothing(self, accounts, john):
        token = accounts.open_session(john)
        with refused("wrong_password"):
            accounts.change_password(john, "a wrong passphrase", OTHER)
        with refused("password_refused"):
            accounts.change_password(john, PASSWORD, "x" * (MIN_PASSWORD_LENGTH - 1))
        assert accounts.session_account(token) == john
        assert accounts.verify_password("john", PASSWORD) == john

    def test_cancels_an_unused_reset_link(self, accounts, john):
        """Whoever holds it could otherwise undo the change."""
        link = accounts.renew_link(john.id)
        accounts.change_password(john, PASSWORD, OTHER)
        with refused("invalid_link"):
            accounts.set_password(link.token, PASSWORD)

    @pytest.mark.parametrize("meanwhile", ["reset", "disable"])
    def test_loses_against_a_change_at_the_same_moment(
        self, accounts, john, meanwhile, monkeypatch
    ):
        """The current password was right when it was checked, but no longer is."""
        verify = accounts.verify_password

        def then_changed(username, password):
            proven = verify(username, password)
            if meanwhile == "reset":
                accounts.set_password(accounts.renew_link(john.id).token, "set by the reset link")
            else:
                accounts.disable(john.id)
            return proven

        monkeypatch.setattr(accounts, "verify_password", then_changed)
        with refused("account_changed"):
            accounts.change_password(john, PASSWORD, OTHER)
        assert verify("john", OTHER) is None


class TestTheCommand:
    @pytest.fixture
    def invoke(self, registry_database, accounts, tmp_path, monkeypatch):
        point_settings_at(registry_database, tmp_path, monkeypatch)
        return lambda *args: CliRunner().invoke(cli, ["account", *args])

    def test_reset_password_brings_the_only_admin_back(self, invoke, accounts):
        jane = enrolled(accounts, "jane", "admin")
        session = accounts.open_session(accounts.verify_password("jane", PASSWORD))
        result = invoke("reset-password", "Jane", "--url", "https://search.example.com")
        assert result.exit_code == 0, result.output
        address, token = result.output.strip().splitlines()[-1].split("#")
        assert address == "https://search.example.com/set-password"
        # Nothing changes until the link is used.
        assert accounts.session_account(session).id == jane

        assert accounts.set_password(token, OTHER) == "jane"
        assert accounts.session_account(session) is None
        assert accounts.verify_password("jane", PASSWORD) is None
        assert accounts.verify_password("jane", OTHER).is_admin

    def test_reset_password_keeps_the_role_and_refuses_others(self, invoke, accounts):
        enrolled(accounts, "jane", "admin")
        enrolled(accounts, "john")
        accounts.disable(enrolled(accounts, "gone"))
        token = invoke("reset-password", "john").output.strip().splitlines()[-1].split("#")[1]
        accounts.set_password(token, OTHER)
        assert not accounts.verify_password("john", OTHER).is_admin
        for name in ("nobody", "gone", "no spaces"):
            result = invoke("reset-password", name)
            assert result.exit_code == 1 and "#" not in result.output, name
        assert len(accounts.list_accounts()) == 3

    @pytest.mark.parametrize("command", ["create-first-admin", "reset-password"])
    @pytest.mark.parametrize(
        "url",
        ["search.example.com", "ftp://a.example", "https://", "http://[", "http://a:port"]
        + ["https://a.example/app", "https://a.example?x", "https://a.example#x"]
        + ["https://jane@a.example"],
    )
    def test_an_incomplete_address_is_refused_before_anything_happens(
        self, invoke, accounts, command, url
    ):
        assert invoke(command, "jane", "--url", url).exit_code == 2
        assert accounts.list_accounts() == []

    def test_prints_a_link_that_works_then_refuses(self, invoke, accounts):
        def run(*args):
            return invoke("create-first-admin", *args)

        result = run("jane", "--url", "https://search.example.com/")
        assert result.exit_code == 0, result.output
        link = result.output.strip().splitlines()[-1]
        # Behind the #, so no server or proxy log gets it.
        address, token = link.split("#")
        assert address == "https://search.example.com/set-password"
        assert accounts.set_password(token, PASSWORD) == "jane"

        again = run("mallory")
        assert again.exit_code == 1
        assert "#" not in again.output
        assert [user.username for user in accounts.list_accounts()] == ["jane"]


def _together(*calls) -> list[AccountError]:
    """Run the calls at the same time; return the refusals."""
    errors: list[AccountError] = []

    def run(call):
        try:
            call()
        except AccountError as error:
            errors.append(error)

    threads = [threading.Thread(target=run, args=(call,)) for call in calls]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
        assert not thread.is_alive()
    return errors
