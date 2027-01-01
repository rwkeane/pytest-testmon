"""Storage for testmon: shared between checkouts and processes, multi-version.

One database can serve every checkout, branch and agent on a machine. Each test can have
many *observations* (the set of fingerprinted code blocks one execution covered, plus its
outcome); an observation is reused wherever its fingerprints still match the source,
regardless of the path, branch or commit that produced it. See docs/shared-db.md.

Callers get storage only from open_database(), and use only the methods of Storage (and,
for selection, of SelectionReads). Outside a backend's module nothing issues SQL, imports a
database driver or touches a connection, and errors leave a backend only as DbError. This
module also holds the SQLite backend, DB.

Concurrency rules followed throughout the SQLite backend:

* connections are never shared between processes; transactions are explicit
  (``isolation_level=None``), writes always start with ``BEGIN IMMEDIATE`` so a read lock is
  never upgraded (which would fail with SQLITE_BUSY without consulting the busy handler);
* a write transaction contains only database work; everything else is prepared before it;
* row ids are never cached across transactions (garbage collection may delete rows between).
"""

import abc
import hashlib
import json
import os
import random
import re
import sqlite3
import stat
import sys
import time
from collections import namedtuple
from contextlib import contextmanager

from testmon.process_code import checksums_to_blob

DATA_VERSION = 1001
SCHEMA_VERSION = (
    DATA_VERSION  # documentation alias; code reads DATA_VERSION (tests patch it)
)
# The oldest schema version a client may support and still use a database at DATA_VERSION.
COMPAT_VERSION = 1000
# "TMON"; distinguishes this fork's databases from upstream testmon's (application_id 0).
APPLICATION_ID = 0x544D4F4E
# Bump when the block/fingerprint algorithm changes: fp_match memo rows are keyed by it.
FINGERPRINT_ALGO_VERSION = 1

DEFAULT_TIMEOUT = 30.0

#: Observations whose dependency rows do not number their dep_count (at most 100).
MISSING_DEPENDENCIES = (
    "SELECT o.id FROM observation o LEFT JOIN observation_dep od "
    "ON od.observation_id = o.id GROUP BY o.id, o.dep_count "
    "HAVING count(od.fp_id) <> o.dep_count LIMIT 100"
)
WRITE_ATTEMPTS = 3

DAY = 24 * 3600.0
DEFAULT_RETENTION_DAYS = 14
# observations kept per test and environment; None: every one (retention bounds them)
DEFAULT_MAX_VERSIONS = None
DEFAULT_GC_INTERVAL_HOURS = 6
SUPERSEDED_RETENTION_DAYS = 7
DEFAULT_MEMO_RETENTION_DAYS = 7
SESSION_RETENTION_DAYS = 30
SNAPSHOTS_PER_FILE = 8
GC_CHUNK = 5000
LAST_USED_GRANULARITY = DAY
# An older client's patch-release environment is folded into an existing one only once
# unused this long (its last use is recorded at most daily), so that the older client
# keeps its records while it runs.
FOLD_IDLE = 2 * LAST_USED_GRANULARITY

# version -> (migrate(connection), compat_version). Applied in order, each in an EXCLUSIVE
# transaction. compat_version is the oldest client schema that can still use the result:
# an additive migration keeps the previous value, a breaking one raises it to its version.
MIGRATIONS = {
    # 1001 adds an index to PostgreSQL's fp_match (testmon.pg.MIGRATIONS); SQLite reads
    # its memo by fp_match's primary key and needs none
    1001: (lambda con: None, 1000),
}

_clock = time.time


def now():
    """Wall-clock time; tests replace ``testmon.db._clock`` to drive retention."""
    return _clock()


def parser_key():
    """Identifies how block checksums were computed (they depend on the ast of the Python)."""
    return (
        f"{FINGERPRINT_ALGO_VERSION}:{sys.version_info.major}.{sys.version_info.minor}"
    )


_PATCH_RELEASE = re.compile(r"(\d+)\.(\d+)\..*", re.DOTALL)
_MINOR_RELEASE = re.compile(r"\d+\.\d+")


def python_key(python_version):
    """The Python version of an environment's key: a patch release's major.minor ("3.12"
    for "3.12.12"), so that patch releases share their records; any other value as given."""
    match = _PATCH_RELEASE.fullmatch(python_version or "")
    return f"{match[1]}.{match[2]}" if match else python_version or ""


def patch_release_prefix(key):
    """The prefix ("3.12.") of the patch releases a major.minor key holds, which older clients
    kept apart; None for any other key."""
    return key + "." if _MINOR_RELEASE.fullmatch(key) else None


class TestmonDbException(Exception):
    __test__ = False


# DbError.kind: how the caller must treat the failure (None: as the reason_code says, the
# SQLite backend's behaviour).
CONFIGURATION = (
    "configuration"  # stop before any test (exit 4), whatever the fallback policy
)
TRANSIENT = "transient"  # passes with time: the fallback policy decides

# Stable reason codes. SQLite: missing, open_failed, permission, corrupt,
# incompatible_schema, foreign_db, lock_timeout, io, db_error. PostgreSQL adds:
REASON_CODES = (
    "missing",
    "open_failed",
    "permission",
    "corrupt",
    "incompatible_schema",
    "foreign_db",
    "lock_timeout",
    "io",
    "db_error",
    "driver_missing",  # the PostgreSQL driver (psycopg) is not installed
    "config",  # no or malformed libpq service entry
    "auth",  # credentials refused
    "read_only",  # the write service does not accept writes
    "identity",  # reader and writer, or server and client files, disagree on the database
    "unreachable",  # no answer within the bound, or an error that passes with time
    "replay_conflict",  # a standby cancelled a read that conflicted with replay
    "no_reader",  # the main is unreachable and no copy may select alone
    "writes_off",  # the run's writes are off (the reason is in the detail)
    "unsupported",  # an operation the backend does not offer
    "not_empty",  # an import's target holds records (import-sqlite without --replace)
)


class DbError(TestmonDbException):
    """A database problem, classified so callers can apply the fallback policy and report it.

    reason_code is one of REASON_CODES; kind is CONFIGURATION, TRANSIENT or None (see above).
    """

    def __init__(self, reason_code, detail, kind=None):
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail
        self.kind = kind

    @classmethod
    def from_sqlite(cls, exc):
        return cls(classify_sqlite_error(exc), str(exc))


def classify_sqlite_error(exc):
    message = str(exc).lower()
    if "locked" in message or "busy" in message:
        return "lock_timeout"
    if (
        "malformed" in message
        or "not a database" in message
        or "disk image" in message
        or "file is encrypted" in message
    ):
        return "corrupt"
    if "readonly" in message or "read-only" in message or "permission" in message:
        return "permission"
    if "unable to open" in message:
        return "open_failed"
    if (
        "disk i/o" in message
        or "disk is full" in message
        or "database or disk is full" in message
    ):
        return "io"
    return "db_error"


def _is_busy(exc):
    return classify_sqlite_error(exc) == "lock_timeout"


_commits = {"observations": 0}


def _fault(point, error_type=sqlite3.OperationalError):
    """Fault injection for tests: TESTMON_FAULT_INJECT=point[:raise|:exit][,point...].

    raise raises error_type, the driver's error of the calling backend.
    """
    spec = os.environ.get("TESTMON_FAULT_INJECT")
    if not spec:
        return
    for item in spec.split(","):
        name, _, action = item.strip().partition(":")
        if name != point:
            continue
        if action == "raise":
            raise error_type(f"injected fault at {point}")
        sys.stderr.flush()
        os._exit(17)  # pylint: disable=protected-access


# --------------------------------------------------------------------------------------
# Location security (shared databases only)
# --------------------------------------------------------------------------------------


