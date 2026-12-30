"""
Tokens for programs that call the API, on a real server (D45).

The product has no permission before step 6, so the tests bring their own.
"""

import threading
from datetime import timedelta

import psycopg
import pytest

from sec_semantic_search.core import AccountError
from sec_semantic_search.identity import PERMISSIONS, TOKEN_PREFIX, Account, TokenStore

pytestmark = [pytest.mark.security, pytest.mark.decision("D45")]

PASSWORD = "correct horse battery"
READ = "test:read"


def refused(code: str):
    return pytest.raises(AccountError, check=lambda error: error.code == code)


@pytest.fixture(autouse=True)
def permission(monkeypatch):
    monkeypatch.setitem(PERMISSIONS, READ, "A permission of the tests")


@pytest.fixture
def tokens(accounts) -> TokenStore:
    return TokenStore(accounts._pool)


@pytest.fixture
def jane(accounts) -> Account:
    accounts.set_password(accounts.create_first_admin("jane").token, PASSWORD)
    return accounts.verify_password("jane", PASSWORD)


class TestCreate:
    def test_it_is_found_with_its_one_permission(self, tokens, jane):
        new = tokens.create(jane, " backup job ", READ, None)
        found = tokens.find(new.token)
        assert (found.id, found.name, found.permission) == (new.id, "backup job", READ)
        assert new.expires_at is None
        assert new.token.startswith(TOKEN_PREFIX) and len(new.token) >= len(TOKEN_PREFIX) + 43
        assert new.token not in repr(new)

    def test_only_a_permission_that_exists(self, tokens, jane):
        for permission in ("", "admin", "test:read,admin", "*"):
            with refused("unknown_permission"):
                tokens.create(jane, "scraper", permission, None)
        assert tokens.list_tokens() == []

    @pytest.mark.parametrize(
        "name", ["", "  ", "-x", "a" * 65, "a\nb", "a\0b", "\ud800", "<b>", "schl\u00fcssel"]
    )
    def test_a_name_that_is_refused(self, tokens, jane, name):
        with refused("token_name_refused"):
            tokens.create(jane, name, READ, None)

    def test_a_name_is_used_once_until_revoked(self, tokens, jane):
        first = tokens.create(jane, "scraper", READ, None)
        with refused("token_name_taken"):
            tokens.create(jane, "scraper", READ, None)
        tokens.revoke(first.id)
        second = tokens.create(jane, "scraper", READ, None)
        assert tokens.find(first.token) is None
        assert tokens.find(second.token).id == second.id

    @pytest.mark.parametrize("change", ["set_role", "disable"])
    def test_whoever_is_no_admin_any_more_creates_none(self, accounts, tokens, jane, change):
        """Their request had passed the role check already."""
        accounts.set_password(accounts.invite("mary", "admin").token, PASSWORD)
        mary = accounts.verify_password("mary", PASSWORD)
        accounts.set_role(mary.id, "user") if change == "set_role" else accounts.disable(mary.id)
        with refused("account_changed"):
            tokens.create(mary, "scraper", READ, None)
        assert tokens.list_tokens() == []

    def test_a_demotion_at_the_same_moment_wins(self, accounts, tokens, jane, registry_database):
        accounts.set_password(accounts.invite("mary", "admin").token, PASSWORD)
        mary = accounts.verify_password("mary", PASSWORD)
        outcome = []

        def create():
            try:
                outcome.append(tokens.create(mary, "scraper", READ, None))
            except AccountError as exc:
                outcome.append(exc.code)

        with registry_database.superuser() as conn, conn.transaction():
            conn.execute("UPDATE users SET role = 'user' WHERE id = %s", [mary.id])
            creating = threading.Thread(target=create)
            creating.start()
            creating.join(0.5)
            assert creating.is_alive()  # it waits for the demotion
        creating.join(10)
        assert outcome == ["account_changed"]


