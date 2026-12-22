"""The disposable PostgreSQL servers of the tests, found only through PGSERVICEFILE.

The file names two superuser entries (tests/postgres/servers.py writes them):
`testmon-test-main` and `testmon-test-standby`. Each test database is a fresh database on
those servers, named by its own pair of libpq services `<name>-write` and `<name>-read`,
written to a service file of this process; that file replaces PGSERVICEFILE for the rest of
the session (subprocesses inherit it), so testmon finds a test database exactly as it finds
the real one.
"""

import atexit
import os
import shutil
import tempfile
import time
import uuid

BASE_ENV = "TESTMON_PG_BASE_SERVICEFILE"  # the servers' file, kept once replaced
MAIN = "testmon-test-main"
STANDBY = "testmon-test-standby"


def configured():
    """The PostgreSQL parametrization exists only when PGSERVICEFILE is set."""
    return bool(os.environ.get(BASE_ENV) or os.environ.get("PGSERVICEFILE"))


def _format(entries):
    chunks = []
    for name, params in entries.items():
        lines = [f"[{name}]"] + [f"{key}={value}" for key, value in params.items()]
        chunks.append("\n".join(lines) + "\n")
    return "\n".join(chunks)


class TestDatabase:  # pylint: disable=too-many-instance-attributes
    """One database on the test servers, with its write and read services."""

    __test__ = False

    def __init__(self, cluster, name):
        self.cluster = cluster
        self.name = name
        self.identity = None
        self.write = dict(cluster.main, dbname=name)
        main_host, main_port = cluster.main["host"], cluster.main["port"]
        self.read = dict(
            cluster.standby,
            dbname=name,
            host=f"{cluster.standby['host']},{main_host}",
            port=f"{cluster.standby['port']},{main_port}",
        )

    @property
    def locator(self):
        return f"pg-service:{self.name}"

    @property
    def location(self):
        from testmon.config import DbLocation  # pylint: disable=import-outside-toplevel

        return DbLocation(self.locator, True, "cli", self.name)

    def publish(self, expect=True):
        """Write this database's entries (expecting its identity unless expect=False)."""
        write, read = dict(self.write), dict(self.read)
        if expect and self.identity:
            for entry in (write, read):
                if "options" not in entry:
                    entry["options"] = f"-c testmon.identity={self.identity}"
        self.cluster.entries[f"{self.name}-write"] = write
        self.cluster.entries[f"{self.name}-read"] = read
        self.cluster.write_file()

    def init(self):
        """testmon-admin init, as a user runs it once; the entries then expect its identity."""
        from testmon import db as dbmod  # pylint: disable=import-outside-toplevel

        self.publish(expect=False)
        with dbmod.open_database(self.location, create=True) as database:
            self.identity = database.routing_info()["identity"]
        self.publish()
        self.wait_replayed()
        return self

    def open(self, **kwargs):
        from testmon import db as dbmod  # pylint: disable=import-outside-toplevel

        return dbmod.open_database(self.location, **kwargs)

    def sql(self, query, params=(), on="main"):
        """Run SQL as the servers' superuser in this database (search_path testmon)."""
        conn = self.cluster.connect(on, self.name)
        try:
            conn.execute("SET search_path = testmon")
            cursor = conn.execute(query, params)
            return cursor.fetchall() if cursor.description else cursor.rowcount
        finally:
            conn.close()

    def wait_replayed(self, timeout=30):
        """Until the standby has replayed everything the main has written so far."""
        self.cluster.wait_replayed(timeout)

    def through(self, main=None, standby=None, expect=True):
        """Reach the servers through relays (tests/postgres/relay.py): main, the main's
        relay, in both services; standby, the standby's, first in the read service."""
        main_host, main_port = self.cluster.main["host"], self.cluster.main["port"]
        if main is not None:
            main_host, main_port = "127.0.0.1", str(main.port)
        standby_host = self.cluster.standby["host"]
        standby_port = self.cluster.standby["port"]
        if standby is not None:
            standby_host, standby_port = "127.0.0.1", str(standby.port)
        self.write.update(host=main_host, port=main_port)
        self.read.update(
            host=f"{standby_host},{main_host}", port=f"{standby_port},{main_port}"
        )
        self.publish(expect=expect)
        return self

    def wait_received(self, timeout=30):
        """Until the standby has received (not necessarily replayed) all the main wrote."""
        main = self.cluster.connect("main")
        standby = self.cluster.connect("standby")
        try:
            main.execute(
                "SELECT pg_switch_wal()"
            )  # flush what asynchronous commits left
            target = main.execute("SELECT pg_current_wal_flush_lsn()::text").fetchone()[
                0
            ]
            deadline = time.time() + timeout
            while not standby.execute(
                "SELECT pg_wal_lsn_diff(pg_last_wal_receive_lsn(), %s::pg_lsn) >= 0",
                (target,),
            ).fetchone()[0]:
                if time.time() > deadline:
                    raise AssertionError("the standby did not receive the main's WAL")
                time.sleep(0.02)
        finally:
            main.close()
            standby.close()

    def drop(self):
        self.cluster.entries.pop(f"{self.name}-write", None)
        self.cluster.entries.pop(f"{self.name}-read", None)
        conn = self.cluster.connect("main")
        try:
            conn.execute(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)')
        finally:
            conn.close()