def secure_location(path, create=False):
    """Verify (and with create=True, create) a private location for a shared database.

    Refuses (DbError "permission") a directory or file owned by another user, or one that is
    group/world-writable; tightens group/world-readable files that we own. A database that
    does not exist is DbError "missing" unless create=True: a shared database is created
    deliberately (testmon-admin init), never as a side effect of a test run.
    """
    if not create and not (os.path.exists(path) and os.path.getsize(path) > 0):
        raise DbError(
            "missing",
            f"{path} does not exist; create it once with `testmon-admin --db {path} init`, "
            "or run pytest without --testmon",
        )
    if os.name != "posix":
        return
    directory = os.path.dirname(path) or "."
    try:
        if create:
            os.makedirs(directory, mode=0o700, exist_ok=True)
    except OSError as exc:
        raise DbError("open_failed", f"cannot create {directory}: {exc}") from exc
    uid = os.getuid()
    st = os.stat(directory)
    if st.st_uid != uid:
        raise DbError(
            "permission",
            f"directory {directory} is owned by uid {st.st_uid}, not by this user ({uid})",
        )
    if st.st_mode & 0o022:
        raise DbError(
            "permission",
            f"directory {directory} is group- or world-writable "
            f"(mode {stat.S_IMODE(st.st_mode):o}); use a private directory (chmod 700)",
        )
    for candidate in (path, path + "-wal", path + "-shm"):
        try:
            st = os.stat(candidate)
        except FileNotFoundError:
            continue
        if st.st_uid != uid:
            raise DbError(
                "permission",
                f"{candidate} is owned by uid {st.st_uid}, not by this user ({uid})",
            )
        if st.st_mode & 0o022:
            raise DbError(
                "permission",
                f"{candidate} is group- or world-writable (mode {stat.S_IMODE(st.st_mode):o})",
            )
        if st.st_mode & 0o044:
            os.chmod(candidate, 0o600)
    if not os.path.exists(path):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
            os.close(fd)
        except FileExistsError:
            pass
        except OSError as exc:
            raise DbError("open_failed", f"cannot create {path}: {exc}") from exc


# --------------------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------------------

SCHEMA_STATEMENTS = (
    # value is untyped on purpose: counters are stored as numbers, other data as JSON text
    "CREATE TABLE metadata (key TEXT PRIMARY KEY, value)",
    """CREATE TABLE environment (
        id INTEGER PRIMARY KEY,
        project TEXT NOT NULL,
        name TEXT NOT NULL,
        system_packages TEXT NOT NULL,
        python_version TEXT NOT NULL,
        created_at REAL NOT NULL,
        last_used_at REAL NOT NULL,
        UNIQUE (project, name, system_packages, python_version))""",
    """CREATE TABLE dep_fp (
        id INTEGER PRIMARY KEY,
        filename TEXT NOT NULL,
        checksums BLOB NOT NULL,
        UNIQUE (filename, checksums))""",
    """CREATE TABLE observation (
        id INTEGER PRIMARY KEY,
        env_id INTEGER NOT NULL REFERENCES environment(id) ON DELETE CASCADE,
        test_name TEXT NOT NULL,
        deps_hash BLOB NOT NULL,
        dep_count INTEGER NOT NULL CHECK (dep_count > 0),
        failed INTEGER NOT NULL,
        duration REAL,
        superseded INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        last_seen_at REAL NOT NULL,
        last_used_at REAL NOT NULL,
        UNIQUE (env_id, test_name, deps_hash))""",
    """CREATE TABLE observation_dep (
        observation_id INTEGER NOT NULL REFERENCES observation(id) ON DELETE CASCADE,
        fp_id INTEGER NOT NULL REFERENCES dep_fp(id),
        PRIMARY KEY (observation_id, fp_id)) WITHOUT ROWID""",
    "CREATE INDEX observation_dep_fp ON observation_dep (fp_id)",
    # memo of the pure function "fingerprint fp_id is contained in the blocks of content fsha"
    """CREATE TABLE fp_match (
        fp_id INTEGER NOT NULL REFERENCES dep_fp(id) ON DELETE CASCADE,
        fsha TEXT NOT NULL,
        parser_key TEXT NOT NULL,
        valid INTEGER NOT NULL,
        checked_at REAL NOT NULL,
        PRIMARY KEY (fp_id, fsha, parser_key)) WITHOUT ROWID""",
    """CREATE TABLE collection_snapshot (
        env_id INTEGER NOT NULL REFERENCES environment(id) ON DELETE CASCADE,
        filename TEXT NOT NULL,
        context_hash TEXT NOT NULL,
        test_names TEXT NOT NULL,
        recorded_at REAL NOT NULL,
        PRIMARY KEY (env_id, filename, context_hash)) WITHOUT ROWID""",
    """CREATE TABLE session (
        id INTEGER PRIMARY KEY,
        env_id INTEGER REFERENCES environment(id) ON DELETE SET NULL,
        started_at REAL NOT NULL,
        finished_at REAL,
        pid INTEGER,
        rootdir_hash TEXT,
        git_head TEXT,
        select_mode INTEGER,
        collect_mode INTEGER,
        n_collected INTEGER,
        n_selected INTEGER,
        n_deselected INTEGER,
        saved_time REAL,
        all_time REAL,
        dropped_batches INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL,
        report TEXT)""",
)

TEMP_STATEMENTS = (
    "CREATE TEMP TABLE IF NOT EXISTS tmp_fp "
    "(filename TEXT, checksums BLOB, PRIMARY KEY (filename, checksums))",
    "CREATE TEMP TABLE IF NOT EXISTS cur_fp (fp_id INTEGER PRIMARY KEY, fsha TEXT)",
    "CREATE TEMP TABLE IF NOT EXISTS valid_fp (id INTEGER PRIMARY KEY)",
    "CREATE TEMP TABLE IF NOT EXISTS obs_ids (id INTEGER PRIMARY KEY)",
    "CREATE TEMP TABLE IF NOT EXISTS snap_keys "
    "(filename TEXT, context_hash TEXT, PRIMARY KEY (filename, context_hash))",
)

# The records `testmon-admin import-sqlite` copies, in load order (referenced tables first),
# with the columns of each; sessions and counters are not copied.
EXPORT_TABLES = (
    (
        "environment",
        (
            "id",
            "project",
            "name",
            "system_packages",
            "python_version",
            "created_at",
            "last_used_at",
        ),
    ),
    ("dep_fp", ("id", "filename", "checksums")),
    (
        "observation",
        (
            "id",
            "env_id",
            "test_name",
            "deps_hash",
            "dep_count",
            "failed",
            "duration",
            "superseded",
            "created_at",
            "last_seen_at",
            "last_used_at",
        ),
    ),
    ("observation_dep", ("observation_id", "fp_id")),
    ("fp_match", ("fp_id", "fsha", "parser_key", "valid", "checked_at")),
    (
        "collection_snapshot",
        ("env_id", "filename", "context_hash", "test_names", "recorded_at"),
    ),
)
EXPORT_CHUNK = 20000

DepInput = namedtuple("DepInput", "filename checksums fsha")
"""One dependency of an observation: filename, checksums blob (bytes), content fsha or None."""

ObservationInput = namedtuple("ObservationInput", "test_name deps failed duration")


def deps_hash(deps):
    """Order-independent identity of a dependency set: [(filename, checksums_blob), ...]."""
    hsh = hashlib.sha256()
    for filename, blob in sorted(deps):
        encoded = filename.encode("utf-8", "surrogateescape")
        hsh.update(len(encoded).to_bytes(4, "little"))
        hsh.update(encoded)
        hsh.update(len(blob).to_bytes(4, "little"))
        hsh.update(blob)
    return hsh.digest()


