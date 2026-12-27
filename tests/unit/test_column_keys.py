"""
Encrypted columns and their data keys, on a real server (D61, D6).

The product encrypts no column before WI-2.7, so the tests bring a table.
"""

import logging
import secrets
import threading

import psycopg
import pytest

from sec_semantic_search.config import get_settings
from sec_semantic_search.core import ColumnKeyError
from sec_semantic_search.database import postgres
from sec_semantic_search.database.postgres import open_pool
from sec_semantic_search.keys import ColumnKeys, EncryptedColumn, columns, open_key_service
from sec_semantic_search.keys.services import KeyFile
from tests.key_services import KEY_IDS, fake_clouds
from tests.postgres import point_column_key_at, point_settings_at

pytestmark = [pytest.mark.security, pytest.mark.decision("D61")]

NAME = EncryptedColumn("people", "name")
MAIL = EncryptedColumn("people", "mail")
VALUE = "Jane Doe \u00fc"


@pytest.fixture
def database(role_database, monkeypatch):
    with role_database.superuser() as conn:
        conn.execute(
            "CREATE TABLE people (id bigint PRIMARY KEY, name bytea, mail bytea);"
            f"GRANT SELECT, INSERT, UPDATE ON people TO {role_database.roles.app}"
        )
    monkeypatch.setattr(columns, "ENCRYPTED_COLUMNS", (NAME, MAIL))
    return role_database


@pytest.fixture
def pool(database):
    pool = open_pool(database.target(database.roles.app), max_size=6)
    yield pool
    pool.close()


@pytest.fixture
def key_file(tmp_path, monkeypatch):
    return point_column_key_at(tmp_path, monkeypatch)


@pytest.fixture
def keys(pool, key_file) -> ColumnKeys:
    return ColumnKeys.open(pool, open_key_service())


def store(keys, pool, row_id: int, value: str = VALUE, column: EncryptedColumn = NAME) -> bytes:
    with pool.connection() as conn:
        stored = keys.encrypt(conn, column, row_id, value)
        conn.execute(
            f"INSERT INTO people (id, {column.column}) VALUES (%s, %s)"
            f" ON CONFLICT (id) DO UPDATE SET {column.column} = excluded.{column.column}",
            [row_id, stored],
        )
    return stored


def read(keys, pool, row_id: int, column: EncryptedColumn = NAME) -> str:
    with pool.connection() as conn:
        stored = conn.execute(
            f"SELECT {column.column} FROM people WHERE id = %s", [row_id]
        ).fetchone()[0]
        return keys.decrypt(conn, column, row_id, stored)


def versions(pool, column: EncryptedColumn = NAME) -> list[int]:
    with pool.connection() as conn:
        rows = conn.execute(
            f"SELECT {column.column} FROM people WHERE {column.column} IS NOT NULL ORDER BY id"
        ).fetchall()
    return [int.from_bytes(stored[1:5], "big") for (stored,) in rows]


def data_keys(pool) -> list[tuple]:
    with pool.connection() as conn:
        return conn.execute(
            "SELECT version, locked_by, locked_key FROM data_keys ORDER BY version"
        ).fetchall()