class Cluster:
    """The test servers of this process (one per process: see cluster())."""

    def __init__(self):
        from testmon import pg  # pylint: disable=import-outside-toplevel

        base = os.environ.get(BASE_ENV) or os.environ["PGSERVICEFILE"]
        with open(base, encoding="utf-8") as file:
            sections = pg.parse_service_file(file.read())
        self.main = sections[MAIN]
        self.standby = sections[STANDBY]
        self.workdir = tempfile.mkdtemp(prefix="testmon-pg-")
        self.path = os.path.join(self.workdir, "pg_service.conf")
        self.entries = {MAIN: self.main, STANDBY: self.standby}
        self.databases = []
        os.environ[BASE_ENV] = base
        self.write_file()
        os.environ["PGSERVICEFILE"] = self.path
        atexit.register(self.cleanup)

    def write_file(self):
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(_format(self.entries))
        os.replace(tmp, self.path)

    def connect(self, on="main", dbname="postgres"):
        import psycopg  # pylint: disable=import-outside-toplevel

        params = dict(self.main if on == "main" else self.standby, dbname=dbname)
        # the servers commit asynchronously; the tests' own writes are sent at once, so
        # that waiting for the standby to replay them is short
        params["options"] = "-c synchronous_commit=on"
        return psycopg.connect(autocommit=True, **params)

    def new_database(self, init=True):
        name = f"tm_{uuid.uuid4().hex[:16]}"
        conn = self.connect("main")
        try:
            conn.execute(f'CREATE DATABASE "{name}"')
        finally:
            conn.close()
        database = TestDatabase(self, name)
        self.databases.append(database)
        self._wait_standby_has(name)
        database.publish(expect=False)
        if init:
            database.init()
        return database

    def _wait_standby_has(self, name, timeout=30):
        import psycopg  # pylint: disable=import-outside-toplevel

        deadline = time.time() + timeout
        while True:
            try:
                self.connect("standby", name).close()
                return
            except psycopg.OperationalError:
                if time.time() > deadline:
                    raise
                time.sleep(0.05)

    def wait_replayed(self, timeout=30):
        main = self.connect("main")
        standby = self.connect("standby")
        try:
            target = main.execute(
                "SELECT pg_current_wal_insert_lsn()::text"
            ).fetchone()[0]
            deadline = time.time() + timeout
            while not standby.execute(
                "SELECT pg_wal_lsn_diff(pg_last_wal_replay_lsn(), %s::pg_lsn) >= 0",
                (target,),
            ).fetchone()[0]:
                if time.time() > deadline:
                    raise AssertionError("the standby did not catch up")
                time.sleep(0.02)
        finally:
            main.close()
            standby.close()

    def pause_replay(self):
        conn = self.connect("standby")
        try:
            conn.execute("SELECT pg_wal_replay_pause()")
        finally:
            conn.close()

    def resume_replay(self):
        conn = self.connect("standby")
        try:
            conn.execute("SELECT pg_wal_replay_resume()")
        finally:
            conn.close()

    def cleanup(self):
        try:
            self.resume_replay()
        except Exception:  # pylint: disable=broad-except
            pass
        for database in self.databases:
            try:
                database.drop()
            except Exception:  # pylint: disable=broad-except
                pass
        self.databases = []
        shutil.rmtree(self.workdir, ignore_errors=True)


_CLUSTER = None


def cluster():
    global _CLUSTER  # pylint: disable=global-statement
    if _CLUSTER is None:
        _CLUSTER = Cluster()
    return _CLUSTER