def observations_from_upstream(tests_deps_n_outcomes):
    """[ObservationInput] of {test: {"deps": [{filename, method_checksums, fsha}], ...}}."""
    observations = []
    for test_name, deps_n_outcomes in tests_deps_n_outcomes.items():
        deps = tuple(
            DepInput(
                record["filename"],
                checksums_to_blob(record["method_checksums"]),
                record.get("fsha"),
            )
            for record in deps_n_outcomes["deps"]
        )
        observations.append(
            ObservationInput(
                test_name,
                deps,
                bool(deps_n_outcomes.get("failed")),
                deps_n_outcomes.get("duration"),
            )
        )
    return observations


def _remove_database_files(path):
    for candidate in (path, path + "-wal", path + "-shm"):
        try:
            os.remove(candidate)
        except FileNotFoundError:
            pass


# --------------------------------------------------------------------------------------
# The storage interface
# --------------------------------------------------------------------------------------


def open_database(
    location,
    *,
    readonly=False,
    timeout=DEFAULT_TIMEOUT,
    create=False,
    standby_max_age=None,
):
    """The one way a caller gets storage: a Storage for the resolved DbLocation.

    A path is the SQLite backend. location.shared decides how it is treated: a shared one
    must exist (unless create) in a private location and is never modified when it is
    foreign or cannot be migrated; a private one is recreated instead.

    A service locator (location.service) is the PostgreSQL backend (testmon.pg): reads from
    the local copy when it may select, writes to the main. standby_max_age (hours, default
    testmon.config.DEFAULT_STANDBY_MAX_AGE_HOURS) bounds how old a copy may be to select
    while the main is unreachable. readonly opens only the read service, and timeout is then
    one deadline for the whole open and every later read (C7); otherwise it bounds a write.

    Raises DbError.
    """
    if getattr(location, "service", None):
        from testmon import pg  # pylint: disable=import-outside-toplevel

        return pg.open_postgres(
            location,
            readonly=readonly,
            timeout=timeout,
            create=create,
            standby_max_age=standby_max_age,
        )
    return DB(
        location.path,
        readonly=readonly,
        shared=location.shared,
        timeout=timeout,
        create=create,
    )


class SelectionReads(abc.ABC):
    """Selection's reads (testmon.selection.compute_selection), from one consistent snapshot.

    Every input is a parameter: none of them writes anything, so a server that takes no
    writes can answer them. A method returning rows may return an iterator; the caller
    consumes it inside the snapshot, before the next read. Raises DbError.
    """

    @abc.abstractmethod
    def fingerprints(self, env_id):
        """[(fp_id, filename, checksums)] of every dependency of env_id's observations."""

    @abc.abstractmethod
    def fingerprint_memo(self, fshas, pkey):
        """{fp_id: valid} recorded for each fingerprint at its file's content fshas[fp_id]."""

    @abc.abstractmethod
    def observations(self, env_id):
        """[(id, test_name, failed, duration, superseded, last_seen_at)] of env_id."""

    @abc.abstractmethod
    def valid_observation_ids(self, env_id, valid_fp_ids):
        """Ids of env_id's observations with all dep_count dependencies in valid_fp_ids."""

    @abc.abstractmethod
    def observation_dep_files(self, observation_ids):
        """[(observation_id, fp_id, filename)], ordered by observation_id, then filename."""

    @abc.abstractmethod
    def collection_snapshots(self, env_id, context_hashes):
        """[(filename, [test names])] of env_id's snapshots of each filename taken in
        the context context_hashes[filename]."""


class Storage(abc.ABC):  # pylint: disable=too-many-public-methods
    """A testmon database, as open_database() returns it (one per process, never shared).

    Every method raises DbError on a database problem. file_created is True when opening
    created the database. Rows returned by observations_of() and observation_deps() are
    indexed by column name and by position.
    """

    file_created = False

    def routing_info(self):
        """Where reads and writes go, for the header and the report; None for one file."""
        return None

    def run_selection(self, compute):
        """compute() (one complete selection over selection_reads()), retried as the
        backend's routing allows; only a completed result is returned."""
        return compute()

    @abc.abstractmethod
    def close(self):
        """Release the connection(s); idempotent."""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    # ---------------------------------------------------------------- metadata

    @abc.abstractmethod
    def schema_version(self):
        """The schema version of the database."""

    @abc.abstractmethod
    def write_attribute(self, attribute, data, exec_id=None):
        """Store data (JSON) under attribute."""

    @abc.abstractmethod
    def fetch_attribute(self, attribute, default=None, exec_id=None):
        """The data stored under attribute, or default."""

    @abc.abstractmethod
    def increment_attributes(self, attributes_to_increment, exec_id=None):
        """Add each value to its numeric attribute, atomically."""

    @abc.abstractmethod
    def fetch_saving_totals(self, select):
        """(time_saved, time_all, tests_saved, tests_all), potential ones unless select."""

    # ---------------------------------------------------------------- environments, sessions

    @abc.abstractmethod
    def initiate_execution(
        self,
        environment_name,
        python_version,
        execution_metadata=None,
        project="",
    ):
        """{"exec_id", "filenames", "packages_changed"} of the environment (created if new).

        An environment is (project, name, python_key(python_version)): patch releases of
        Python share one, and installed packages are not part of it. packages_changed means
        only that the Python version changed."""

    @abc.abstractmethod
    def environment_ids(self, name):
        """Ids of the environments called name."""

    @abc.abstractmethod
    def start_session(self, env_id, select, collect, rootdir_hash=None, git_head=None):
        """Record a running session; returns its id."""

    @abc.abstractmethod
    def finish_session(self, session_id, status="finished", **counters):
        """Record the end of a session, with its counters."""

    @abc.abstractmethod
    def session_counts(self):
        """[{"status": status, "n": number of sessions}]."""

    # ---------------------------------------------------------------- observations

    @abc.abstractmethod
    def insert_test_file_fps(self, tests_deps_n_outcomes, exec_id=None, supersede=None):
        """Store a batch of observations atomically; returns the number stored."""

    @abc.abstractmethod
    def record_selection_side_effects(self, new_memo, used_observation_ids):
        """Store fingerprint matches computed during selection; mark observations used."""

    @abc.abstractmethod
    def record_collection_snapshots(self, env_id, snapshots):
        """snapshots: [(filename, context_hash, [test names])]."""

    @abc.abstractmethod
    def selection_reads(self):
        """Context manager: a SelectionReads over one consistent snapshot."""

    @abc.abstractmethod
    def all_test_executions(self, exec_id):
        """Newest observation per test: {test_name: {duration, failed, forced}}."""

    @abc.abstractmethod
    def newest_durations(self, names):
        """{test name: duration of its newest observation that has one, any environment}."""

    @abc.abstractmethod
    def observations_of(self, test_name, exec_id=None):
        """Observations of one test (all environments unless exec_id), newest first."""

    @abc.abstractmethod
    def observation_deps(self, observation_id):
        """(id, filename, checksums) of each dependency of an observation, by filename."""

    # ---------------------------------------------------------------- maintenance

    @abc.abstractmethod
    def migrate(self):
        """Apply pending schema migrations; returns the versions applied."""

    @abc.abstractmethod
    def maybe_gc(self, interval_hours=DEFAULT_GC_INTERVAL_HOURS, **policy):
        """gc() unless one ran within interval_hours; returns its stats or None."""

    @abc.abstractmethod
    def gc(
        self,
        retention_days=DEFAULT_RETENTION_DAYS,
        max_versions=DEFAULT_MAX_VERSIONS,
        aggressive=False,
        memo_retention_days=DEFAULT_MEMO_RETENTION_DAYS,
    ):
        """Bounded-growth cleanup; returns {what: number removed}. max_versions None keeps
        every version of a test (excess_versions 0)."""

    @abc.abstractmethod
    def checkpoint(self, mode="TRUNCATE"):
        """(busy, log frames, checkpointed frames)."""

    @abc.abstractmethod
    def integrity_check(self, dependencies=False):
        """["ok"], or the problems found. dependencies: also find observations without
        all their dependencies, a scan of every dependency row (slow on a large database,
        so only on request)."""

    @abc.abstractmethod
    def backup(self, dest_path):
        """Consistent online copy to dest_path."""

    @abc.abstractmethod
    def table_counts(self):
        """{table: row count}."""