class TestAnEndedToken:
    def test_revoked(self, tokens, jane):
        new = tokens.create(jane, "scraper", READ, 30)
        other = tokens.create(jane, "other", READ, None)
        tokens.revoke(new.id)
        assert tokens.find(new.token) is None
        assert tokens.find(other.token) is not None
        tokens.revoke(new.id)  # again changes nothing
        assert [token.status for token in tokens.list_tokens()] == ["active", "revoked"]

    def test_expired(self, tokens, jane, registry_database):
        new = tokens.create(jane, "scraper", READ, 30)
        (listed,) = tokens.list_tokens()
        assert listed.expires_at == new.expires_at
        assert listed.expires_at - listed.created_at == timedelta(days=30)
        with registry_database.superuser() as conn:
            conn.execute("UPDATE api_tokens SET expires_at = now() + interval '1 minute'")
            assert tokens.find(new.token) is not None
            conn.execute("UPDATE api_tokens SET expires_at = now()")
        assert tokens.find(new.token) is None
        assert tokens.list_tokens()[0].status == "expired"

    def test_no_such_token(self, tokens, jane):
        with refused("token_not_found"):
            tokens.revoke(1)
        for text in ("", TOKEN_PREFIX, "\ud800", "x" * 100_000):
            assert tokens.find(text) is None

    def test_another_kind_of_token_is_none(self, accounts, tokens, jane):
        """Neither a session's nor a link's token, nor this one as either of them."""
        assert tokens.find(accounts.open_session(jane)) is None
        assert tokens.find(accounts.invite("john", "user").token) is None
        new = tokens.create(jane, "scraper", READ, None)
        assert accounts.session_account(new.token) is None
        with pytest.raises(AccountError):
            accounts.set_password(new.token, PASSWORD)


class TestTheList:
    def test_the_last_use(self, tokens, jane, registry_database):
        """Written once a minute at most, so a busy program costs few writes."""
        new = tokens.create(jane, "scraper", READ, None)
        assert tokens.list_tokens()[0].last_used_at is None
        tokens.find(new.token)
        first = tokens.list_tokens()[0].last_used_at
        assert first is not None
        tokens.find(new.token)
        assert tokens.list_tokens()[0].last_used_at == first
        with registry_database.superuser() as conn:
            conn.execute("UPDATE api_tokens SET last_used_at = now() - interval '61 seconds'")
        tokens.find(new.token)
        assert tokens.list_tokens()[0].last_used_at > first

    def test_a_refused_token_is_not_used(self, tokens, jane):
        new = tokens.create(jane, "scraper", READ, None)
        tokens.revoke(new.id)
        tokens.find(new.token)
        assert tokens.list_tokens()[0].last_used_at is None

    def test_a_token_outlives_the_account_that_made_it(self, accounts, tokens, jane):
        accounts.set_password(accounts.invite("mary", "admin").token, PASSWORD)
        mary = accounts.verify_password("mary", PASSWORD)
        new = tokens.create(mary, "scraper", READ, None)
        assert tokens.list_tokens()[0].created_by == "mary"
        accounts.delete(mary.id)
        assert tokens.list_tokens()[0].created_by == "deleted user"
        assert tokens.find(new.token) is not None


class TestWhatIsStored:
    def test_never_the_token(self, tokens, jane, registry_database):
        secret = tokens.create(jane, "scraper", READ, 30).token.removeprefix(TOKEN_PREFIX)
        with registry_database.superuser() as conn:
            text = str(conn.execute("SELECT t::text FROM api_tokens AS t").fetchall())
        assert "scraper" in text
        # Any part of it, as text or as bytes, would be too much already.
        for start in range(len(secret) - 11):
            part = secret[start : start + 12]
            assert part not in text and part.encode().hex() not in text

    @pytest.mark.decision("D69")
    def test_the_app_can_neither_change_nor_delete_one(self, tokens, jane, registry_database):
        tokens.create(jane, "scraper", READ, None)
        for statement in (
            "UPDATE api_tokens SET permission = 'admin'",
            "UPDATE api_tokens SET token_hash = sha256('x')",
            "UPDATE api_tokens SET expires_at = NULL",
            "DELETE FROM api_tokens",
            "TRUNCATE api_tokens",
        ):
            with tokens._pool.connection() as conn:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(statement)
                conn.rollback()

    @pytest.mark.decision("D69")
    def test_no_other_role_has_a_right(self, role_database):
        with role_database.superuser() as conn:
            rows = conn.execute(
                "SELECT DISTINCT pg_get_userbyid(a.grantee)::text FROM pg_class AS c,"
                " aclexplode(c.relacl) AS a WHERE c.relname = 'api_tokens'"
                " AND a.grantee <> c.relowner"
            ).fetchall()
        assert rows == [(role_database.roles.app,)]
