"""Running backend-neutral tests on both backends.

`backend` is a test parameter ("sqlite", and "postgres" only when PGSERVICEFILE names the
test servers: tests/conftest.py adds it). A test marked `sqlite_only` tests a SQLite
mechanism and gets only "sqlite"; the marker's reason says which mechanism.

On PostgreSQL a storage gets a `con` for the tests' own SQL, written for SQLite: `?`
placeholders and `x'..'` blobs are translated, statements run on the main as its owner,
integer flags used as truth values compared with 0, and a statement that changes data
waits until the standby has replayed it.
"""

import re

from tests.postgres import cluster as clustermod

BACKENDS = ("sqlite", "postgres")
_BLOB = re.compile(r"x'([0-9a-fA-F]*)'")
# SQLite reads an integer flag as a truth value; PostgreSQL's smallint needs a comparison
_FLAG = re.compile(
    r"\b(WHERE|AND|OR|NOT)(\s+)((?:\w+\.)?(?:superseded|failed|valid))\b"
    r"(?!\s*(?:=|!=|<>|<|>|IS\b))"
)


def backends_for(item_markers):
    """The backends a test runs on."""
    if any(marker.name == "sqlite_only" for marker in item_markers):
        return ["sqlite"]
    return ["sqlite", "postgres"] if clustermod.configured() else ["sqlite"]


def translate(sql):
    sql = sql.replace("%", "%%").replace("?", "%s")
    sql = _FLAG.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)} <> 0", sql)
    return _BLOB.sub(lambda match: f"'\\x{match.group(1)}'::bytea", sql)


class SqlAdapter:
    """sqlite3-like execute() for a test database on the main."""

    def __init__(self, test_db):
        self.test_db = test_db
        self.conn = test_db.cluster.connect("main", test_db.name)
        self.conn.execute("SET search_path = testmon")

    def execute(self, sql, params=()):
        cursor = self.conn.execute(translate(sql), tuple(params))
        if cursor.description is None:
            self.test_db.wait_replayed()
        return cursor

    def close(self):
        self.conn.close()


def attach_adapter(storage, test_db):
    storage.con = SqlAdapter(test_db)
    original = storage.close

    def close():
        storage.con.close()
        original()

    storage.close = close
    return storage


def new_pg_db():
    """(storage, env_id) on a fresh PostgreSQL database, with `con` for SQL."""
    test_db = clustermod.cluster().new_database()
    storage = attach_adapter(test_db.open(), test_db)
    storage.test_db = test_db
    env_id, _ = storage.fetch_or_create_environment("default", "pkgs", "3.12")
    return storage, env_id


_REUSED = []


def reused_pg_db():
    """(storage, env_id) on one database emptied for each call (for property tests,
    which open a database per example)."""
    if not _REUSED:
        _REUSED.append(clustermod.cluster().new_database())
    test_db = _REUSED[0]
    test_db.sql(
        "TRUNCATE environment, observation, observation_dep, dep_fp, fp_match, "
        "collection_snapshot, session CASCADE"
    )
    storage = attach_adapter(test_db.open(), test_db)
    env_id, _ = storage.fetch_or_create_environment("default", "pkgs", "3.12")
    return storage, env_id


class PgSharedDb(str):
    """A shared PostgreSQL database for the end-to-end suites: the locator itself (what
    TESTMON_SHARED_DB is given), with its test database."""

    test_db = None


def shared_database(path, backend):
    """The suites' shared database: initialized at path on SQLite, or a fresh PostgreSQL
    database (path unused)."""
    if backend != "postgres":
        from tests.shared.helpers import init_db  # pylint: disable=import-outside-toplevel

        return init_db(path)
    test_db = clustermod.cluster().new_database()
    handle = PgSharedDb(test_db.locator)
    handle.test_db = test_db
    return handle


def query(shared_db, sql, params=()):
    """Rows of sql (SQLite dialect) on the shared database, either backend."""
    if isinstance(shared_db, PgSharedDb):
        adapter = SqlAdapter(shared_db.test_db)
        try:
            cursor = adapter.execute(sql, params)
            return cursor.fetchall() if cursor.description else []
        finally:
            adapter.close()
    import sqlite3  # pylint: disable=import-outside-toplevel

    con = sqlite3.connect(str(shared_db), timeout=60)
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()