def restore_file(path, src_path, timeout=60):
    """Replace the content of the SQLite database at path with src_path's (backup API).

    The target is not opened as a testmon database: it may be damaged. Raises DbError.
    """
    try:
        target = sqlite3.connect(path, timeout=timeout)
        try:
            source = sqlite3.connect(
                f"file:{os.path.abspath(src_path)}?mode=ro", uri=True
            )
            try:
                source.backup(target)
            finally:
                source.close()
        finally:
            target.close()
    except sqlite3.DatabaseError as exc:
        raise DbError.from_sqlite(exc) from exc


# --------------------------------------------------------------------------------------
# The SQLite backend
# --------------------------------------------------------------------------------------


class _SqliteSelectionReads(SelectionReads):
    """SelectionReads inside DB.read_snapshot(); passes sets through temp tables."""

    def __init__(self, con):
        self.con = con

    def fingerprints(self, env_id):
        return self.con.execute(
            "SELECT id, filename, checksums FROM dep_fp WHERE id IN ("
            " SELECT od.fp_id FROM observation_dep od JOIN observation o "
            " ON o.id = od.observation_id WHERE o.env_id = ?)",
            (env_id,),
        ).fetchall()

    def fingerprint_memo(self, fshas, pkey):
        self.con.execute("DELETE FROM temp.cur_fp")
        self.con.executemany(
            "INSERT INTO temp.cur_fp (fp_id, fsha) VALUES (?, ?)", fshas.items()
        )
        return {
            row[0]: row[1]
            for row in self.con.execute(
                # CROSS JOIN keeps this order in SQLite: one probe of fp_match's
                # primary key per fingerprint, never a scan of fp_match
                "SELECT m.fp_id, m.valid FROM temp.cur_fp c CROSS JOIN fp_match m "
                "ON m.fp_id = c.fp_id AND m.fsha = c.fsha "
                "WHERE m.parser_key = ?",
                (pkey,),
            )
        }

    def observations(self, env_id):
        return self.con.execute(
            "SELECT id, test_name, failed, duration, superseded, last_seen_at "
            "FROM observation WHERE env_id = ?",
            (env_id,),
        )

    def valid_observation_ids(self, env_id, valid_fp_ids):
        self.con.execute("DELETE FROM temp.valid_fp")
        self.con.executemany(
            "INSERT INTO temp.valid_fp (id) VALUES (?)", [(i,) for i in valid_fp_ids]
        )
        # every dependency present and valid; dep_count guards against partial data
        return {
            row[0]
            for row in self.con.execute(
                "SELECT o.id FROM observation o "
                "JOIN observation_dep od ON od.observation_id = o.id "
                "LEFT JOIN temp.valid_fp v ON v.id = od.fp_id "
                "WHERE o.env_id = ? GROUP BY o.id "
                "HAVING count(*) = o.dep_count AND count(v.id) = o.dep_count",
                (env_id,),
            )
        }

    def observation_dep_files(self, observation_ids):
        self.con.execute("DELETE FROM temp.obs_ids")
        self.con.executemany(
            "INSERT INTO temp.obs_ids (id) VALUES (?)", [(i,) for i in observation_ids]
        )
        return self.con.execute(
            "SELECT od.observation_id, f.id, f.filename FROM observation_dep od "
            "JOIN dep_fp f ON f.id = od.fp_id "
            "WHERE od.observation_id IN (SELECT id FROM temp.obs_ids) "
            "ORDER BY od.observation_id, f.filename"
        )

    def collection_snapshots(self, env_id, context_hashes):
        self.con.execute("DELETE FROM temp.snap_keys")
        self.con.executemany(
            "INSERT INTO temp.snap_keys (filename, context_hash) VALUES (?, ?)",
            context_hashes.items(),
        )
        return (
            (filename, json.loads(names_json))
            for filename, names_json in self.con.execute(
                "SELECT s.filename, s.test_names FROM collection_snapshot s "
                "JOIN temp.snap_keys k ON k.filename = s.filename "
                "AND k.context_hash = s.context_hash WHERE s.env_id = ?",
                (env_id,),
            )
        )


