"""
The EDGAR identity on the profile, on a real server (D68, D61).

What can be stored, how it is stored, and who can take it away. The routes
and the ingest are in ``tests/api/integration/test_edgar_identity.py``.
"""

from dataclasses import fields

import httpx
import psycopg
import pytest

from sec_semantic_search.core import AccountError, ColumnKeyError
from sec_semantic_search.identity import AccountSummary, EdgarIdentity
from sec_semantic_search.keys import EDGAR_EMAIL, EDGAR_NAME, ENCRYPTED_COLUMNS

pytestmark = [pytest.mark.security, pytest.mark.decision("D68")]

PASSWORD = "correct horse battery"
JANE = EdgarIdentity("Jane Q. Doe", "jane.doe@example.com")
JOHN = EdgarIdentity("John Roe", "john@example.org")


@pytest.fixture
def jane(accounts) -> int:
    accounts.set_password(accounts.create_first_admin("jane").token, PASSWORD)
    return accounts.account_id("jane")


@pytest.fixture
def john(accounts, jane) -> int:
    accounts.set_password(accounts.invite("john", "user").token, PASSWORD)
    return accounts.account_id("john")


def is_set(accounts) -> dict[str, bool]:
    return {user.username: user.edgar_identity_set for user in accounts.list_accounts()}


class TestWhatCanBeSent:
    """SEC gets it in an HTTP header, so only what one can hold is stored."""

    def test_surrounding_spaces_go(self):
        assert EdgarIdentity.checked("  Jane Q. Doe ", "\tjane.doe@example.com\n") == JANE

    @pytest.mark.parametrize(
        ("name", "email"),
        [
            ("Jo", "a@b.c"),
            ("O'Neil & Sons (Research), Inc.", "first+last@sub.example.co.uk"),
            ("n" * 200, "e" * 242 + "@example.com"),
        ],
    )
    def test_accepted_ones_fit_a_header(self, name, email):
        identity = EdgarIdentity.checked(name, email)
        sent = httpx.Request(
            "GET", "https://x.test", headers={"User-Agent": f"{identity.name} {identity.email}"}
        )
        assert sent.headers.raw[-1][1].decode("ascii") == f"{name} {email}"

    @pytest.mark.parametrize(
        "name",
        ["", " ", "J", "n" * 201, "Jan\u00e9 Doe", "I\u015f\u0131k", "\u674e\u96f7", "\ud800 Doe"]
        + [f"Jane{character}Doe" for character in "\r\n\t\0\x0b\x1b\x7f\x85\u2028"]
        + ["Jane\r\nX-Injected: yes"],
    )
    def test_refused_names(self, name):
        with pytest.raises(AccountError) as refused:
            EdgarIdentity.checked(name, JANE.email)
        assert refused.value.code == "edgar_name_refused"
        assert len(name) < 2 or name not in str(refused.value)

    @pytest.mark.parametrize(
        "email",
        ["", "jane", "jane@example", "@example.com", "a b@example.com", "a@b@example.com"]
        + ["j\u00e4ne@example.com", "jane@example.com\r\nX: y", "jane@exam\0ple.com", "\udc00@b.c"]
        + ["e" * 243 + "@example.com"],
    )
    def test_refused_addresses(self, email):
        with pytest.raises(AccountError) as refused:
            EdgarIdentity.checked(JANE.name, email)
        assert refused.value.code == "edgar_email_refused"
        assert not email or email not in str(refused.value)

    def test_repr_hides_it(self):
        assert "Jane" not in repr(JANE) and "example" not in repr(JANE)