class TestAValue:
    @pytest.mark.parametrize("value", [VALUE, "", "x" * 10_000, "a\0b"])
    def test_comes_back(self, keys, pool, value):
        store(keys, pool, 1, value)
        assert read(keys, pool, 1) == value

    def test_is_not_readable_in_the_database(self, keys, pool, database):
        store(keys, pool, 1)
        with database.superuser() as conn:
            row = conn.execute("SELECT name FROM people").fetchone()[0]
        assert VALUE.encode() not in row and b"Jane" not in row

    def test_twice_the_same_looks_different(self, keys, pool):
        assert store(keys, pool, 1) != store(keys, pool, 1)

    def test_belongs_to_its_row_and_column(self, keys, pool, monkeypatch):
        """Copied to another place by someone who can write to the database."""
        other_table = EncryptedColumn("others", "name")
        monkeypatch.setattr(columns, "ENCRYPTED_COLUMNS", (NAME, MAIL, other_table))
        with pool.connection() as conn:
            stored = keys.encrypt(conn, NAME, 1, VALUE)
            assert keys.decrypt(conn, NAME, 1, stored) == VALUE
            for column, row_id in ((NAME, 2), (NAME, 11), (MAIL, 1), (other_table, 1)):
                with pytest.raises(ColumnKeyError, match="cannot be read"):
                    keys.decrypt(conn, column, row_id, stored)

    def test_no_two_places_look_alike(self):
        places = [
            columns._place(EncryptedColumn(table, column), row_id, version)
            for table, column in (("ab", "c"), ("a", "bc"))
            for row_id, version in ((1, 11), (11, 1), (1, 1))
        ]
        assert len(set(places)) == len(places)

    @pytest.mark.parametrize("position", [0, 4, 5, 16, 17, -1])
    def test_a_changed_byte_is_refused(self, keys, pool, position):
        with pool.connection() as conn:
            stored = bytearray(keys.encrypt(conn, NAME, 1, VALUE))
            stored[position] ^= 0x80
            with pytest.raises(ColumnKeyError) as raised:
                keys.decrypt(conn, NAME, 1, bytes(stored))
        assert "Jane" not in str(raised.value)

    @pytest.mark.parametrize("stored", [b"", b"\x01", b"Jane Doe, in plain text, unencrypted"])
    def test_what_was_never_encrypted_is_refused(self, keys, pool, stored):
        with pool.connection() as conn, pytest.raises(ColumnKeyError, match="cannot be read"):
            keys.decrypt(conn, NAME, 1, stored)

    def test_only_a_listed_column(self, keys, pool):
        """A rotation would miss any other."""
        with pool.connection() as conn, pytest.raises(ValueError, match="ENCRYPTED_COLUMNS"):
            keys.encrypt(conn, EncryptedColumn("people", "id"), 1, VALUE)

    def test_only_inside_a_transaction(self, keys, pool, database):
        """Without one the lock ends at once, and a rotation could miss the value."""
        with psycopg.connect(
            **database.target(database.roles.app).parameters(), autocommit=True
        ) as conn:
            with pytest.raises(RuntimeError, match="needs the transaction"):
                keys.encrypt(conn, NAME, 1, VALUE)