class DB(Storage):  # pylint: disable=too-many-public-methods
    """The SQLite backend: a connection to a testmon database (one per process)."""

    def __init__(
        self,
        datafile,
        readonly=False,
        shared=False,
        timeout=DEFAULT_TIMEOUT,
        create=False,
    ):
        self.datafile = os.fspath(datafile)
        self._create = create
        self._readonly = readonly
        # read-only: timeout is one deadline from the open through newest_durations (C7)
        self._deadline = time.monotonic() + timeout if readonly else None
        self.shared = shared
        self.timeout = timeout
        self.con = None
        self.file_created = False
        try:
            self._open()
        except sqlite3.Error as exc:
            self._close_quietly()
            raise DbError.from_sqlite(exc) from exc
        except BaseException:
            self._close_quietly()
            raise

    # ---------------------------------------------------------------- connection lifecycle

    def _connect(self):
        if self._readonly:
            from urllib.parse import quote  # pylint: disable=import-outside-toplevel

            return sqlite3.connect(
                f"file:{quote(os.path.abspath(self.datafile))}?mode=ro",
                uri=True,
                timeout=self.timeout,
                isolation_level=None,
            )
        return sqlite3.connect(
            self.datafile, timeout=self.timeout, isolation_level=None
        )

    def _configure(self, con):
        """Read-only settings; safe on a file we may still refuse to touch."""
        con.row_factory = sqlite3.Row
        con.execute(f"PRAGMA busy_timeout = {int(self.timeout * 1000)}")
        con.execute("PRAGMA foreign_keys = ON")
        for statement in TEMP_STATEMENTS:
            con.execute(statement)

    def _configure_for_writing(self, con):
        """Settings that modify the file (journal mode in the header): only on our files."""
        if self._readonly:
            return
        if not con.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
            # must precede the first table; ignored afterwards
            con.execute("PRAGMA auto_vacuum = INCREMENTAL")
        mode = con.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        if str(mode).lower() != "wal" and self.shared:
            raise DbError("db_error", f"could not enable WAL mode (got {mode})")
        con.execute("PRAGMA synchronous = NORMAL")
        con.execute("PRAGMA journal_size_limit = 67108864")

    def _open(self):
        if self.shared:
            if self._readonly:
                secure_location(self.datafile, create=False)  # existence only
            else:
                secure_location(self.datafile, create=self._create)
        self.con = self._connect()
        self._configure(self.con)
        # inspect before changing anything: a foreign file must be left exactly as it is
        app_id = self.con.execute("PRAGMA application_id").fetchone()[0]
        version = self.con.execute("PRAGMA user_version").fetchone()[0]
        has_tables = self.con.execute(
            "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
        ).fetchone()[0]
        if not has_tables and app_id == 0 and version == 0:
            if self._readonly:
                raise DbError("open_failed", f"{self.datafile} is empty")
            self._configure_for_writing(self.con)
            self.file_created = self._initialize()
        elif app_id != APPLICATION_ID:
            if self.shared or self._readonly:
                raise DbError(
                    "foreign_db",
                    f"{self.datafile} is not a database of this testmon fork "
                    f"(application_id={app_id}, user_version={version}); refusing to modify it",
                )
            # a private .testmondata in upstream's (or another) format: recreate, like upstream
            self._recreate()
        else:
            self._configure_for_writing(self.con)
        self._check_schema()

    def _recreate(self):
        self.con.close()
        _remove_database_files(self.datafile)
        self.con = self._connect()
        self._configure(self.con)
        self._configure_for_writing(self.con)
        self.file_created = self._initialize()

    def _initialize(self):
        def body(con):
            if con.execute(
                "SELECT count(*) FROM sqlite_master WHERE type = 'table'"
            ).fetchone()[0]:
                return (
                    False  # another process initialized it while we waited for the lock
                )
            for statement in SCHEMA_STATEMENTS:
                con.execute(statement)
            con.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            con.execute(f"PRAGMA user_version = {DATA_VERSION}")
            con.execute(
                "INSERT INTO metadata (key, value) VALUES ('compat_version', ?)",
                (COMPAT_VERSION,),
            )
            con.execute(
                "INSERT INTO metadata (key, value) VALUES ('created_at', ?)", (now(),)
            )
            return True

        return self._write(body, begin="EXCLUSIVE")

    def _check_schema(self):
        version = self.con.execute("PRAGMA user_version").fetchone()[0]
        if version == DATA_VERSION:
            return
        if version > DATA_VERSION:
            compat = self._compat_version(default=version)
            if compat > DATA_VERSION:
                raise DbError(
                    "incompatible_schema",
                    f"database schema {version} requires a testmon supporting schema "
                    f">= {compat}; this testmon supports {DATA_VERSION}",
                )
            return  # newer, but only additively: usable
        if self._readonly:
            raise DbError(
                "incompatible_schema",
                f"database schema {version} is older than {DATA_VERSION} (read-only)",
            )
        if not self._migration_path_exists(version):
            if self.shared:
                raise DbError(
                    "incompatible_schema",
                    f"database schema {version} cannot be migrated to {DATA_VERSION}; "
                    "refusing to modify the shared database",
                )
            # private database without a migration path: recreate it, like upstream
            self._recreate()
            return
        self.migrate()

    @staticmethod
    def _migration_path_exists(version):
        reachable = version
        for step in sorted(MIGRATIONS):
            if reachable < step <= DATA_VERSION:
                reachable = step
        return reachable == DATA_VERSION

    def _compat_version(self, default):
        row = self.con.execute(
            "SELECT value FROM metadata WHERE key = 'compat_version'"
        ).fetchone()
        try:
            return int(row[0]) if row else default
        except (TypeError, ValueError):
            return default

    def migrate(self):
        """Apply pending MIGRATIONS; safe to call concurrently from several processes."""

        def body(con):
            current = con.execute("PRAGMA user_version").fetchone()[0]
            applied = []
            for version in sorted(MIGRATIONS):
                if current < version <= DATA_VERSION:
                    migrate_fn, compat = MIGRATIONS[version]
                    migrate_fn(con)
                    con.execute(f"PRAGMA user_version = {int(version)}")
                    old_compat = self._compat_version(default=COMPAT_VERSION)
                    con.execute(
                        "INSERT INTO metadata (key, value) VALUES ('compat_version', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (max(old_compat, compat),),
                    )
                    con.execute(
                        "INSERT INTO metadata (key, value) VALUES ('migrations_applied', 1) "
                        "ON CONFLICT(key) DO UPDATE SET value = value + 1"
                    )
                    current = version
                    applied.append(version)
            return applied

        return self._write(body, begin="EXCLUSIVE")

    def version_compatibility(self):
        return DATA_VERSION

    def _close_quietly(self):
        if self.con is not None:
            try:
                self.con.close()
            except sqlite3.Error:
                pass
            self.con = None

    def close(self):
        self._close_quietly()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    # ---------------------------------------------------------------- transactions

    def _write(self, body, begin="IMMEDIATE"):
        """Run body(con) in a write transaction, retrying the whole body when busy."""
        if self._readonly:
            raise DbError("permission", "the connection is read-only")
        for attempt in range(1, WRITE_ATTEMPTS + 1):
            try:
                self.con.execute(f"BEGIN {begin}")
                try:
                    result = body(self.con)
                    self.con.execute("COMMIT")
                    return result
                except BaseException:
                    if self.con.in_transaction:
                        try:
                            self.con.execute("ROLLBACK")
                        except sqlite3.Error:
                            pass
                    raise
            except sqlite3.OperationalError as exc:
                if _is_busy(exc) and attempt < WRITE_ATTEMPTS:
                    time.sleep(random.uniform(0.05, 0.25) * attempt)
                    continue
                raise DbError.from_sqlite(exc) from exc
            except sqlite3.Error as exc:
                raise DbError.from_sqlite(exc) from exc
        raise AssertionError("unreachable")  # pragma: no cover

    def write(self, body):
        """Public form of _write for callers outside this module (admin, tests)."""
        return self._write(body)

    @contextmanager
    def read_snapshot(self):
        """A consistent read view (WAL snapshot); temp tables may be written inside it."""
        try:
            self.con.execute("BEGIN DEFERRED")
        except sqlite3.Error as exc:
            raise DbError.from_sqlite(exc) from exc
        try:
            yield self.con
        except sqlite3.Error as exc:
            raise DbError.from_sqlite(exc) from exc
        finally:
            # never let the cleanup replace the real error (sqlite may already have rolled
            # back, e.g. after detecting corruption)
            if self.con is not None and self.con.in_transaction:
                try:
                    self.con.execute("COMMIT")
                except sqlite3.Error:
                    try:
                        self.con.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass

    @contextmanager
    def selection_reads(self):
        with self.read_snapshot() as con:
            yield _SqliteSelectionReads(con)

    @contextmanager
    def export_records(self):
        """For an import into another backend: inside one read snapshot, yields
        rows(table), an iterator over the tuples of EXPORT_TABLES' columns of table, read
        in chunks (never a whole table in memory). Changes nothing."""
        columns = dict(EXPORT_TABLES)

        def rows(table):
            cursor = self.con.cursor()
            cursor.row_factory = None  # plain tuples
            try:
                cursor.execute(f"SELECT {', '.join(columns[table])} FROM {table}")
                while True:
                    chunk = cursor.fetchmany(EXPORT_CHUNK)
                    if not chunk:
                        return
                    yield from chunk
            finally:
                cursor.close()

        with self.read_snapshot():
            yield rows

    def _read(self, sql, params=()):
        try:
            return self.con.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            raise DbError.from_sqlite(exc) from exc

    # ---------------------------------------------------------------- metadata

    def schema_version(self):
        return self._read("PRAGMA user_version")[0][0]

    def write_attribute(self, attribute, data, exec_id=None):
        key = f"{exec_id}:{attribute}"
        self._write(
            lambda con: con.execute(
                "INSERT INTO metadata (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(data)),
            )
        )

    def fetch_attribute(self, attribute, default=None, exec_id=None):
        rows = self._read(
            "SELECT value FROM metadata WHERE key = ?", (f"{exec_id}:{attribute}",)
        )
        if not rows:
            return default
        value = rows[0][0]
        if isinstance(value, (int, float)) or value is None:
            return value
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value

    def increment_attributes(self, attributes_to_increment, exec_id=None):
        """Atomic counter increments (one statement each, one transaction)."""
        rows = [
            (f"{exec_id}:{name}", value or 0)
            for name, value in attributes_to_increment.items()
        ]

        def body(con):
            con.executemany(
                "INSERT INTO metadata (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = coalesce(value, 0) + excluded.value",
                rows,
            )

        self._write(body)

    # ---------------------------------------------------------------- environments

    def fetch_or_create_environment(self, environment_name, python_version, project=""):
        """Return (env_id, packages_changed). Environments are never deleted here.

        An environment is (project, name, python_key(python_version)): patch releases of
        Python share one. Installed packages are not part of it: its system_packages column
        is always "". packages_changed is True when this environment is new but the same
        (project, name) was seen with another Python version (upstream's "packages
        changed").

        Older clients kept each patch release apart ("3.12.0", "3.12.12"). The first run
        of an environment, and its first run each day after, folds them into it
        (_fold_environments): with no environment of its own yet, the one of them holding
        the most observations becomes it; once it has one, those an older client has left
        unused for FOLD_IDLE (two days) join it, so that the older client keeps its records
        while it runs.

        A database written while packages were part of the identity holds environments
        keyed by their packages. The first run of an environment that has neither its own
        nor a patch release's adopts the newest (highest id) of them, of its Python minor
        version, records included; the older ones age out through gc.
        """
        key = (project or "", environment_name, "", python_key(python_version))
        prefix = patch_release_prefix(key[3])
        rows = self._read(
            "SELECT id, last_used_at FROM environment WHERE project = ? AND name = ? "
            "AND system_packages = ? AND python_version = ?",
            key,
        )
        if rows and rows[0]["last_used_at"] > now() - LAST_USED_GRANULARITY:
            return rows[0]["id"], False

        def body(con):
            timestamp = now()
            found = []
            if prefix:
                found = con.execute(
                    "SELECT id, last_used_at FROM environment WHERE project = ? "
                    "AND name = ? AND system_packages = '' "
                    "AND substr(python_version, 1, ?) = ? ORDER BY id",
                    (key[0], key[1], len(prefix), prefix),
                ).fetchall()
            sources = [env for env, _ in found]
            row = con.execute(
                "SELECT id FROM environment WHERE project = ? AND name = ? "
                "AND system_packages = ? AND python_version = ?",
                key,
            ).fetchone()
            if row is not None:  # one an older client still uses is left to it
                sources = [env for env, used in found if used < timestamp - FOLD_IDLE]
            if row is None and sources:  # the patch release holding the most becomes it
                counts = dict(
                    con.execute(
                        "SELECT env_id, count(*) FROM observation WHERE env_id IN "
                        f"({', '.join('?' * len(sources))}) GROUP BY env_id",
                        sources,
                    ).fetchall()
                )
                row = (max(sources, key=lambda env: (counts.get(env, 0), env)),)
                sources.remove(row[0])
            if row is None:  # adopt the newest environment keyed by its packages
                row = con.execute(
                    "SELECT id FROM environment WHERE project = ? AND name = ? "
                    "AND (python_version = ? OR substr(python_version, 1, ?) = ?) "
                    "ORDER BY id DESC LIMIT 1",
                    (key[0], key[1], key[3], len(prefix or ""), prefix),
                ).fetchone()
            if row:
                con.execute(
                    "UPDATE environment SET system_packages = '', python_version = ?, "
                    "last_used_at = ? WHERE id = ?",
                    (key[3], timestamp, row[0]),
                )
                self._fold_environments(con, row[0], sources)
                return row[0], False
            other = con.execute(
                "SELECT 1 FROM environment WHERE project = ? AND name = ? LIMIT 1",
                key[:2],
            ).fetchone()
            cursor = con.execute(
                "INSERT INTO environment (project, name, system_packages, python_version, "
                "created_at, last_used_at) VALUES (?, ?, ?, ?, ?, ?)",
                key + (timestamp, timestamp),
            )
            return cursor.lastrowid, bool(other)

        return self._write(body)

    @staticmethod
    def _fold_environments(con, target, sources):
        """Fold the environments sources (patch releases older clients kept apart) into
        target, in con's transaction. An observation of theirs that target lacks joins it;
        where both hold one (a test with the same dependencies), target's takes the newer
        outcome (by last_seen_at), as recording it again would. Their collection snapshots
        join target's, the newer winning. Each source is then renamed out of every key,
        "(folded <id> into <target>)" in its system_packages, and left to gc with what
        stayed in it (the observations target held already)."""
        for source in sources:
            con.execute(
                "UPDATE observation SET failed = s.failed, duration = s.duration, "
                "superseded = s.superseded, last_seen_at = s.last_seen_at, "
                "last_used_at = max(observation.last_used_at, s.last_used_at) "
                "FROM observation s WHERE observation.env_id = ? AND s.env_id = ? "
                "AND s.test_name = observation.test_name "
                "AND s.deps_hash = observation.deps_hash "
                "AND s.last_seen_at > observation.last_seen_at",
                (target, source),
            )
            con.execute(
                "UPDATE observation SET env_id = ? WHERE env_id = ? AND NOT EXISTS ("
                "SELECT 1 FROM observation t WHERE t.env_id = ? "
                "AND t.test_name = observation.test_name "
                "AND t.deps_hash = observation.deps_hash)",
                (target, source, target),
            )
            con.execute(
                "INSERT INTO collection_snapshot (env_id, filename, context_hash, "
                "test_names, recorded_at) SELECT ?, filename, context_hash, test_names, "
                "recorded_at FROM collection_snapshot WHERE env_id = ? "
                "ON CONFLICT (env_id, filename, context_hash) DO UPDATE SET "
                "test_names = excluded.test_names, recorded_at = excluded.recorded_at "
                "WHERE excluded.recorded_at > collection_snapshot.recorded_at",
                (target, source),
            )
            con.execute(
                "UPDATE environment SET system_packages = ? WHERE id = ?",
                (f"(folded {source} into {target})", source),
            )

    def initiate_execution(  # pylint: disable=unused-argument
        self,
        environment_name,
        python_version,
        execution_metadata=None,
        project="",
    ):
        exec_id, packages_changed = self.fetch_or_create_environment(
            environment_name, python_version, project=project
        )
        return {
            "exec_id": exec_id,
            "filenames": None,
            "packages_changed": packages_changed,
        }

    def environment_ids(self, name):
        return {
            row[0]
            for row in self._read("SELECT id FROM environment WHERE name = ?", (name,))
        }

    # ---------------------------------------------------------------- sessions

    def start_session(self, env_id, select, collect, rootdir_hash=None, git_head=None):
        def body(con):
            cursor = con.execute(
                "INSERT INTO session (env_id, started_at, pid, rootdir_hash, git_head, "
                "select_mode, collect_mode, status) VALUES (?, ?, ?, ?, ?, ?, ?, 'running')",
                (
                    env_id,
                    now(),
                    os.getpid(),
                    rootdir_hash,
                    git_head,
                    int(select),
                    int(collect),
                ),
            )
            return cursor.lastrowid

        return self._write(body)

    def finish_session(self, session_id, status="finished", **counters):
        columns = {
            key: counters[key]
            for key in (
                "n_collected",
                "n_selected",
                "n_deselected",
                "saved_time",
                "all_time",
                "dropped_batches",
                "report",
            )
            if key in counters
        }
        assignments = ", ".join(f"{column} = ?" for column in columns)

        def body(con):
            con.execute(
                f"UPDATE session SET finished_at = ?, status = ?"
                f"{', ' + assignments if assignments else ''} WHERE id = ?",
                (now(), status, *columns.values(), session_id),
            )

        self._write(body)

    def session_counts(self):
        return [
            dict(row)
            for row in self._read(
                "SELECT status, count(*) AS n FROM session GROUP BY status"
            )
        ]

    def mark_stale_sessions(self):
        """Mark sessions of processes that died without finishing (kill -9) as interrupted."""
        rows = self._read("SELECT id, pid FROM session WHERE status = 'running'")
        dead = []
        for row in rows:
            if row["pid"] == os.getpid():
                continue
            try:
                os.kill(row["pid"], 0)
            except ProcessLookupError:
                dead.append((row["id"],))
            except (PermissionError, OSError, TypeError):
                continue
        if dead:
            self._write(
                lambda con: con.executemany(
                    "UPDATE session SET status = 'interrupted' "
                    "WHERE id = ? AND status = 'running'",
                    dead,
                )
            )
        return len(dead)

    # ---------------------------------------------------------------- observations: write

    def record_observations(self, env_id, observations, supersede=None):
        """Store a batch of observations atomically; returns the number stored.

        supersede maps test_name -> ids of failing observations that were valid at the start
        of this session; when the test now passes they are marked superseded.
        """
        prepared = []
        for obs in observations:
            deps = {}
            for dep in obs.deps:
                deps[(dep.filename, bytes(dep.checksums))] = dep.fsha
            if not deps:
                continue
            prepared.append((obs, deps, deps_hash(deps.keys())))
        if not prepared:
            return 0
        pairs = sorted({key for _, deps, _ in prepared for key in deps})
        pkey = parser_key()

        def body(con):
            timestamp = now()
            con.execute("DELETE FROM temp.tmp_fp")
            con.executemany(
                "INSERT OR IGNORE INTO temp.tmp_fp (filename, checksums) VALUES (?, ?)",
                pairs,
            )
            con.execute(
                "INSERT OR IGNORE INTO dep_fp (filename, checksums) "
                "SELECT filename, checksums FROM temp.tmp_fp"
            )
            fp_ids = {
                (row[1], bytes(row[2])): row[0]
                for row in con.execute(
                    "SELECT f.id, f.filename, f.checksums FROM dep_fp f JOIN temp.tmp_fp t "
                    "ON t.filename = f.filename AND t.checksums = f.checksums"
                )
            }
            for obs, deps, digest in prepared:
                con.execute(
                    "INSERT INTO observation (env_id, test_name, deps_hash, dep_count, failed, "
                    "duration, superseded, created_at, last_seen_at, last_used_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?) "
                    "ON CONFLICT(env_id, test_name, deps_hash) DO UPDATE SET "
                    "failed = excluded.failed, duration = excluded.duration, superseded = 0, "
                    "last_seen_at = excluded.last_seen_at",
                    (
                        env_id,
                        obs.test_name,
                        digest,
                        len(deps),
                        1 if obs.failed else 0,
                        obs.duration,
                        timestamp,
                        timestamp,
                        timestamp,
                    ),
                )
                obs_id = con.execute(
                    "SELECT id FROM observation WHERE env_id = ? AND test_name = ? "
                    "AND deps_hash = ?",
                    (env_id, obs.test_name, digest),
                ).fetchone()[0]
                con.executemany(
                    "INSERT OR IGNORE INTO observation_dep (observation_id, fp_id) VALUES (?, ?)",
                    [(obs_id, fp_ids[key]) for key in deps],
                )
                con.executemany(
                    "INSERT OR IGNORE INTO fp_match (fp_id, fsha, parser_key, valid, checked_at) "
                    "VALUES (?, ?, ?, 1, ?)",
                    [
                        (fp_ids[key], fsha, pkey, timestamp)
                        for key, fsha in deps.items()
                        if fsha
                    ],
                )
                if not obs.failed and supersede:
                    candidates = [
                        (candidate,)
                        for candidate in supersede.get(obs.test_name, ())
                        if candidate != obs_id
                    ]
                    con.executemany(
                        "UPDATE observation SET superseded = 1 WHERE id = ? AND failed = 1",
                        candidates,
                    )
            _fault("mid_write")
            return len(prepared)

        stored = self._write(body)
        _commits["observations"] += 1
        _fault("after_commit")
        return stored

    def insert_test_file_fps(self, tests_deps_n_outcomes, exec_id=None, supersede=None):
        """Upstream-format adapter: {test: {"deps": [{filename, method_checksums, fsha}], ...}}."""
        assert exec_id
        return self.record_observations(
            exec_id,
            observations_from_upstream(tests_deps_n_outcomes),
            supersede=supersede,
        )

    def record_selection_side_effects(self, new_memo, used_observation_ids):
        """Persist fp_match results computed during selection and bump last_used_at."""
        if not new_memo and not used_observation_ids:
            return
        pkey = parser_key()

        def body(con):
            timestamp = now()
            con.executemany(
                "INSERT OR IGNORE INTO fp_match (fp_id, fsha, parser_key, valid, checked_at) "
                "SELECT ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM dep_fp WHERE id = ?)",
                [
                    (fp_id, fsha, pkey, valid, timestamp, fp_id)
                    for fp_id, fsha, valid in new_memo
                ],
            )
            con.executemany(
                "UPDATE observation SET last_used_at = ? WHERE id = ? AND last_used_at < ?",
                [
                    (timestamp, obs_id, timestamp - LAST_USED_GRANULARITY)
                    for obs_id in used_observation_ids
                ],
            )

        self._write(body)

    # ---------------------------------------------------------------- collection snapshots

    def record_collection_snapshots(self, env_id, snapshots):
        """snapshots: [(filename, context_hash, [test names])]"""
        if not snapshots:
            return

        def body(con):
            timestamp = now()
            con.executemany(
                "INSERT INTO collection_snapshot (env_id, filename, context_hash, test_names, "
                "recorded_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(env_id, filename, context_hash) DO UPDATE SET "
                "test_names = excluded.test_names, recorded_at = excluded.recorded_at",
                [
                    (
                        env_id,
                        filename,
                        context,
                        json.dumps(sorted(set(names))),
                        timestamp,
                    )
                    for filename, context, names in snapshots
                ],
            )

        self._write(body)

    # ---------------------------------------------------------------- reads (compat API)

    def all_test_executions(self, exec_id):
        """Newest observation per test: {test_name: {duration, failed, forced}}."""
        rows = self._read(
            """
            SELECT test_name, duration, failed FROM (
                SELECT test_name, duration, failed, ROW_NUMBER() OVER (
                    PARTITION BY test_name ORDER BY last_seen_at DESC, id DESC) AS rn
                FROM observation WHERE env_id = ?)
            WHERE rn = 1
            """,
            (exec_id,),
        )
        return {
            row["test_name"]: {
                "duration": row["duration"],
                "failed": row["failed"],
                "forced": None,
            }
            for row in rows
        }

    def newest_durations(self, names):
        """On a read-only database, within the deadline the open started (C7)."""
        deadline = self._deadline
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DbError("lock_timeout", "no time left before the deadline")
            self.con.execute(f"PRAGMA busy_timeout = {max(1, int(remaining * 1000))}")
            self.con.set_progress_handler(
                lambda: 1 if time.monotonic() > deadline else 0, 1000
            )
        try:
            rows = self._read(
                """
                SELECT test_name, duration FROM (
                    SELECT test_name, duration, ROW_NUMBER() OVER (
                        PARTITION BY test_name ORDER BY last_seen_at DESC, id DESC) AS rn
                    FROM observation WHERE duration IS NOT NULL
                    AND test_name IN (SELECT value FROM json_each(?)))
                WHERE rn = 1
                """,
                (json.dumps(sorted(set(names))),),
            )
        finally:
            if deadline is not None and self.con is not None:
                self.con.set_progress_handler(None, 0)
        return {row["test_name"]: row["duration"] for row in rows}

    def filenames(self, exec_id):
        rows = self._read(
            """
            SELECT DISTINCT f.filename FROM dep_fp f
            JOIN observation_dep od ON od.fp_id = f.id
            JOIN observation o ON o.id = od.observation_id
            WHERE o.env_id = ? ORDER BY f.filename
            """,
            (exec_id,),
        )
        return [row[0] for row in rows]

    def all_filenames(self):
        return [row[0] for row in self._read("SELECT DISTINCT filename FROM dep_fp")]

    def observations_of(self, test_name, exec_id=None):
        """Observations of one test (all environments unless exec_id), newest first."""
        sql = (
            "SELECT o.*, e.name AS env_name FROM observation o "
            "JOIN environment e ON e.id = o.env_id WHERE o.test_name = ?"
        )
        params = [test_name]
        if exec_id is not None:
            sql += " AND o.env_id = ?"
            params.append(exec_id)
        return self._read(sql + " ORDER BY o.last_seen_at DESC, o.id DESC", params)

    def observation_deps(self, observation_id):
        return self._read(
            "SELECT f.id, f.filename, f.checksums FROM observation_dep od "
            "JOIN dep_fp f ON f.id = od.fp_id WHERE od.observation_id = ? ORDER BY f.filename",
            (observation_id,),
        )

    # ---------------------------------------------------------------- session end / stats

    def finish_execution(self, exec_id=None, duration=None, select=True):  # pylint: disable=unused-argument
        """Upstream entry point: opportunistic maintenance at the end of a session."""
        self.maybe_gc()

    def fetch_saving_totals(self, select):
        prefix = "" if select else "potential_"
        return tuple(
            self.fetch_attribute(attribute=f"{prefix}{name}", default=0)
            for name in ("time_saved", "time_all", "tests_saved", "tests_all")
        )

    # ---------------------------------------------------------------- maintenance

    def maybe_gc(self, interval_hours=DEFAULT_GC_INTERVAL_HOURS, **policy):
        """Run gc() if nobody did in the last interval_hours; returns its stats or None."""
        key = "None:last_gc_at"

        def claim(con):
            row = con.execute(
                "SELECT value FROM metadata WHERE key = ?", (key,)
            ).fetchone()
            timestamp = now()
            if (
                row
                and row[0] is not None
                and float(row[0]) > timestamp - interval_hours * 3600
            ):
                return False
            con.execute(
                "INSERT INTO metadata (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, timestamp),
            )
            return True

        if not self._write(claim):
            return None
        return self.gc(**policy)

    def _delete_chunked(self, select_ids_sql, delete_table, params=()):
        deleted = 0
        while True:

            def body(con):
                ids = [
                    row[0]
                    for row in con.execute(f"{select_ids_sql} LIMIT {GC_CHUNK}", params)
                ]
                if ids:
                    con.executemany(
                        f"DELETE FROM {delete_table} WHERE id = ?", [(i,) for i in ids]
                    )
                return len(ids)

            count = self._write(body)
            deleted += count
            if count < GC_CHUNK:
                return deleted

    def gc(
        self,
        retention_days=DEFAULT_RETENTION_DAYS,
        max_versions=DEFAULT_MAX_VERSIONS,
        aggressive=False,
        memo_retention_days=DEFAULT_MEMO_RETENTION_DAYS,
    ):
        """Bounded-growth cleanup in short chunked transactions. Never touches recent data."""
        timestamp = now()
        cutoff = timestamp - retention_days * DAY
        stats = {}
        stats["expired_observations"] = self._delete_chunked(
            "SELECT id FROM observation WHERE max(last_seen_at, last_used_at) < ?",
            "observation",
            (cutoff,),
        )
        stats["superseded_observations"] = self._delete_chunked(
            "SELECT id FROM observation WHERE superseded = 1 AND last_seen_at < ?",
            "observation",
            (timestamp - (0 if aggressive else SUPERSEDED_RETENTION_DAYS) * DAY,),
        )
        stats["excess_versions"] = (
            0
            if max_versions is None
            else self._delete_chunked(
                "SELECT id FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY env_id, "
                "test_name ORDER BY max(last_seen_at, last_used_at) DESC, id DESC) AS rn "
                "FROM observation) WHERE rn > ?",
                "observation",
                (max_versions,),
            )
        )
        stats["orphan_fingerprints"] = self._delete_chunked(
            "SELECT id FROM dep_fp f WHERE NOT EXISTS "
            "(SELECT 1 FROM observation_dep od WHERE od.fp_id = f.id)",
            "dep_fp",
        )

        def small_tables(con):
            result = {}
            result["memo_rows"] = con.execute(
                "DELETE FROM fp_match WHERE checked_at < ?",
                (timestamp - (0 if aggressive else memo_retention_days) * DAY,),
            ).rowcount
            result["snapshots"] = con.execute(
                "DELETE FROM collection_snapshot WHERE recorded_at < ? OR "
                "(env_id, filename, context_hash) IN ("
                " SELECT env_id, filename, context_hash FROM (SELECT env_id, filename, "
                " context_hash, ROW_NUMBER() OVER (PARTITION BY env_id, filename "
                " ORDER BY recorded_at DESC) AS rn FROM collection_snapshot) WHERE rn > ?)",
                (cutoff, SNAPSHOTS_PER_FILE),
            ).rowcount
            result["environments"] = con.execute(
                "DELETE FROM environment WHERE last_used_at < ? AND NOT EXISTS "
                "(SELECT 1 FROM observation o WHERE o.env_id = environment.id)",
                (cutoff,),
            ).rowcount
            result["sessions"] = con.execute(
                "DELETE FROM session WHERE started_at < ?",
                (timestamp - SESSION_RETENTION_DAYS * DAY,),
            ).rowcount
            return result

        stats.update(self._write(small_tables))
        try:
            stats["interrupted_sessions"] = self.mark_stale_sessions()
        except DbError:
            pass
        try:
            self.con.execute("PRAGMA wal_checkpoint(PASSIVE)")
            self.con.execute("PRAGMA incremental_vacuum(2000)")
            self.con.execute("PRAGMA optimize")
        except sqlite3.Error:
            pass  # maintenance only
        return stats

    def checkpoint(self, mode="TRUNCATE"):
        return tuple(self._read(f"PRAGMA wal_checkpoint({mode})")[0])

    def integrity_check(self, dependencies=False):
        problems = [row[0] for row in self._read("PRAGMA integrity_check")]
        if dependencies:
            problems = [p for p in problems if p != "ok"] + [
                f"observation {row[0]} lacks dependencies"
                for row in self._read(MISSING_DEPENDENCIES)
            ]
        return problems or ["ok"]

    def backup(self, dest_path):
        """Consistent online copy (sqlite backup API) to dest_path (private permissions)."""
        try:
            dest = sqlite3.connect(dest_path)
            try:
                self.con.backup(dest)
            finally:
                dest.close()
        except sqlite3.Error as exc:
            raise DbError.from_sqlite(exc) from exc
        if os.name == "posix":
            os.chmod(dest_path, 0o600)

    def restore_from(self, src_path):
        """Replace this database's content with src_path's (writers wait on the lock)."""
        try:
            src = sqlite3.connect(f"file:{os.path.abspath(src_path)}?mode=ro", uri=True)
            try:
                src.backup(self.con)
            finally:
                src.close()
        except sqlite3.Error as exc:
            raise DbError.from_sqlite(exc) from exc

    def table_counts(self):
        return {
            table: self._read(f"SELECT count(*) FROM {table}")[0][0]
            for table in (
                "environment",
                "observation",
                "observation_dep",
                "dep_fp",
                "fp_match",
                "collection_snapshot",
                "session",
            )
        }