class TestTheStore:
    def test_each_account_has_its_own(self, edgar_identities, jane, john):
        assert edgar_identities.get(jane) is None
        edgar_identities.set(jane, JANE)
        assert edgar_identities.get(john) is None
        edgar_identities.set(john, JOHN)
        assert (edgar_identities.get(jane), edgar_identities.get(john)) == (JANE, JOHN)
        edgar_identities.set(jane, JOHN)
        assert edgar_identities.get(jane) == JOHN
        edgar_identities.delete(jane)
        edgar_identities.delete(jane)  # none left: nothing happens
        assert (edgar_identities.get(jane), edgar_identities.get(john)) == (None, JOHN)

    def test_an_unknown_account_has_none(self, edgar_identities):
        assert edgar_identities.get(999_999) is None

    def test_sessions_and_a_sign_in_under_way_are_not_affected(
        self, accounts, edgar_identities, jane
    ):
        """``open_session()`` refuses an account that changed; this is no such change."""
        proven = accounts.verify_password("jane", PASSWORD)
        session = accounts.open_session(proven)
        edgar_identities.set(jane, JANE)
        edgar_identities.delete(jane)
        assert accounts.session_account(session).id == jane
        assert accounts.open_session(proven) is not None

    def test_only_an_active_account_gets_one(self, accounts, edgar_identities, jane, john):
        """The request began before an admin disabled or deleted the account."""
        accounts.disable(john)
        with pytest.raises(AccountError, match="changed at the same moment"):
            edgar_identities.set(john, JOHN)
        accounts.enable(john)
        assert edgar_identities.get(john) is None
        accounts.delete(john)
        with pytest.raises(AccountError, match="changed at the same moment"):
            edgar_identities.set(john, JOHN)

    def test_disable_keeps_it_and_delete_removes_it(
        self, accounts, edgar_identities, jane, john, registry_database
    ):
        """Disable can be taken back (D65)."""
        edgar_identities.set(john, JOHN)
        accounts.disable(john)
        accounts.enable(john)
        assert edgar_identities.get(john) == JOHN
        accounts.delete(john)
        with registry_database.superuser() as conn:
            left = conn.execute(
                "SELECT count(*) FROM users WHERE edgar_name IS NOT NULL"
            ).fetchone()[0]
        assert left == 0


class TestWhatIsStored:
    def test_only_encrypted(self, edgar_identities, jane, registry_database):
        edgar_identities.set(jane, JANE)
        with registry_database.superuser() as conn:
            name, email, everything = conn.execute(
                "SELECT edgar_name, edgar_email, users::text FROM users WHERE id = %s", [jane]
            ).fetchone()
        for text in ("Jane", "Doe", "jane.doe", "example.com"):
            assert text.encode() not in name + email
            assert text not in everything
            assert text.encode().hex() not in everything

    def test_bound_to_its_account_and_column(self, edgar_identities, jane, john, registry_database):
        """Whoever can write to the database cannot give one user's to another."""
        edgar_identities.set(jane, JANE)
        with registry_database.superuser() as conn:
            conn.execute(
                "UPDATE users SET (edgar_name, edgar_email) ="
                " (SELECT edgar_name, edgar_email FROM users WHERE id = %s) WHERE id = %s",
                [jane, john],
            )
            conn.execute(
                "UPDATE users SET edgar_name = edgar_email, edgar_email = edgar_name WHERE id = %s",
                [jane],
            )
        for account in (jane, john):
            with pytest.raises(ColumnKeyError) as unreadable:
                edgar_identities.get(account)
            assert "Jane" not in str(unreadable.value)

    def test_one_that_cannot_be_read_can_be_replaced(
        self, edgar_identities, jane, registry_database
    ):
        """After a lost column key, for example."""
        edgar_identities.set(jane, JANE)
        with registry_database.superuser() as conn:
            conn.execute("UPDATE users SET edgar_name = 'damaged' WHERE id = %s", [jane])
        edgar_identities.set(jane, JOHN)
        assert edgar_identities.get(jane) == JOHN

    @pytest.mark.parametrize("column", ["edgar_name", "edgar_email"])
    def test_never_half_of_it(self, edgar_identities, jane, registry_database, column):
        edgar_identities.set(jane, JANE)
        with registry_database.superuser() as conn, pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(f"UPDATE users SET {column} = NULL")

    @pytest.mark.decision("D61")
    def test_a_rotation_reaches_it(self, edgar_identities, jane, john, registry_database):
        assert {EDGAR_NAME, EDGAR_EMAIL} <= set(ENCRYPTED_COLUMNS)
        edgar_identities.set(jane, JANE)
        edgar_identities.set(john, JOHN)
        rotation = edgar_identities._keys.rotate()
        assert (rotation.version, rotation.values) == (2, 4)
        with registry_database.superuser() as conn:
            stored = [
                value
                for row in conn.execute(
                    "SELECT edgar_name, edgar_email FROM users WHERE id = ANY(%s)", [[jane, john]]
                )
                for value in row
            ]
        assert {int.from_bytes(value[1:5], "big") for value in stored} == {2}
        assert (edgar_identities.get(jane), edgar_identities.get(john)) == (JANE, JOHN)


class TestWhatAdminsSee:
    def test_only_whether_it_is_set(self, accounts, edgar_identities, jane, john):
        edgar_identities.set(john, JOHN)
        assert is_set(accounts) == {"jane": False, "john": True}
        assert "John Roe" not in repr(accounts.list_accounts())
        assert [f.name for f in fields(AccountSummary) if "edgar" in f.name] == [
            "edgar_identity_set"
        ]
        edgar_identities.delete(john)
        assert is_set(accounts) == {"jane": False, "john": False}