@pytest.mark.decision("D6")
class TestTheStart:
    def test_the_first_makes_one_data_key_and_the_next_keeps_it(self, keys, pool):
        store(keys, pool, 1)
        before = data_keys(pool)
        assert [row[:2] for row in before] == [(1, "file")]
        again = ColumnKeys.open(pool, open_key_service())
        assert data_keys(pool) == before
        assert read(again, pool, 1) == VALUE

    def test_two_first_starts_at_once_share_one_data_key(self, pool, key_file):
        ready, opened = threading.Barrier(4), []

        def start():
            ready.wait()
            opened.append(ColumnKeys.open(pool, open_key_service()))

        threads = [threading.Thread(target=start) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert len(data_keys(pool)) == 1
        for number, writer in enumerate(opened):
            store(writer, pool, number)
        assert len(opened) == 4
        assert {read(opened[0], pool, number) for number in range(4)} == {VALUE}

    def test_another_master_key_is_refused(self, keys, pool, tmp_path, monkeypatch):
        point_column_key_at(tmp_path, monkeypatch)
        with pytest.raises(ColumnKeyError, match="Data key 1 cannot be unlocked"):
            ColumnKeys.open(pool, open_key_service())
        assert len(data_keys(pool)) == 1

    def test_one_unreadable_data_key_among_several_is_refused(self, keys, pool, database):
        """Otherwise the values it encrypts would turn out lost only later."""
        keys.rotate()
        with database.superuser() as conn:
            conn.execute("UPDATE data_keys SET locked_key = 'x' WHERE version = 1")
        with pytest.raises(ColumnKeyError, match="Data key 1 cannot be unlocked"):
            ColumnKeys.open(pool, open_key_service())

    def test_swapped_data_keys_are_refused(self, keys, pool, database):
        keys.rotate()
        with database.superuser() as conn:
            conn.execute(
                "UPDATE data_keys SET locked_key ="
                " (SELECT locked_key FROM data_keys AS o WHERE o.version = 3 - data_keys.version)"
            )
        with pytest.raises(ColumnKeyError, match="Data key 1 cannot be unlocked"):
            ColumnKeys.open(pool, open_key_service())

    @pytest.mark.parametrize("missing", ["not set", "no file", "another key"])
    def test_the_api_does_not_start_without_its_key(
        self, role_database, tmp_path, monkeypatch, missing
    ):
        from fastapi.testclient import TestClient

        from sec_semantic_search.api.app import create_app

        point_settings_at(role_database, tmp_path, monkeypatch)
        monkeypatch.setattr(get_settings().database, "chroma_path", str(tmp_path / "chroma"))
        with TestClient(create_app()) as client:
            assert client.get("/api/health").status_code == 200
        if missing == "another key":
            point_column_key_at(tmp_path, monkeypatch)
        else:
            path = None if missing == "not set" else str(tmp_path / "missing")
            monkeypatch.setattr(get_settings().column_key, "file", path)
        opened, open_one = [], postgres.open_pool

        def recorded(*args, **kwargs):
            opened.append(open_one(*args, **kwargs))
            return opened[-1]

        monkeypatch.setattr(postgres, "open_pool", recorded)
        with pytest.raises(ColumnKeyError):
            with TestClient(create_app()):
                pass
        # Without a key the database is not even asked.
        assert [pool.closed for pool in opened] == ([True] if missing == "another key" else [])


class TestRotation:
    def test_every_value_gets_the_new_key(self, keys, pool, monkeypatch):
        monkeypatch.setattr(columns, "BATCH_SIZE", 3)
        for row_id in range(-1, 9):
            store(keys, pool, row_id, f"name {row_id}")
        store(keys, pool, 100, "mail", MAIL)  # its name stays NULL
        assert keys.rotate() == columns.Rotation(version=2, values=11)
        assert versions(pool) == [2] * 10 and versions(pool, MAIL) == [2]
        assert [read(keys, pool, n) for n in range(-1, 9)] == [f"name {n}" for n in range(-1, 9)]
        assert [row[0] for row in data_keys(pool)] == [1, 2]
        store(keys, pool, 9)
        assert versions(pool)[-1] == 2

    def test_old_values_are_read_while_it_runs(self, keys, pool, monkeypatch):
        """And by a process that started before the new version existed."""
        running = ColumnKeys.open(pool, open_key_service())
        for row_id in range(4):
            store(keys, pool, row_id)
        monkeypatch.setattr(columns, "BATCH_SIZE", 1)
        seen, seal = [], ColumnKeys._seal

        def watched(*args):
            if threading.current_thread() is threading.main_thread():
                seen.append(({read(running, pool, n) for n in range(4)}, set(versions(pool))))
            return seal(*args)

        monkeypatch.setattr(ColumnKeys, "_seal", staticmethod(watched))
        keys.rotate()
        assert [values for values, _ in seen] == [{VALUE}] * 4
        assert {1, 2} in [mixed for _, mixed in seen]

    def test_an_interrupted_one_is_finished_by_the_next(self, keys, pool, monkeypatch):
        for row_id in range(4):
            store(keys, pool, row_id)
        monkeypatch.setattr(columns, "BATCH_SIZE", 2)
        seal, count = ColumnKeys._seal, iter(range(10))

        def fails(*args):
            if next(count) == 3:
                raise KeyboardInterrupt
            return seal(*args)

        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr(ColumnKeys, "_seal", staticmethod(fails))
            keys.rotate()
        assert versions(pool) == [2, 2, 1, 1]
        assert {read(keys, pool, row_id) for row_id in range(4)} == {VALUE}
        assert keys.rotate() == columns.Rotation(version=3, values=4)
        assert versions(pool) == [3] * 4

    def test_a_write_in_progress_is_not_missed(self, keys, pool):
        """The new version waits for a transaction that encrypts with the old one."""
        rotated = threading.Event()
        thread = threading.Thread(target=lambda: (keys.rotate(), rotated.set()))
        with pool.connection() as conn:
            stored = keys.encrypt(conn, NAME, 1, VALUE)
            conn.execute("INSERT INTO people (id, name) VALUES (1, %s)", [stored])
            thread.start()
            assert not rotated.wait(1)
            assert len(data_keys(pool)) == 1
        thread.join(20)
        assert versions(pool) == [2]
        assert read(keys, pool, 1) == VALUE

    def test_two_at_once_leave_everything_on_the_newest(self, keys, pool, monkeypatch):
        monkeypatch.setattr(columns, "BATCH_SIZE", 2)
        for row_id in range(12):
            store(keys, pool, row_id)
        other = ColumnKeys.open(pool, open_key_service())
        threads = [threading.Thread(target=k.rotate) for k in (keys, other)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        assert set(versions(pool)) == {len(data_keys(pool))}
        assert {read(keys, pool, row_id) for row_id in range(12)} == {VALUE}

    def test_a_newer_value_is_never_taken_back(self, keys, pool):
        """As when another rotation is a version ahead."""
        store(keys, pool, 1)
        keys.rotate()
        assert keys._reencrypt(NAME, 1) == (0, 0)
        assert versions(pool) == [2]

    def test_a_damaged_value_is_reported_and_the_others_go_on(
        self, keys, pool, database, monkeypatch, caplog
    ):
        monkeypatch.setattr(columns, "BATCH_SIZE", 2)
        monkeypatch.setattr(logging.getLogger("sec_semantic_search"), "propagate", True)
        for row_id in range(5):
            store(keys, pool, row_id)
        with database.superuser() as conn:
            conn.execute(
                "UPDATE people SET name = set_byte(name, 20, 255 - get_byte(name, 20)) WHERE id = 1"
            )
        with pytest.raises(ColumnKeyError, match=r"1 encrypted value\(s\) could not be read"):
            keys.rotate()
        assert versions(pool) == [2, 1, 2, 2, 2]
        assert "people.name of row 1 cannot be read" in caplog.text


class TestANewMasterKey:
    def test_the_data_keys_are_locked_again_and_no_value_changes(self, keys, pool, tmp_path):
        stored = store(keys, pool, 1)
        keys.rotate()
        store(keys, pool, 2)
        old, before = open_key_service(), data_keys(pool)
        path = tmp_path / "new"
        path.write_text(secrets.token_hex(32))
        assert keys.relock(KeyFile(str(path))) == 2
        assert not {row[2] for row in before} & {row[2] for row in data_keys(pool)}
        assert versions(pool) == [2, 2] and stored
        again = ColumnKeys.open(pool, KeyFile(str(path)))
        assert read(again, pool, 1) == read(again, pool, 2) == VALUE
        with pytest.raises(ColumnKeyError, match="cannot be unlocked"):
            ColumnKeys.open(pool, old)

    @pytest.mark.decision("D121")
    @pytest.mark.parametrize("source", sorted(KEY_IDS))
    def test_from_the_file_to_a_cloud(self, keys, pool, tmp_path, monkeypatch, source):
        store(keys, pool, 1)
        with fake_clouds(tmp_path, monkeypatch):
            settings = get_settings().column_key
            monkeypatch.setattr(settings, "source", source)
            monkeypatch.setattr(settings, "id", KEY_IDS[source])
            with pytest.raises(ColumnKeyError, match=f"by file, but COLUMN_KEY_SOURCE is {source}"):
                ColumnKeys.open(pool, open_key_service())
            keys.relock(open_key_service())
            again = ColumnKeys.open(pool, open_key_service())
            assert read(again, pool, 1) == VALUE
            assert again.rotate().values == 1
            assert read(again, pool, 1) == VALUE

    def test_a_rotation_meanwhile_stops_it(self, keys, pool, tmp_path):
        other = ColumnKeys.open(pool, open_key_service())
        path = tmp_path / "new"
        path.write_text(secrets.token_hex(32))
        new = KeyFile(str(path))
        lock, rotated = new.lock, []

        class Slow(KeyFile):
            def lock(self, data_key, context):
                if not rotated:
                    rotated.append(other.rotate())
                return lock(data_key, context)

        with pytest.raises(ColumnKeyError, match="nothing was done"):
            keys.relock(Slow(str(path)))
        assert len(ColumnKeys.open(pool, open_key_service())._ciphers) == 2

    def test_a_service_that_does_not_give_the_key_back_is_not_used(self, keys, pool, key_file):
        class Broken(KeyFile):
            def unlock(self, locked, context):
                return bytes(32)

        before = data_keys(pool)
        with pytest.raises(ColumnKeyError, match="did not return the data key"):
            keys.relock(Broken(str(key_file)))
        with pytest.raises(ColumnKeyError, match="did not return the data key"):
            ColumnKeys(pool, Broken(str(key_file)))._add_version(after=1)
        assert data_keys(pool) == before


@pytest.mark.decision("D69")
class TestTheTable:
    def test_the_rights_on_it(self, role_database):
        with role_database.superuser() as conn:
            table = conn.execute(
                "SELECT pg_get_userbyid(a.grantee), a.privilege_type FROM pg_class AS c,"
                " aclexplode(c.relacl) AS a"
                " WHERE c.relname = 'data_keys' AND a.grantee <> c.relowner"
            ).fetchall()
            cells = conn.execute(
                "SELECT pg_get_userbyid(a.grantee), attname::text, a.privilege_type"
                " FROM pg_attribute, aclexplode(attacl) AS a"
                " WHERE attrelid = 'data_keys'::regclass"
            ).fetchall()
        app = role_database.roles.app
        assert set(table) == {(app, "SELECT"), (app, "INSERT")}
        assert set(cells) == {(app, "locked_by", "UPDATE"), (app, "locked_key", "UPDATE")}

    def test_it_holds_no_data_key_in_plain_form(self, pool, key_file):
        made = []

        class Watched(KeyFile):
            def lock(self, data_key, context):
                made.append(data_key)
                return super().lock(data_key, context)

        keys = ColumnKeys.open(pool, Watched(str(key_file)))
        keys.rotate()
        assert [len(data_key) for data_key in made] == [32, 32] and made[0] != made[1]
        for _, _, locked in data_keys(pool):
            assert all(data_key[:8] not in locked for data_key in made)
