"""A failed upgrade must not keep a transaction open while a traceback is retained."""

import asyncio
import sqlite3
from contextlib import closing

import pytest

from chat_dynamics.sdk import SQLiteStore


class InterruptedStore(SQLiteStore):
    def __init__(self, path):
        super().__init__(path, schema_version=2)
        self.pending = True
        self.failed_connection = None

    def _apply_schema(self, conn, current_version):
        assert current_version == 1
        conn.execute("INSERT INTO entries VALUES (2, 'new')")
        if self.pending:
            self.failed_connection = conn
            raise sqlite3.OperationalError("interrupted upgrade")


def test_independent_connection_can_retry_even_with_traceback(tmp_path):
    path = tmp_path / "upgrade.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE _sdk_schema_meta (key TEXT PRIMARY KEY,value TEXT NOT NULL);
            INSERT INTO _sdk_schema_meta VALUES ('schema_version','1');
            CREATE TABLE entries (key INTEGER PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO entries VALUES (1, 'keep');
        """)
    store = InterruptedStore(path)
    try:
        with pytest.raises(sqlite3.OperationalError, match="interrupted upgrade") as error:
            store.init()
        assert error.value.__traceback__ and store._conn is None
        with closing(sqlite3.connect(path, timeout=.02)) as check, check:
            check.execute("BEGIN IMMEDIATE")
            assert check.execute("SELECT * FROM entries").fetchall() == [(1, "keep")]
            assert check.execute("SELECT value FROM _sdk_schema_meta WHERE key='schema_version'").fetchone() == ("1",)
        with pytest.raises(sqlite3.ProgrammingError):
            store.failed_connection.execute("SELECT 1")
        store.pending = False
        store.init()
        store.close()
        store.init()
        assert store.fetchall("SELECT * FROM entries ORDER BY key") == [{"key": 1, "value": "keep"}, {"key": 2, "value": "new"}]
        assert store.fetchone("SELECT value FROM _sdk_schema_meta WHERE key='schema_version'")["value"] == "2"
    finally:
        if store.failed_connection:
            store.failed_connection.close()
        store.close()


@pytest.mark.parametrize("interrupt", [RuntimeError, asyncio.CancelledError])
@pytest.mark.parametrize("outer_dml", [False, True])
def test_nested_write_does_not_commit_before_its_owner(tmp_path, interrupt, outer_dml):
    path = tmp_path / "nested.db"
    store = SQLiteStore(path)
    try:
        store.init()
        store.execute("CREATE TABLE entries (key INTEGER PRIMARY KEY)")
        with pytest.raises(interrupt):
            with store.transaction() as db:
                if outer_dml:
                    db.execute("INSERT INTO entries VALUES (1)")
                store.execute("INSERT INTO entries VALUES (2)")
                raise interrupt("interrupted")
        assert not db.in_transaction
        store.execute("INSERT INTO entries VALUES (3)")
        with closing(sqlite3.connect(path)) as check:
            assert check.execute("SELECT key FROM entries").fetchall() == [(3,)]
    finally:
        store.close()


def test_failed_savepoint_can_be_retried_in_outer_write(tmp_path):
    store = SQLiteStore(tmp_path / "nested-failure.db")
    try:
        store.init()
        store.execute("CREATE TABLE entries (key INTEGER PRIMARY KEY)")
        with store.transaction() as db:
            db.execute("INSERT INTO entries VALUES (1)")
            db.set_authorizer(lambda kind, *args: sqlite3.SQLITE_DENY if kind == sqlite3.SQLITE_SAVEPOINT else sqlite3.SQLITE_OK)
            with pytest.raises(sqlite3.DatabaseError):
                store.execute("INSERT INTO entries VALUES (2)")
            db.set_authorizer(None)
            store.execute("INSERT INTO entries VALUES (3)")
        assert store._tx_depth == 0
        assert store.fetchall("SELECT key FROM entries ORDER BY key") == [{"key": 1}, {"key": 3}]
    finally:
        store.close()
