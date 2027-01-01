"""The PostgreSQL backend: one database on a main server, read from a local hot standby.

A location ``pg-service:NAME`` names two libpq services in the service file (PGSERVICEFILE,
else ~/.pg_service.conf, then $PGSYSCONFDIR/pg_service.conf): ``NAME-write``, the main,
which must accept writes, and ``NAME-read``, the local copy first, then the main. An entry
names the identity it expects of its database as ``options=-c testmon.identity=<identity>``
(``testmon-admin init`` makes the identity; the entry may hold other options too).

Routing and failures (contract C3 of the shared-database plan):

* Every contact is bounded: connecting CONNECT_TIMEOUT a host, a probe PROBE_TIMEOUT, a
  write the db_timeout, a selection SELECTION_BUDGET. A server that does not answer within
  its bound, or answers with an error that passes with time, is unreachable.
* Before any test, faults of configuration (refused credentials, a role or server that
  cannot write, a missing or incompatible schema, a missing driver, a reader and writer of
  different identity, an identity other than the client files expect) raise DbError with
  kind CONFIGURATION; the plugin stops before any test.
* Who selects: with the main reachable, the copy once it has replayed the main's position
  (waiting at most CATCH_UP_WAIT), else the main. With the main unreachable, the copy alone
  if it reports the identity its entry expects, has replayed all it received, and its newest
  replayed commit is younger than standby_max_age; the run's writes are off. Otherwise
  DbError("no_reader") or ("unreachable"), kind TRANSIENT: the fallback policy decides.
* Selection is retried as a whole (run_selection): once more on the same server, then on
  the main if reachable. Only a completed selection is used.
* Once tests run, a write that fails is dropped by the caller; after the main was
  unreachable it is tried again at most every RECONNECT_COOLDOWN seconds; after any other
  failure the run's writes stay off.

Nothing outside this module imports the driver. Errors leave it only as DbError.
"""

import json
import os
import random
import re
import socket
import threading
import time
import uuid
import weakref
from contextlib import contextmanager
from decimal import Decimal

from testmon import db as dbmod
from testmon.config import DEFAULT_STANDBY_MAX_AGE_HOURS
from testmon.db import CONFIGURATION, TRANSIENT, DbError, SelectionReads, Storage

try:  # the driver is optional: only a PostgreSQL location needs it
    import psycopg
    from psycopg.types.json import Jsonb
except ImportError:  # pragma: no cover (exercised in a subprocess without the driver)
    psycopg = None

CONNECT_TIMEOUT = 3  # seconds a host (libpq connect_timeout; libpq's minimum is 2)
PROBE_TIMEOUT = 5.0
DEPENDENCY_SCAN_TIMEOUT = 3600.0  # seconds: check --dependencies reads every row
CATCH_UP_WAIT = 5.0
SELECTION_BUDGET = 300.0
RECONNECT_COOLDOWN = 60.0
WRITE_ATTEMPTS = 5
SCHEMA = "testmon"
APPLICATION = "testmon-fork"

# fp_match by content: selection reads the memo of the current contents of the files, one
# index range per file, answered from the index alone
FP_MATCH_CONTENT_INDEX = (
    f"CREATE INDEX IF NOT EXISTS fp_match_content ON {SCHEMA}.fp_match "
    "(parser_key, fsha) INCLUDE (fp_id, valid)"
)


def _add_fp_match_content_index(conn):
    """1001. It locks fp_match's writes while it builds; on a large database, build it
    first with CREATE INDEX CONCURRENTLY under the same name, then migrate."""
    conn.execute(FP_MATCH_CONTENT_INDEX)


# version -> (migrate(connection), compat_version), as testmon.db.MIGRATIONS for SQLite
MIGRATIONS = {1001: (_add_fp_match_content_index, 1000)}

_IDENTITY_OPTION = re.compile(r"(?:-c\s*|--)testmon\.identity=(\S+)")
_RETRYABLE = ("40P01", "40001", "23503", "23505")

SCHEMA_STATEMENTS = (
    f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}",
    # digests of long keys: a B-tree entry is limited to about a third of a page, so long
    # values are indexed by their digest and always matched on the full value as well
    f"""CREATE FUNCTION {SCHEMA}.text_digest(value text) RETURNS bytea
        LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
        AS $$ SELECT sha256(convert_to(value, 'UTF8')) $$""",
    f"""CREATE FUNCTION {SCHEMA}.fp_digest(filename text, checksums bytea) RETURNS bytea
        LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
        AS $$ SELECT sha256(convert_to(filename, 'UTF8') || '\\x00'::bytea || checksums) $$""",
    f"""CREATE FUNCTION {SCHEMA}.env_digest(project text, name text, packages text,
        python text) RETURNS bytea
        LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
        AS $$ SELECT sha256(convert_to(
            length(project)::text || ':' || project || length(name)::text || ':' || name
            || length(packages)::text || ':' || packages
            || length(python)::text || ':' || python, 'UTF8')) $$""",
    f"CREATE TABLE {SCHEMA}.metadata (key text PRIMARY KEY, value jsonb)",
    f"""CREATE TABLE {SCHEMA}.environment (
        id bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        project text NOT NULL,
        name text NOT NULL,
        system_packages text NOT NULL,
        python_version text NOT NULL,
        created_at double precision NOT NULL,
        last_used_at double precision NOT NULL,
        key_digest bytea GENERATED ALWAYS AS ({SCHEMA}.env_digest(
            project, name, system_packages, python_version)) STORED UNIQUE)""",
    f"""CREATE TABLE {SCHEMA}.dep_fp (
        id bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        filename text NOT NULL,
        checksums bytea NOT NULL,
        fp_digest bytea GENERATED ALWAYS AS ({SCHEMA}.fp_digest(filename, checksums))
            STORED UNIQUE)""",
    f"""CREATE TABLE {SCHEMA}.observation (
        id bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        env_id bigint NOT NULL REFERENCES {SCHEMA}.environment(id) ON DELETE CASCADE,
        test_name text NOT NULL,
        deps_hash bytea NOT NULL,
        dep_count integer NOT NULL CHECK (dep_count > 0),
        failed smallint NOT NULL,
        duration double precision,
        superseded smallint NOT NULL DEFAULT 0,
        created_at double precision NOT NULL,
        last_seen_at double precision NOT NULL,
        last_used_at double precision NOT NULL,
        name_digest bytea GENERATED ALWAYS AS ({SCHEMA}.text_digest(test_name)) STORED,
        UNIQUE (env_id, name_digest, deps_hash))""",
    f"CREATE INDEX observation_name ON {SCHEMA}.observation (name_digest)",
    f"""CREATE TABLE {SCHEMA}.observation_dep (
        observation_id bigint NOT NULL
            REFERENCES {SCHEMA}.observation(id) ON DELETE CASCADE,
        fp_id bigint NOT NULL REFERENCES {SCHEMA}.dep_fp(id),
        PRIMARY KEY (observation_id, fp_id))""",
    f"CREATE INDEX observation_dep_fp ON {SCHEMA}.observation_dep (fp_id)",
    f"""CREATE TABLE {SCHEMA}.fp_match (
        fp_id bigint NOT NULL REFERENCES {SCHEMA}.dep_fp(id) ON DELETE CASCADE,
        fsha text NOT NULL,
        parser_key text NOT NULL,
        valid smallint NOT NULL,
        checked_at double precision NOT NULL,
        PRIMARY KEY (fp_id, fsha, parser_key))""",
    FP_MATCH_CONTENT_INDEX,
    f"""CREATE TABLE {SCHEMA}.collection_snapshot (
        env_id bigint NOT NULL REFERENCES {SCHEMA}.environment(id) ON DELETE CASCADE,
        filename text NOT NULL,
        context_hash text NOT NULL,
        test_names text NOT NULL,
        recorded_at double precision NOT NULL,
        file_digest bytea GENERATED ALWAYS AS ({SCHEMA}.text_digest(filename)) STORED,
        PRIMARY KEY (env_id, file_digest, context_hash))""",
    f"""CREATE TABLE {SCHEMA}.session (
        id bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        env_id bigint REFERENCES {SCHEMA}.environment(id) ON DELETE SET NULL,
        started_at double precision NOT NULL,
        finished_at double precision,
        pid integer,
        host text,
        rootdir_hash text,
        git_head text,
        select_mode smallint,
        collect_mode smallint,
        n_collected integer,
        n_selected integer,
        n_deselected integer,
        saved_time double precision,
        all_time double precision,
        dropped_batches integer NOT NULL DEFAULT 0,
        status text NOT NULL,
        report text)""",
)

TABLES = (
    "environment",
    "observation",
    "observation_dep",
    "dep_fp",
    "fp_match",
    "collection_snapshot",
    "session",
)
# tables whose ids come from an identity column: an import moves it past the ids it loads
IDENTITY_TABLES = ("environment", "dep_fp", "observation", "session")
# metadata an import with --replace keeps: the database's own, not the records' counters
DATABASE_METADATA = (
    "application",
    "schema_version",
    "compat_version",
    "created_at",
    "identity",
)
IMPORT_MAINTENANCE_WORK_MEM = "1GB"


# ------------------------------------------------------------------------------------------
# The service file
# ------------------------------------------------------------------------------------------


def service_file_paths(environ=None):
    """The libpq service files, in libpq's order: the user's, then the system's."""
    environ = os.environ if environ is None else environ
    paths = [environ.get("PGSERVICEFILE") or os.path.expanduser("~/.pg_service.conf")]
    if environ.get("PGSYSCONFDIR"):
        paths.append(os.path.join(environ["PGSYSCONFDIR"], "pg_service.conf"))
    return paths


def parse_service_file(text):
    """{section: {keyword: value}} of a libpq service file. Raises ValueError."""
    sections = {}
    current = None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            if not line.endswith("]"):
                raise ValueError(f"line {number}: malformed section header")
            current = sections.setdefault(line[1:-1].strip(), {})
            continue
        key, sep, value = line.partition("=")
        if not sep or current is None:
            raise ValueError(f"line {number}: expected keyword=value inside a section")
        current[key.strip()] = value.strip()
    return sections


def read_service(name, environ=None):
    """The keywords of service name, from the first service file that defines it."""
    paths = service_file_paths(environ)
    for path in paths:
        try:
            with open(path, encoding="utf-8") as file:
                text = file.read()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise DbError(
                "config", f"cannot read {path}: {exc}", CONFIGURATION
            ) from exc
        try:
            sections = parse_service_file(text)
        except ValueError as exc:
            raise DbError("config", f"{path}: {exc}", CONFIGURATION) from exc
        if name in sections:
            return dict(sections[name])
    raise DbError(
        "config",
        f"no libpq service [{name}] in {' or '.join(paths)} (PGSERVICEFILE names the file)",
        CONFIGURATION,
    )


def expected_identity(params):
    """The identity a service entry expects of its database, or None."""
    match = _IDENTITY_OPTION.search(params.get("options", ""))
    return match.group(1) if match else None


def _host_count(params):
    hosts = params.get("host") or params.get("hostaddr") or ""
    return max(1, len(hosts.split(",")))


# ------------------------------------------------------------------------------------------
# Errors
# ------------------------------------------------------------------------------------------

_AUTH_PATTERNS = (
    "password authentication failed",
    "no pg_hba.conf entry",
    "authentication failed",
    "no password supplied",
    "password is required",
    'role "',  # role "x" does not exist
    "is not permitted to log in",
)


def classify(exc, timed_out=False):
    """DbError for a driver error (timed_out: our deadline cut the connection)."""
    if timed_out:
        return DbError("unreachable", "no answer within its time bound", TRANSIENT)
    message = str(exc).strip()
    low = message.lower()
    state = getattr(exc, "sqlstate", None)
    if "conflict with recovery" in low:
        return DbError("replay_conflict", message, TRANSIENT)
    if state in _RETRYABLE:
        return DbError("db_error", message)  # retried by writes; otherwise dropped
    if state in ("28P01", "28000") or (
        state is None and any(pattern in low for pattern in _AUTH_PATTERNS)
    ):
        return DbError("auth", message, CONFIGURATION)
    if state == "42501" or "permission denied" in low:
        return DbError("permission", message, CONFIGURATION)
    if (
        state == "25006"
        or "session is read-only" in low
        or "hot standby mode" in low
        or "read-only transaction" in low
    ):
        return DbError("read_only", message, CONFIGURATION)
    if (
        state in ("3D000", "3F000", "42P01")
        or ("database" in low and "does not exist" in low)
        or ("relation" in low and "does not exist" in low)
    ):
        return DbError("missing", message, CONFIGURATION)
    if state in ("53100", "58030"):
        return DbError("io", message)
    if state is None or state.startswith(("08", "53", "57")) or state == "57014":
        # refused, reset or closed connections, too many connections, starting up,
        # shutting down, a statement timeout: these pass with time
        if psycopg is not None and isinstance(
            exc, (psycopg.OperationalError, psycopg.InterfaceError)
        ):
            return DbError("unreachable", message, TRANSIENT)
        if state is not None:
            return DbError("unreachable", message, TRANSIENT)
    return DbError("db_error", message)


def _driver_missing():
    return DbError(
        "driver_missing",
        "the PostgreSQL driver is not installed: install pytest-testmon[postgres] "
        "(psycopg), or use the staged client",
        CONFIGURATION,
    )


# ------------------------------------------------------------------------------------------
# Connections with hard time bounds
# ------------------------------------------------------------------------------------------


class Row(tuple):
    """A result row indexed by position and by column name (like sqlite3.Row)."""

    def __new__(cls, values, index):
        row = super().__new__(cls, values)
        row._index = index  # pylint: disable=protected-access
        return row

    def __getitem__(self, key):
        if isinstance(key, str):
            return tuple.__getitem__(self, self._index[key])
        return tuple.__getitem__(self, key)

    def keys(self):
        return list(self._index)


def _row_factory(cursor):
    description = cursor.description
    if not description:
        return tuple
    index = {column.name: position for position, column in enumerate(description)}

    def make(values):
        return Row(values, index)

    return make


def _sever(conn):
    """Make the connection's pending read or write fail now (the deadline passed)."""
    try:
        dup = os.dup(conn.pgconn.socket)
    except (OSError, ValueError, AttributeError) + (
        (psycopg.Error,) if psycopg else ()
    ):
        return
    sock = socket.socket(fileno=dup)
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    finally:
        sock.close()


class _Guard:
    """Cut the connection if the body runs past `seconds` (a silent server never answers)."""

    def __init__(self, conn, seconds):
        self.conn = conn
        self.seconds = seconds
        self.fired = False
        self._timer = None

    def __enter__(self):
        if self.seconds is not None:
            self._timer = threading.Timer(max(0.001, self.seconds), self._fire)
            self._timer.daemon = True
            self._timer.start()
        return self

    def _fire(self):
        self.fired = True
        _sever(self.conn)

    def __exit__(self, *args):
        if self._timer is not None:
            self._timer.cancel()


def _connect(params, deadline):
    """psycopg.connect(**params), abandoned (and closed later) at the monotonic deadline."""
    lock = threading.Lock()
    outcome = {}

    def target():
        try:
            conn = psycopg.connect(autocommit=True, row_factory=_row_factory, **params)
        except BaseException as exc:  # pylint: disable=broad-except
            outcome["error"] = exc
            return
        with lock:
            if outcome.get("abandoned"):
                conn.close()
            else:
                outcome["conn"] = conn

    thread = threading.Thread(target=target, name="testmon-pg-connect", daemon=True)
    thread.start()
    thread.join(max(0.0, deadline - time.monotonic()))
    with lock:
        if "conn" in outcome:
            return outcome["conn"]
        if "error" in outcome:
            raise classify(outcome["error"])
        outcome["abandoned"] = True
    raise DbError("unreachable", "connecting did not finish in time", TRANSIENT)


def _close_quietly(conn):
    if conn is None:
        return
    try:
        conn.close()
    except Exception:  # pylint: disable=broad-except
        pass


# connections of live storages, made harmless in a forked child (its exit must not close
# the parent's server sessions)
_LIVE = weakref.WeakSet()


def _after_fork_in_child():
    for storage in list(_LIVE):
        storage._abandon_after_fork()  # pylint: disable=protected-access


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)


# ------------------------------------------------------------------------------------------
# The backend
# ------------------------------------------------------------------------------------------


def open_postgres(location, *, readonly, timeout, create, standby_max_age=None):
    if psycopg is None:
        raise _driver_missing()
    return PgStorage(
        location,
        readonly=readonly,
        timeout=timeout,
        create=create,
        standby_max_age=standby_max_age,
    )


class _Endpoint:
    """One server as seen through a service entry, with what its probe found."""

    def __init__(self, role, service, params):
        self.role = role  # "write" or "read"
        self.service = service
        self.params = params
        self.expected = expected_identity(params)
        self.conn = None
        self.standby = None
        self.identity = None
        self.schema = (
            None  # {"schema_version", "compat_version", "application"} or None
        )

    def close(self):
        conn, self.conn = self.conn, None
        _close_quietly(conn)


class _PgSelectionReads(SelectionReads):
    """SelectionReads in one REPEATABLE READ READ ONLY transaction: sets go as arrays."""

    def __init__(self, storage, conn, guard):
        self.storage = storage
        self.conn = conn
        self.guard = guard

    def _rows(self, sql, params=()):
        try:
            return self.conn.execute(sql, params).fetchall()
        except psycopg.Error as exc:
            raise classify(exc, self.guard.fired) from exc

    def fingerprints(self, env_id):
        return self._rows(
            "SELECT f.id, f.filename, f.checksums FROM dep_fp f WHERE f.id IN ("
            " SELECT od.fp_id FROM observation_dep od JOIN observation o"
            " ON o.id = od.observation_id WHERE o.env_id = %s)",
            (env_id,),
        )

    def fingerprint_memo(self, fshas, pkey):
        if not fshas:
            return {}
        # one range of fp_match_content per current content, filtered to these
        # fingerprints on the server; a row counts only at its own file's content (two
        # files may share one). Never join dep_fp on filename, which has no index: that
        # hashed every row of both tables, spilling to temporary files.
        rows = self._rows(
            "SELECT m.fp_id, m.fsha, m.valid FROM unnest(%s::text[]) AS c(fsha) "
            "JOIN fp_match m ON m.parser_key = %s AND m.fsha = c.fsha "
            "WHERE m.fp_id = ANY(%s::bigint[])",
            (sorted(set(fshas.values())), pkey, sorted(fshas)),
        )
        return {fp_id: valid for fp_id, fsha, valid in rows if fshas.get(fp_id) == fsha}

    def observations(self, env_id):
        return self._rows(
            "SELECT id, test_name, failed, duration, superseded, last_seen_at "
            "FROM observation WHERE env_id = %s",
            (env_id,),
        )

    def valid_observation_ids(self, env_id, valid_fp_ids):
        return {
            row[0]
            for row in self._rows(
                "SELECT o.id FROM observation o "
                "JOIN observation_dep od ON od.observation_id = o.id "
                "LEFT JOIN unnest(%s::bigint[]) AS v(id) ON v.id = od.fp_id "
                "WHERE o.env_id = %s GROUP BY o.id, o.dep_count "
                "HAVING count(*) = o.dep_count AND count(v.id) = o.dep_count",
                (sorted(set(valid_fp_ids)), env_id),
            )
        }

    def observation_dep_files(self, observation_ids):
        return self._rows(
            "SELECT od.observation_id, f.id, f.filename FROM observation_dep od "
            "JOIN dep_fp f ON f.id = od.fp_id WHERE od.observation_id = ANY(%s) "
            "ORDER BY od.observation_id, f.filename",
            (sorted(set(observation_ids)),),
        )

    def collection_snapshots(self, env_id, context_hashes):
        if not context_hashes:
            return []
        names, contexts = zip(*sorted(context_hashes.items()))
        return [
            (filename, json.loads(names_json))
            for filename, names_json in self._rows(
                "SELECT s.filename, s.test_names FROM collection_snapshot s "
                "JOIN unnest(%s::text[], %s::text[]) AS k(filename, context_hash) "
                f"ON s.file_digest = {SCHEMA}.text_digest(k.filename) "
                "AND s.filename = k.filename AND s.context_hash = k.context_hash "
                "WHERE s.env_id = %s",
                (list(names), list(contexts), env_id),
            )
        ]


class PgStorage(Storage):  # pylint: disable=too-many-public-methods,too-many-instance-attributes
    """A testmon database on PostgreSQL: the write service's main and the read service."""

    def __init__(
        self, location, *, readonly, timeout, create=False, standby_max_age=None
    ):
        self.location = location
        self.service = location.service
        self.readonly = readonly
        self.timeout = float(timeout)
        hours = (
            DEFAULT_STANDBY_MAX_AGE_HOURS
            if standby_max_age is None
            else standby_max_age
        )
        self.standby_max_age = float(hours) * 3600.0
        self.file_created = False
        self._deadline = time.monotonic() + self.timeout if readonly else None
        self._writer = None  # _Endpoint of the main, while reachable
        self._reader = None  # _Endpoint of the read service
        self._source = None  # "standby" or "main": the server selection reads
        self._selecting = None  # the connection of the selection attempt in progress
        self._selection_end = None
        self._identity = None
        self._writes_off = None  # (reason_code, detail): off for the rest of the run
        self._main_unreachable = None  # detail while the main is unreachable
        self._reader_unreachable = None  # detail when the read service did not answer
        self._next_reconnect = 0.0
        self._standby_age = None
        self._selected_alone = False
        self._unknown_environment = False
        self._wrote = False
        _LIVE.add(self)
        try:
            self._open(create)
        except BaseException:
            self.close()
            raise

    # ---------------------------------------------------------------- opening and routing

    def _remaining(self, bound):
        """bound, cut to what the read-only deadline leaves (C7)."""
        if self._deadline is None:
            return bound
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise DbError("unreachable", "the deadline passed", TRANSIENT)
        return remaining if bound is None else min(bound, remaining)

    def _connect_endpoint(self, endpoint):
        params = dict(endpoint.params)
        options = [params.get("options", "").strip(), f"-c search_path={SCHEMA}"]
        if endpoint.role == "write":
            params.setdefault("target_session_attrs", "read-write")
            options.append(f"-c statement_timeout={int(self.timeout * 1000)}")
            options.append("-c synchronous_commit=off")
        else:
            options.append("-c default_transaction_read_only=on")
            bound = self._remaining(SELECTION_BUDGET)
            options.append(f"-c statement_timeout={max(1, int(bound * 1000))}")
        params["options"] = " ".join(option for option in options if option)
        params.setdefault("application_name", "testmon")
        params["connect_timeout"] = str(CONNECT_TIMEOUT)
        budget = self._remaining(CONNECT_TIMEOUT * _host_count(params) + 1.0)
        endpoint.conn = _connect(params, time.monotonic() + budget)

    def _probe(self, endpoint):
        """What the server is: standby or not, the schema, the identity (PROBE_TIMEOUT)."""
        conn = endpoint.conn
        guard = _Guard(conn, self._remaining(PROBE_TIMEOUT))
        try:
            with guard:
                row = conn.execute(
                    "SELECT pg_is_in_recovery(), "
                    f"to_regclass('{SCHEMA}.metadata') IS NOT NULL"
                ).fetchone()
                endpoint.standby = bool(row[0])
                endpoint.schema = None
                endpoint.identity = None
                if row[1]:
                    values = dict(
                        conn.execute(
                            "SELECT key, value FROM metadata WHERE key IN "
                            "('application', 'schema_version', 'compat_version', "
                            "'identity')"
                        ).fetchall()
                    )
                    endpoint.schema = values
                    endpoint.identity = values.get("identity")
                if endpoint.role == "write" and row[1] and not endpoint.standby:
                    allowed = conn.execute(
                        "SELECT bool_and(has_table_privilege(c.oid, "
                        "'SELECT, INSERT, UPDATE, DELETE')) FROM pg_class c "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = %s AND c.relkind = 'r'",
                        (SCHEMA,),
                    ).fetchone()[0]
                    if not allowed:
                        raise DbError(
                            "permission",
                            f"the role of service {endpoint.service} cannot write the "
                            f"{SCHEMA} tables",
                            CONFIGURATION,
                        )
        except psycopg.Error as exc:
            raise classify(exc, guard.fired) from exc

    def _check_schema(self, endpoint):
        """Raise the configuration fault of a missing, foreign or incompatible schema."""
        schema = endpoint.schema
        where = f"service {endpoint.service}"
        if schema is None:
            raise DbError(
                "missing",
                f"{where} has no testmon schema; create it once with "
                f"`testmon-admin --db {self.location.path} init`",
                CONFIGURATION,
            )
        if schema.get("application") != APPLICATION:
            raise DbError(
                "foreign_db",
                f"{where}: the {SCHEMA} schema is not this testmon fork's",
                CONFIGURATION,
            )
        version = int(schema.get("schema_version") or 0)
        compat = int(schema.get("compat_version") or version)
        if version > dbmod.DATA_VERSION and compat > dbmod.DATA_VERSION:
            raise DbError(
                "incompatible_schema",
                f"database schema {version} requires a testmon supporting schema "
                f">= {compat}; this testmon supports {dbmod.DATA_VERSION}",
                CONFIGURATION,
            )
        if version < dbmod.DATA_VERSION and not self._migration_path_exists(version):
            raise DbError(
                "incompatible_schema",
                f"database schema {version} cannot be migrated to {dbmod.DATA_VERSION}",
                CONFIGURATION,
            )

    @staticmethod
    def _migration_path_exists(version):
        reachable = version
        for step in sorted(MIGRATIONS):
            if reachable < step <= dbmod.DATA_VERSION:
                reachable = step
        return reachable == dbmod.DATA_VERSION

    def _check_expected(self, endpoint):
        if endpoint.expected and endpoint.identity != endpoint.expected:
            raise DbError(
                "identity",
                f"service {endpoint.service} reaches database {endpoint.identity}; the "
                f"client files expect {endpoint.expected}",
                CONFIGURATION,
            )

    def _open(self, create):
        if self.readonly:
            self._open_reader_only()
        elif create:
            self._open_for_init()
        else:
            self._open_routed()

    def _open_reader_only(self):
        self._reader = _Endpoint(
            "read", f"{self.service}-read", read_service(f"{self.service}-read")
        )
        self._connect_endpoint(self._reader)
        self._probe(self._reader)
        self._check_schema(self._reader)
        self._check_expected(self._reader)
        self._identity = self._reader.identity
        self._source = "standby" if self._reader.standby else "main"

    def _open_for_init(self):
        writer = _Endpoint(
            "write", f"{self.service}-write", read_service(f"{self.service}-write")
        )
        self._writer = writer
        self._connect_endpoint(writer)
        self._probe(writer)
        if writer.standby:
            raise DbError(
                "read_only",
                f"service {writer.service} reaches a standby; init runs on the main",
                CONFIGURATION,
            )
        if writer.schema is None:
            self.file_created = self._initialize(writer.conn)
            self._probe(writer)
        self._check_schema(writer)
        if self.file_created is False:
            self._check_expected(writer)
        self._identity = writer.identity
        self._source = "main"

    def _initialize(self, conn):
        identity = uuid.uuid4().hex
        timestamp = dbmod.now()
        try:
            with _Guard(conn, self.timeout), conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(hashtext('testmon-init'))")
                if conn.execute(
                    f"SELECT to_regclass('{SCHEMA}.metadata') IS NOT NULL"
                ).fetchone()[0]:
                    return False  # another init won the race
                for statement in SCHEMA_STATEMENTS:
                    conn.execute(statement)
                conn.execute(
                    "INSERT INTO metadata (key, value) VALUES "
                    "('application', %s), ('schema_version', %s), "
                    "('compat_version', %s), ('created_at', %s), ('identity', %s)",
                    (
                        Jsonb(APPLICATION),
                        Jsonb(dbmod.DATA_VERSION),
                        Jsonb(dbmod.COMPAT_VERSION),
                        Jsonb(timestamp),
                        Jsonb(identity),
                    ),
                )
        except psycopg.Error as exc:
            raise classify(exc) from exc
        return True

    def _open_routed(self):  # pylint: disable=too-many-branches
        write_params = read_service(f"{self.service}-write")
        read_params = read_service(f"{self.service}-read")
        writer = _Endpoint("write", f"{self.service}-write", write_params)
        reader = _Endpoint("read", f"{self.service}-read", read_params)
        # the main: reachable or not; a configuration fault stops the run
        try:
            self._connect_endpoint(writer)
            self._probe(writer)
        except DbError as exc:
            writer.close()
            if exc.kind == CONFIGURATION:
                raise
            self._main_unreachable = exc.detail
        else:
            if writer.standby:
                raise DbError(
                    "read_only",
                    f"service {writer.service} reaches a standby, not the main",
                    CONFIGURATION,
                )
            self._check_schema(writer)
            self._check_expected(writer)
            self._writer = writer
            self._identity = writer.identity
        # the read service, whatever its role
        try:
            self._connect_endpoint(reader)
            self._probe(reader)
        except DbError as exc:
            reader.close()
            if exc.kind == CONFIGURATION:
                raise
            self._reader_unreachable = exc.detail
            reader = None
        if reader is not None:
            if self._writer is not None:
                if reader.schema is not None and reader.identity != self._identity:
                    raise DbError(
                        "identity",
                        f"the read service reaches database {reader.identity}, the "
                        f"write service {self._identity}",
                        CONFIGURATION,
                    )
                if reader.schema is not None:
                    self._check_expected(reader)
            self._reader = reader
        if self._writer is not None:
            self._choose_with_main()
        else:
            self._choose_without_main()

    def _choose_with_main(self):
        reader = self._reader
        if reader is None or reader.schema is None:
            self._source = "main"
            return
        if not reader.standby:  # the read service reached the main itself
            self._source = "main"
            return
        if self._caught_up(reader):
            self._source = "standby"
        else:
            self._source = "main"

    def _caught_up(self, reader):
        """Wait (CATCH_UP_WAIT at most) until the standby replayed the main's position."""
        conn = self._writer.conn
        guard = _Guard(conn, PROBE_TIMEOUT)
        try:
            with guard:
                target = conn.execute(
                    "SELECT pg_current_wal_insert_lsn()::text"
                ).fetchone()[0]
        except psycopg.Error as exc:
            error = classify(exc, guard.fired)
            self._main_lost(error)
            return False
        deadline = time.monotonic() + CATCH_UP_WAIT
        while True:
            guard = _Guard(reader.conn, PROBE_TIMEOUT)
            try:
                with guard:
                    done, paused = reader.conn.execute(
                        "SELECT pg_wal_lsn_diff(pg_last_wal_replay_lsn(), %s::pg_lsn) >= 0,"
                        " pg_get_wal_replay_pause_state() <> 'not paused'",
                        (target,),
                    ).fetchone()
            except psycopg.Error:
                return False
            if paused:  # it will not see what the run writes: read the main
                return False
            if done:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def _choose_without_main(self):
        reader = self._reader
        if reader is None:
            raise DbError(
                "unreachable",
                f"neither the main nor the read service answered ({self._main_unreachable})",
                TRANSIENT,
            )
        self._check_schema(reader)
        self._check_expected(reader)
        self._identity = reader.identity
        self._writes_off = (
            "unreachable",
            f"the main is unreachable ({self._main_unreachable})",
        )
        if not reader.standby:
            # the read service reached a main the write service could not: read it
            self._source = "main"
            return
        if not reader.expected:
            raise DbError(
                "no_reader",
                f"the main is unreachable and service {reader.service} names no expected "
                "identity, so its copy may not select alone",
                TRANSIENT,
            )
        if self.standby_max_age <= 0:
            raise DbError(
                "no_reader",
                "the main is unreachable and standby_max_age is 0: no copy selects alone",
                TRANSIENT,
            )
        guard = _Guard(reader.conn, PROBE_TIMEOUT)
        try:
            with guard:
                received, replayed_all, age = reader.conn.execute(
                    "SELECT pg_last_wal_receive_lsn() IS NOT NULL, "
                    "pg_last_wal_receive_lsn() IS NOT NULL AND "
                    "pg_wal_lsn_diff(pg_last_wal_replay_lsn(), pg_last_wal_receive_lsn())"
                    " >= 0 AND pg_get_wal_replay_pause_state() = 'not paused', "
                    "extract(epoch FROM now() - pg_last_xact_replay_timestamp())::float8"
                ).fetchone()
        except psycopg.Error as exc:
            raise classify(exc, guard.fired) from exc
        if not replayed_all:
            why = (
                "holds WAL it has not replayed" if received else "has received nothing"
            )
            raise DbError(
                "no_reader",
                f"the main is unreachable and the copy {why}",
                TRANSIENT,
            )
        if age is None or age >= self.standby_max_age:
            shown = "unknown" if age is None else f"{age / 3600:.1f} h"
            raise DbError(
                "no_reader",
                f"the main is unreachable and the copy's newest record is {shown} old "
                f"(standby_max_age {self.standby_max_age / 3600:g} h)",
                TRANSIENT,
            )
        self._source = "standby"
        self._standby_age = age
        self._selected_alone = True

    def _main_lost(self, error):
        if self._writer is not None:
            self._writer.close()
            self._writer = None
        self._main_unreachable = error.detail
        self._next_reconnect = time.monotonic() + RECONNECT_COOLDOWN

    def routing_info(self):
        writes = "off" if (self._writes_off or self._writer is None) else "main"
        reason = None
        if self._writes_off:
            reason = f"{self._writes_off[0]}: {self._writes_off[1]}"
        elif self._writer is None and not self.readonly:
            reason = f"unreachable: the main is unreachable ({self._main_unreachable})"
        return {
            "backend": "postgres",
            "locator": self.location.path,
            "identity": self._identity,
            "reads": self._source,
            "writes": "none" if self.readonly else writes,
            "writes_off_reason": reason,
            "main_reachable": self._main_unreachable is None,
            "selected_alone": self._selected_alone,
            "standby_age": self._standby_age,
            "unknown_environment": self._unknown_environment,
        }

    # ---------------------------------------------------------------- connections in use

    def _read_conn(self):
        if self._selecting is not None:
            return self._selecting
        # the copy serves reads only while it is known to hold what this run sees: once
        # the run has written, reads go to the main while it is reachable
        if self._source == "standby" and self._reader is not None:
            if not self._wrote or self._writer is None:
                return self._reader.conn
        if self._writer is not None:
            return self._writer.conn
        if self._reader is not None:
            return self._reader.conn
        raise DbError("unreachable", "no server to read from", TRANSIENT)

    def _read(self, sql, params=(), bound=None):
        conn = self._read_conn()
        guard = _Guard(conn, self._remaining(bound or max(self.timeout, PROBE_TIMEOUT)))
        try:
            with guard:
                return conn.execute(sql, params).fetchall()
        except psycopg.Error as exc:
            raise classify(exc, guard.fired) from exc

    def _writer_conn(self):
        if self.readonly:
            raise DbError("permission", "the database was opened read-only")
        if self._writes_off:
            raise DbError("writes_off", f"{self._writes_off[0]}: {self._writes_off[1]}")
        if self._writer is not None:
            return self._writer.conn
        if time.monotonic() < self._next_reconnect:
            raise DbError(
                "unreachable",
                f"the main is unreachable ({self._main_unreachable}); writes are off "
                "until it answers",
                TRANSIENT,
            )
        self._next_reconnect = time.monotonic() + RECONNECT_COOLDOWN
        writer = _Endpoint(
            "write", f"{self.service}-write", read_service(f"{self.service}-write")
        )
        try:
            self._connect_endpoint(writer)
            self._probe(writer)
            if writer.standby:
                raise DbError(
                    "read_only",
                    f"service {writer.service} reaches a standby",
                    CONFIGURATION,
                )
            self._check_schema(writer)
            if writer.identity != self._identity:
                raise DbError(
                    "identity",
                    f"the main now reports database {writer.identity}, the run opened "
                    f"{self._identity}",
                    CONFIGURATION,
                )
        except DbError as exc:
            writer.close()
            if exc.kind == CONFIGURATION:
                self._writes_off = (exc.reason_code, exc.detail)
            else:
                self._main_unreachable = exc.detail
            raise
        self._writer = writer
        self._main_unreachable = None
        return writer.conn

    def _write(self, body):
        """Run body(conn) in one transaction on the main; retried on conflicts."""
        conn = self._writer_conn()
        for attempt in range(1, WRITE_ATTEMPTS + 1):
            guard = _Guard(conn, self.timeout)
            try:
                with guard, conn.transaction():
                    result = body(conn)
                self._wrote = True
                return result
            except psycopg.Error as exc:
                state = getattr(exc, "sqlstate", None)
                if state in _RETRYABLE and attempt < WRITE_ATTEMPTS and not guard.fired:
                    time.sleep(random.uniform(0.02, 0.2) * attempt)
                    continue
                error = classify(exc, guard.fired)
                if error.reason_code == "unreachable":
                    self._main_lost(error)
                elif error.kind == CONFIGURATION:
                    self._writes_off = (error.reason_code, error.detail)
                raise error from exc
        raise AssertionError("unreachable")  # pragma: no cover

    def write(self, body):
        """Public form of _write (admin, tests): body(connection) in one transaction."""
        return self._write(body)

    def close(self):
        for endpoint in (self._writer, self._reader):
            if endpoint is not None:
                endpoint.close()
        self._writer = self._reader = None
        _LIVE.discard(self)

    def _abandon_after_fork(self):
        """In a forked child: never touch, and never close, the parent's sessions."""
        for endpoint in (self._writer, self._reader):
            if endpoint is None or endpoint.conn is None:
                continue
            try:
                fd = endpoint.conn.pgconn.socket
                devnull = os.open(os.devnull, os.O_RDWR)
                os.dup2(devnull, fd)
                os.close(devnull)
            except (OSError, ValueError, psycopg.Error):
                pass
        self._writer = self._reader = None
        self._writes_off = (
            "writes_off",
            "a forked child does not use its parent's storage",
        )

    # ---------------------------------------------------------------- selection

    def run_selection(self, compute):
        end = time.monotonic() + self._remaining(SELECTION_BUDGET)
        first = self._source
        if self._wrote and self._writer is not None:
            first = "main"  # the copy may not hold yet what this storage wrote
        attempts = [first, first]
        if first == "standby":
            attempts.append("main")
        last = None
        for number, source in enumerate(attempts):
            if number and source == "main" and self._writer is None:
                continue
            conn = self._selection_conn(source, retry=number > 0)
            if conn is None:
                continue
            self._selecting, self._selection_end = conn, end
            try:
                result = compute()
            except DbError as exc:
                if exc.kind == CONFIGURATION:
                    raise
                last = exc
                continue
            finally:
                self._selecting = self._selection_end = None
            if source != first:  # the copy failed twice: the main selected
                self._source = source
                self._selected_alone = False
                self._standby_age = None
            return result
        raise last or DbError(
            "unreachable", "no server could serve the selection", TRANSIENT
        )

    def _selection_conn(self, source, retry):
        if source == "main":
            return (
                self._writer.conn
                if self._writer is not None
                else (self._reader.conn if self._reader is not None else None)
            )
        reader = self._reader
        if reader is None:
            return None
        if retry and (reader.conn is None or reader.conn.closed or reader.conn.broken):
            reader.close()
            try:
                self._connect_endpoint(reader)
                self._probe(reader)
            except DbError:
                reader.close()
                return None
            if reader.identity != self._identity:
                return None
        return reader.conn

    @contextmanager
    def selection_reads(self):
        conn = self._selecting or self._read_conn()
        end = self._selection_end or time.monotonic() + self._remaining(
            SELECTION_BUDGET
        )
        remaining = max(0.001, end - time.monotonic())
        guard = _Guard(conn, remaining)
        with guard:
            try:
                conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
                conn.execute(
                    f"SET LOCAL statement_timeout = {max(1, int(remaining * 1000))}"
                )
            except psycopg.Error as exc:
                raise classify(exc, guard.fired) from exc
            ok = False
            try:
                yield _PgSelectionReads(self, conn, guard)
                ok = True
            finally:
                try:
                    conn.execute("COMMIT" if ok else "ROLLBACK")
                except psycopg.Error as exc:
                    if ok:
                        raise classify(exc, guard.fired) from exc  # pylint: disable=lost-exception

    # ---------------------------------------------------------------- metadata

    def schema_version(self):
        rows = self._read("SELECT value FROM metadata WHERE key = 'schema_version'")
        return int(rows[0][0]) if rows else 0

    def write_attribute(self, attribute, data, exec_id=None):
        key = f"{exec_id}:{attribute}"
        self._write(
            lambda conn: conn.execute(
                "INSERT INTO metadata (key, value) VALUES (%s, %s) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (key, Jsonb(data)),
            )
        )

    def fetch_attribute(self, attribute, default=None, exec_id=None):
        rows = self._read(
            "SELECT value FROM metadata WHERE key = %s", (f"{exec_id}:{attribute}",)
        )
        return rows[0][0] if rows else default

    def increment_attributes(self, attributes_to_increment, exec_id=None):
        keys = [f"{exec_id}:{name}" for name in attributes_to_increment]
        # exact decimals: one numeric[] for ints and floats alike
        values = [
            Decimal(str(value or 0)) for value in attributes_to_increment.values()
        ]
        if not keys:
            return

        def body(conn):
            conn.execute(
                "INSERT INTO metadata (key, value) "
                "SELECT k, to_jsonb(v) FROM unnest(%s::text[], %s::numeric[]) AS u(k, v) "
                "ON CONFLICT (key) DO UPDATE SET value = to_jsonb("
                "coalesce((metadata.value #>> '{}')::numeric, 0) "
                "+ (excluded.value #>> '{}')::numeric)",
                (keys, values),
            )

        self._write(body)

    def fetch_saving_totals(self, select):
        prefix = "" if select else "potential_"
        return tuple(
            self.fetch_attribute(attribute=f"{prefix}{name}", default=0)
            for name in ("time_saved", "time_all", "tests_saved", "tests_all")
        )

    # ---------------------------------------------------------------- environments

    def _environment_row(self, key, use_reader=False):
        sql = (
            "SELECT id, last_used_at FROM environment WHERE "
            f"key_digest = {SCHEMA}.env_digest(%s, %s, %s, %s) AND project = %s "
            "AND name = %s AND system_packages = %s AND python_version = %s"
        )
        rows = self._read(sql, key + key) if use_reader else None
        if not use_reader:
            conn = self._writer_conn()
            guard = _Guard(conn, self.timeout)
            try:
                with guard:
                    rows = conn.execute(sql, key + key).fetchall()
            except psycopg.Error as exc:
                error = classify(exc, guard.fired)
                if error.reason_code == "unreachable":
                    self._main_lost(error)
                raise error from exc
        return rows[0] if rows else None

    def fetch_or_create_environment(self, environment_name, python_version, project=""):
        """(env_id, packages_changed), as testmon.db's: an environment is (project, name,
        python_key(python_version)), and its system_packages is always "".

        Older clients kept each patch release apart ("3.12.0", "3.12.12"). The first run
        of an environment, and its first run each day after, folds them into it
        (_fold_environments): with no environment of its own yet, the one of them holding
        the most observations becomes it, a change of its key alone; once it has one, those
        an older client has left unused for dbmod.FOLD_IDLE (two days) join it, so that the
        older client keeps its records while it runs."""
        key = (project or "", environment_name, "", dbmod.python_key(python_version))
        prefix = dbmod.patch_release_prefix(key[3])
        row = self._environment_row(key)
        if row and row["last_used_at"] > dbmod.now() - dbmod.LAST_USED_GRANULARITY:
            return row["id"], False

        def body(conn):
            timestamp = dbmod.now()
            found = []
            if prefix:
                # locked first: a concurrent first run waits here, then finds what this made
                found = conn.execute(
                    "SELECT id, last_used_at FROM environment WHERE project = %s "
                    "AND name = %s AND system_packages = '' "
                    "AND substr(python_version, 1, %s) = %s ORDER BY id FOR UPDATE",
                    (key[0], key[1], len(prefix), prefix),
                ).fetchall()
            sources = [env for env, _ in found]
            if sources:
                own = conn.execute(
                    "SELECT id FROM environment WHERE "
                    f"key_digest = {SCHEMA}.env_digest(%s, %s, %s, %s) AND project = %s "
                    "AND name = %s AND system_packages = %s AND python_version = %s",
                    key + key,
                ).fetchone()
                idle = [
                    env for env, used in found if used < timestamp - dbmod.FOLD_IDLE
                ]
                if own is not None and idle:
                    return own[0], False, idle
            if sources and own is None:
                counts = dict(
                    conn.execute(
                        "SELECT env_id, count(*) FROM observation "
                        "WHERE env_id = ANY(%s) GROUP BY env_id",
                        (sources,),
                    ).fetchall()
                )
                target = max(sources, key=lambda env: (counts.get(env, 0), env))
                rest = [env for env in sources if env != target]
                # its use is recorded now, or once the others are folded into it
                conn.execute(
                    "UPDATE environment SET python_version = %s, last_used_at = "
                    "CASE WHEN %s THEN last_used_at ELSE %s END WHERE id = %s",
                    (key[3], bool(rest), timestamp, target),
                )
                return target, False, rest
            other = conn.execute(
                "SELECT 1 FROM environment WHERE project = %s AND name = %s LIMIT 1",
                key[:2],
            ).fetchone()
            result = conn.execute(
                "INSERT INTO environment (project, name, system_packages, python_version,"
                " created_at, last_used_at) VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (key_digest) DO UPDATE SET last_used_at = excluded.last_used_at "
                "RETURNING id, project, name, system_packages, python_version, "
                "(xmax = 0) AS inserted",
                key + (timestamp, timestamp),
            ).fetchone()
            if tuple(result[1:5]) != key:
                raise DbError("db_error", "environment key digest collision")
            return result[0], bool(other) and bool(result[5]), []

        env_id, changed, sources = self._write(body)
        if sources:
            self._fold_environments(env_id, sources)
        return env_id, changed

    def _fold_environments(self, target, sources):
        """Fold the environments sources (patch releases older clients kept apart) into
        target, as testmon.db's DB._fold_environments, in transactions of at most GC_CHUNK
        observations of each kind, so that none outlasts the db_timeout however large they
        are. Then, in one: their collection snapshots join target's, each source leaves
        every key, and target's use is recorded. Until then target's last use is as it was,
        so that a fold interrupted part way is taken up again by the next run that finds it
        unused for a day (or new); meanwhile runs select from what target holds."""
        chunk = dbmod.GC_CHUNK
        for source in sources:

            def step(conn, source=source):
                newer = conn.execute(
                    "UPDATE observation t SET failed = s.failed, duration = s.duration, "
                    "superseded = s.superseded, last_seen_at = s.last_seen_at, "
                    "last_used_at = greatest(t.last_used_at, s.last_used_at) FROM ("
                    " SELECT n.id AS target_id, o.failed, o.duration, o.superseded,"
                    " o.last_seen_at, o.last_used_at FROM observation o"
                    " JOIN observation n ON n.env_id = %s AND n.name_digest = o.name_digest"
                    " AND n.test_name = o.test_name AND n.deps_hash = o.deps_hash"
                    f" WHERE o.env_id = %s AND o.last_seen_at > n.last_seen_at LIMIT {chunk}"
                    ") s WHERE t.id = s.target_id",
                    (target, source),
                ).rowcount
                moved = conn.execute(
                    "UPDATE observation SET env_id = %s WHERE id IN ("
                    " SELECT o.id FROM observation o WHERE o.env_id = %s AND NOT EXISTS ("
                    "  SELECT 1 FROM observation n WHERE n.env_id = %s"
                    "  AND n.name_digest = o.name_digest AND n.deps_hash = o.deps_hash)"
                    f" LIMIT {chunk})",
                    (target, source, target),
                ).rowcount
                return max(newer, moved)

            while self._write(step) >= chunk:
                pass

        def finish(conn):
            for source in sources:
                conn.execute(
                    "INSERT INTO collection_snapshot (env_id, filename, context_hash, "
                    "test_names, recorded_at) SELECT %s, filename, context_hash, "
                    "test_names, recorded_at FROM collection_snapshot WHERE env_id = %s "
                    "ON CONFLICT (env_id, file_digest, context_hash) DO UPDATE SET "
                    "test_names = excluded.test_names, recorded_at = excluded.recorded_at "
                    "WHERE excluded.recorded_at > collection_snapshot.recorded_at",
                    (target, source),
                )
                conn.execute(
                    "UPDATE environment SET system_packages = %s "
                    "WHERE id = %s AND system_packages = ''",
                    (f"(folded {source} into {target})", source),
                )
            conn.execute(
                "UPDATE environment SET last_used_at = %s WHERE id = %s",
                (dbmod.now(), target),
            )

        self._write(finish)

    def initiate_execution(  # pylint: disable=unused-argument
        self,
        environment_name,
        python_version,
        execution_metadata=None,
        project="",
    ):
        key = (project or "", environment_name, "", dbmod.python_key(python_version))
        exec_id = packages_changed = None
        if self._writer is not None:
            try:
                exec_id, packages_changed = self.fetch_or_create_environment(
                    environment_name, python_version, project=project
                )
            except DbError as exc:
                if exc.kind == CONFIGURATION or self._writer is not None:
                    raise
                # the main went away: look the environment up in the copy
                self._writes_off = self._writes_off or (
                    "unreachable",
                    f"the main is unreachable ({self._main_unreachable})",
                )
        if exec_id is None:
            row = self._environment_row(key, use_reader=True)
            if row is not None:
                exec_id, packages_changed = row["id"], False
            else:
                # no deselection, every requested test runs, nothing is stored
                self._unknown_environment = True
                self._writes_off = (
                    "writes_off",
                    "this environment is unknown to the copy and the main is unreachable",
                )
                packages_changed = False
        return {
            "exec_id": exec_id,
            "filenames": None,
            "packages_changed": bool(packages_changed),
        }

    def environment_ids(self, name):
        return {
            row[0]
            for row in self._read("SELECT id FROM environment WHERE name = %s", (name,))
        }

    # ---------------------------------------------------------------- sessions

    def start_session(self, env_id, select, collect, rootdir_hash=None, git_head=None):
        def body(conn):
            return conn.execute(
                "INSERT INTO session (env_id, started_at, pid, host, rootdir_hash, "
                "git_head, select_mode, collect_mode, status) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'running') RETURNING id",
                (
                    env_id,
                    dbmod.now(),
                    os.getpid(),
                    socket.gethostname(),
                    rootdir_hash,
                    git_head,
                    int(select),
                    int(collect),
                ),
            ).fetchone()[0]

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
        assignments = "".join(f", {column} = %s" for column in columns)

        def body(conn):
            conn.execute(
                f"UPDATE session SET finished_at = %s, status = %s{assignments} "
                "WHERE id = %s",
                (dbmod.now(), status, *columns.values(), session_id),
            )

        self._write(body)

    def session_counts(self):
        return [
            {"status": row[0], "n": row[1]}
            for row in self._read(
                "SELECT status, count(*) AS n FROM session GROUP BY status ORDER BY status"
            )
        ]

    def mark_stale_sessions(self):
        """Sessions of this host's dead processes become interrupted; other hosts' stay."""
        host = socket.gethostname()
        rows = self._read(
            "SELECT id, pid FROM session WHERE status = 'running' AND host = %s",
            (host,),
        )
        dead = []
        for row in rows:
            if row["pid"] == os.getpid():
                continue
            try:
                os.kill(row["pid"], 0)
            except ProcessLookupError:
                dead.append(row["id"])
            except (PermissionError, OSError, TypeError):
                continue
        if dead:
            self._write(
                lambda conn: conn.execute(
                    "UPDATE session SET status = 'interrupted' "
                    "WHERE id = ANY(%s) AND status = 'running'",
                    (dead,),
                )
            )
        return len(dead)

    # ---------------------------------------------------------------- observations

    def record_observations(self, env_id, observations, supersede=None):
        """Store a batch atomically, in a few statements whatever its size."""
        prepared = {}
        for obs in observations:
            deps = {}
            for dep in obs.deps:
                deps[(dep.filename, bytes(dep.checksums))] = dep.fsha
            if not deps:
                continue
            digest = dbmod.deps_hash(deps.keys())
            prepared.pop((obs.test_name, digest), None)
            prepared[(obs.test_name, digest)] = (obs, deps)  # the last one wins
        if not prepared:
            return 0
        pairs = sorted({key for _, deps in prepared.values() for key in deps})
        pkey = dbmod.parser_key()

        def body(conn):
            timestamp = dbmod.now()
            fp_ids = self._fingerprint_ids(conn, pairs)
            keys = sorted(prepared)
            rows = conn.execute(
                "INSERT INTO observation (env_id, test_name, deps_hash, dep_count, failed, "
                "duration, superseded, created_at, last_seen_at, last_used_at) "
                "SELECT %s, t, h, c, f, d, 0, %s, %s, %s FROM unnest("
                "%s::text[], %s::bytea[], %s::integer[], %s::smallint[], %s::float8[]) "
                "AS u(t, h, c, f, d) "
                "ORDER BY t, h "
                "ON CONFLICT (env_id, name_digest, deps_hash) DO UPDATE SET "
                "failed = excluded.failed, duration = excluded.duration, superseded = 0, "
                "last_seen_at = excluded.last_seen_at RETURNING id, test_name, deps_hash",
                (
                    env_id,
                    timestamp,
                    timestamp,
                    timestamp,
                    [name for name, _ in keys],
                    [digest for _, digest in keys],
                    [len(prepared[key][1]) for key in keys],
                    [1 if prepared[key][0].failed else 0 for key in keys],
                    [prepared[key][0].duration for key in keys],
                ),
            ).fetchall()
            obs_ids = {(row[1], bytes(row[2])): row[0] for row in rows}
            dep_rows, memo_rows, supersede_ids = [], [], set()
            for key in keys:
                obs, deps = prepared[key]
                obs_id = obs_ids[key]
                for dep_key, fsha in deps.items():
                    dep_rows.append((obs_id, fp_ids[dep_key]))
                    if fsha:
                        memo_rows.append((fp_ids[dep_key], fsha))
                if not obs.failed and supersede:
                    supersede_ids.update(
                        candidate
                        for candidate in supersede.get(obs.test_name, ())
                        if candidate != obs_id
                    )
            dep_rows.sort()
            memo_rows = sorted(set(memo_rows))
            with conn.pipeline():
                conn.execute(
                    "INSERT INTO observation_dep (observation_id, fp_id) "
                    "SELECT * FROM unnest(%s::bigint[], %s::bigint[]) "
                    "ON CONFLICT DO NOTHING",
                    ([row[0] for row in dep_rows], [row[1] for row in dep_rows]),
                )
                if memo_rows:
                    conn.execute(
                        "INSERT INTO fp_match (fp_id, fsha, parser_key, valid, checked_at) "
                        "SELECT f, s, %s, 1, %s FROM unnest(%s::bigint[], %s::text[]) "
                        "AS u(f, s) ON CONFLICT DO NOTHING",
                        (
                            pkey,
                            timestamp,
                            [row[0] for row in memo_rows],
                            [row[1] for row in memo_rows],
                        ),
                    )
                if supersede_ids:
                    conn.execute(
                        "UPDATE observation SET superseded = 1 "
                        "WHERE id = ANY(%s) AND failed = 1",
                        (sorted(supersede_ids),),
                    )
            dbmod._fault("mid_write", psycopg.OperationalError)  # pylint: disable=protected-access
            return len(prepared)

        stored = self._write(body)
        dbmod._commits["observations"] += 1  # pylint: disable=protected-access
        dbmod._fault("after_commit", psycopg.OperationalError)  # pylint: disable=protected-access
        return stored

    @staticmethod
    def _fingerprint_ids(conn, pairs):
        """{(filename, checksums): id}, inserting the missing ones; full values compared."""
        filenames = [pair[0] for pair in pairs]
        blobs = [pair[1] for pair in pairs]
        wanted = set(pairs)
        found = {}

        def collect(rows):
            for row in rows:
                key = (row[1], bytes(row[2]))
                if key in wanted:
                    found[key] = row[0]

        collect(
            conn.execute(
                "WITH v AS (SELECT * FROM unnest(%s::text[], %s::bytea[]) "
                "AS v(filename, checksums)), "
                "ins AS (INSERT INTO dep_fp (filename, checksums) "
                "SELECT filename, checksums FROM v "
                f"ORDER BY {SCHEMA}.fp_digest(filename, checksums) "
                "ON CONFLICT (fp_digest) DO NOTHING RETURNING id, filename, checksums) "
                "SELECT id, filename, checksums FROM ins UNION ALL "
                "SELECT f.id, f.filename, f.checksums FROM dep_fp f JOIN v "
                f"ON f.fp_digest = {SCHEMA}.fp_digest(v.filename, v.checksums)",
                (filenames, blobs),
            ).fetchall()
        )
        missing = sorted(wanted - set(found))
        if missing:
            # inserted by a concurrent batch that committed after this statement started
            collect(
                conn.execute(
                    "SELECT f.id, f.filename, f.checksums FROM dep_fp f JOIN unnest("
                    "%s::text[], %s::bytea[]) AS v(filename, checksums) "
                    f"ON f.fp_digest = {SCHEMA}.fp_digest(v.filename, v.checksums)",
                    ([pair[0] for pair in missing], [pair[1] for pair in missing]),
                ).fetchall()
            )
        if len(found) != len(wanted):
            raise DbError("db_error", "a fingerprint could not be stored or found")
        return found

    def insert_test_file_fps(self, tests_deps_n_outcomes, exec_id=None, supersede=None):
        if exec_id is None:
            raise DbError("writes_off", "no environment: nothing is stored")
        return self.record_observations(
            exec_id, dbmod.observations_from_upstream(tests_deps_n_outcomes), supersede
        )

    def record_selection_side_effects(self, new_memo, used_observation_ids):
        if not new_memo and not used_observation_ids:
            return
        pkey = dbmod.parser_key()
        memo = sorted({(fp_id, fsha): valid for fp_id, fsha, valid in new_memo}.items())
        used = sorted(set(used_observation_ids))

        def body(conn):
            timestamp = dbmod.now()
            with conn.pipeline():
                if memo:
                    conn.execute(
                        "INSERT INTO fp_match (fp_id, fsha, parser_key, valid, checked_at) "
                        "SELECT u.f, u.s, %s, u.v, %s FROM unnest("
                        "%s::bigint[], %s::text[], %s::smallint[]) AS u(f, s, v) "
                        "WHERE EXISTS (SELECT 1 FROM dep_fp WHERE id = u.f) "
                        "ON CONFLICT DO NOTHING",
                        (
                            pkey,
                            timestamp,
                            [key[0] for key, _ in memo],
                            [key[1] for key, _ in memo],
                            [valid for _, valid in memo],
                        ),
                    )
                if used:
                    conn.execute(
                        "UPDATE observation SET last_used_at = %s "
                        "WHERE id = ANY(%s) AND last_used_at < %s",
                        (timestamp, used, timestamp - dbmod.LAST_USED_GRANULARITY),
                    )

        self._write(body)

    def record_collection_snapshots(self, env_id, snapshots):
        if not snapshots:
            return
        if env_id is None:
            raise DbError("writes_off", "no environment: nothing is stored")
        latest = {}
        for filename, context, names in snapshots:
            latest[(filename, context)] = json.dumps(sorted(set(names)))
        keys = sorted(latest)

        def body(conn):
            timestamp = dbmod.now()
            conn.execute(
                "INSERT INTO collection_snapshot (env_id, filename, context_hash, "
                "test_names, recorded_at) SELECT %s, f, c, n, %s FROM unnest("
                "%s::text[], %s::text[], %s::text[]) AS u(f, c, n) "
                "ON CONFLICT (env_id, file_digest, context_hash) DO UPDATE SET "
                "test_names = excluded.test_names, recorded_at = excluded.recorded_at",
                (
                    env_id,
                    timestamp,
                    [key[0] for key in keys],
                    [key[1] for key in keys],
                    [latest[key] for key in keys],
                ),
            )

        self._write(body)

    # ---------------------------------------------------------------- reads

    def all_test_executions(self, exec_id):
        if exec_id is None:
            return {}
        rows = self._read(
            "SELECT DISTINCT ON (test_name) test_name, duration, failed FROM observation "
            "WHERE env_id = %s ORDER BY test_name, last_seen_at DESC, id DESC",
            (exec_id,),
        )
        return {
            row[0]: {"duration": row[1], "failed": row[2], "forced": None}
            for row in rows
        }

    def newest_durations(self, names):
        names = sorted(set(names))
        if not names:
            return {}
        rows = self._read(
            "SELECT DISTINCT ON (o.test_name) o.test_name, o.duration FROM observation o "
            "JOIN unnest(%s::text[]) AS n(name) "
            f"ON o.name_digest = {SCHEMA}.text_digest(n.name) AND o.test_name = n.name "
            "WHERE o.duration IS NOT NULL "
            "ORDER BY o.test_name, o.last_seen_at DESC, o.id DESC",
            (names,),
        )
        return {row[0]: row[1] for row in rows}

    def filenames(self, exec_id):
        rows = self._read(
            "SELECT DISTINCT f.filename FROM dep_fp f "
            "JOIN observation_dep od ON od.fp_id = f.id "
            "JOIN observation o ON o.id = od.observation_id "
            "WHERE o.env_id = %s ORDER BY f.filename",
            (exec_id,),
        )
        return [row[0] for row in rows]

    def all_filenames(self):
        return [row[0] for row in self._read("SELECT DISTINCT filename FROM dep_fp")]

    def observations_of(self, test_name, exec_id=None):
        sql = (
            "SELECT o.id, o.env_id, o.test_name, o.deps_hash, o.dep_count, o.failed, "
            "o.duration, o.superseded, o.created_at, o.last_seen_at, o.last_used_at, "
            "e.name AS env_name FROM observation o JOIN environment e ON e.id = o.env_id "
            f"WHERE o.name_digest = {SCHEMA}.text_digest(%s) AND o.test_name = %s"
        )
        params = [test_name, test_name]
        if exec_id is not None:
            sql += " AND o.env_id = %s"
            params.append(exec_id)
        return self._read(sql + " ORDER BY o.last_seen_at DESC, o.id DESC", params)

    def observation_deps(self, observation_id):
        return self._read(
            "SELECT f.id, f.filename, f.checksums FROM observation_dep od "
            "JOIN dep_fp f ON f.id = od.fp_id WHERE od.observation_id = %s "
            "ORDER BY f.filename",
            (observation_id,),
        )

    def finish_execution(self, exec_id=None, duration=None, select=True):  # pylint: disable=unused-argument
        self.maybe_gc()

    # ---------------------------------------------------------------- maintenance

    def migrate(self):
        def body(conn):
            conn.execute("LOCK TABLE metadata IN EXCLUSIVE MODE")
            current = int(
                conn.execute(
                    "SELECT value FROM metadata WHERE key = 'schema_version'"
                ).fetchone()[0]
            )
            applied = []
            for version in sorted(MIGRATIONS):
                if current < version <= dbmod.DATA_VERSION:
                    migrate_fn, compat = MIGRATIONS[version]
                    migrate_fn(conn)
                    conn.execute(
                        "UPDATE metadata SET value = %s WHERE key = 'schema_version'",
                        (Jsonb(version),),
                    )
                    conn.execute(
                        "UPDATE metadata SET value = to_jsonb(greatest("
                        "(value #>> '{}')::int, %s)) WHERE key = 'compat_version'",
                        (compat,),
                    )
                    current = version
                    applied.append(version)
            return applied

        return self._write(body)

    def maybe_gc(self, interval_hours=dbmod.DEFAULT_GC_INTERVAL_HOURS, **policy):
        key = "None:last_gc_at"

        def claim(conn):
            timestamp = dbmod.now()
            return (
                conn.execute(
                    "INSERT INTO metadata (key, value) VALUES (%s, to_jsonb(%s::float8)) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value "
                    "WHERE metadata.value IS NULL OR "
                    "(metadata.value #>> '{}')::float8 <= %s RETURNING key",
                    (key, timestamp, timestamp - interval_hours * 3600),
                ).fetchone()
                is not None
            )

        if not self._write(claim):
            return None
        return self.gc(**policy)

    def _delete_chunked(self, select_ids_sql, table, params=()):
        deleted = 0
        while True:

            def body(conn):
                ids = [
                    row[0]
                    for row in conn.execute(
                        f"{select_ids_sql} LIMIT {dbmod.GC_CHUNK}", params
                    ).fetchall()
                ]
                if ids:
                    conn.execute(f"DELETE FROM {table} WHERE id = ANY(%s)", (ids,))
                return len(ids)

            count = self._write(body)
            deleted += count
            if count < dbmod.GC_CHUNK:
                return deleted

    def gc(
        self,
        retention_days=dbmod.DEFAULT_RETENTION_DAYS,
        max_versions=dbmod.DEFAULT_MAX_VERSIONS,
        aggressive=False,
        memo_retention_days=dbmod.DEFAULT_MEMO_RETENTION_DAYS,
    ):
        timestamp = dbmod.now()
        cutoff = timestamp - retention_days * dbmod.DAY
        stats = {}
        stats["expired_observations"] = self._delete_chunked(
            "SELECT id FROM observation WHERE greatest(last_seen_at, last_used_at) < %s",
            "observation",
            (cutoff,),
        )
        stats["superseded_observations"] = self._delete_chunked(
            "SELECT id FROM observation WHERE superseded = 1 AND last_seen_at < %s",
            "observation",
            (
                timestamp
                - (0 if aggressive else dbmod.SUPERSEDED_RETENTION_DAYS) * dbmod.DAY,
            ),
        )
        stats["excess_versions"] = (
            0
            if max_versions is None
            else self._delete_chunked(
                "SELECT id FROM (SELECT id, row_number() OVER (PARTITION BY env_id, "
                "name_digest, test_name ORDER BY greatest(last_seen_at, last_used_at) "
                "DESC, id DESC) AS rn FROM observation) s WHERE rn > %s",
                "observation",
                (max_versions,),
            )
        )
        stats["orphan_fingerprints"] = self._delete_chunked(
            "SELECT id FROM dep_fp f WHERE NOT EXISTS "
            "(SELECT 1 FROM observation_dep od WHERE od.fp_id = f.id)",
            "dep_fp",
        )

        def small_tables(conn):
            result = {}
            result["memo_rows"] = conn.execute(
                "DELETE FROM fp_match WHERE checked_at < %s",
                (timestamp - (0 if aggressive else memo_retention_days) * dbmod.DAY,),
            ).rowcount
            result["snapshots"] = conn.execute(
                "DELETE FROM collection_snapshot WHERE recorded_at < %s OR "
                "(env_id, file_digest, context_hash) IN ("
                " SELECT env_id, file_digest, context_hash FROM (SELECT env_id, "
                " file_digest, context_hash, row_number() OVER (PARTITION BY env_id, "
                " file_digest ORDER BY recorded_at DESC) AS rn FROM collection_snapshot) s"
                " WHERE rn > %s)",
                (cutoff, dbmod.SNAPSHOTS_PER_FILE),
            ).rowcount
            result["environments"] = conn.execute(
                "DELETE FROM environment e WHERE last_used_at < %s AND NOT EXISTS "
                "(SELECT 1 FROM observation o WHERE o.env_id = e.id)",
                (cutoff,),
            ).rowcount
            result["sessions"] = conn.execute(
                "DELETE FROM session WHERE started_at < %s",
                (timestamp - dbmod.SESSION_RETENTION_DAYS * dbmod.DAY,),
            ).rowcount
            return result

        stats.update(self._write(small_tables))
        try:
            stats["interrupted_sessions"] = self.mark_stale_sessions()
        except DbError:
            pass
        return stats

    def checkpoint(self, mode="TRUNCATE"):
        raise DbError("unsupported", "PostgreSQL has no SQLite checkpoint")

    def integrity_check(self, dependencies=False):
        """["ok"], or the problems found: a service that does not answer, a read service
        without a compatible schema (an open already refuses a schema or identity the main
        and the read service do not share), and with dependencies, observations without
        all their dependencies: a scan of every dependency row, bounded by
        DEPENDENCY_SCAN_TIMEOUT instead of the open's timeout."""
        problems = self._service_problems()
        if dependencies:
            rows = self._read(dbmod.MISSING_DEPENDENCIES, bound=DEPENDENCY_SCAN_TIMEOUT)
            problems += [f"observation {row[0]} lacks dependencies" for row in rows]
        return problems or ["ok"]

    def _service_problems(self):
        problems = []
        if self._writer is None:
            problems.append(
                f"service {self.service}-write does not answer ({self._main_unreachable})"
            )
        reader = self._reader
        if reader is None:
            problems.append(
                f"service {self.service}-read does not answer ({self._reader_unreachable})"
            )
        elif reader.schema is None:
            problems.append(f"service {reader.service} has no testmon schema")
        else:
            try:
                self._check_schema(reader)
            except DbError as exc:
                problems.append(f"service {reader.service}: {exc}")
        return problems

    # ---------------------------------------------------------------- import

    def import_records(self, rows, replace=False, report=None):
        """Load the records rows(table) streams (testmon.db.EXPORT_TABLES, in that order)
        into this database, keeping every id; then move the id generators past them.

        One transaction on the main, all or nothing. A target that holds records is
        refused (DbError "not_empty") unless replace, which empties it, its sessions and
        counters too, in the same transaction. Keys, foreign keys and indexes are dropped
        for the load and rebuilt in bulk before the commit, so the result is checked as
        fully as an insert would check it. Each (project, name, python_version) group of
        environments is collapsed to its newest (_collapse_environments): installed
        packages are no longer part of the identity. report(phase, rows or None, seconds)
        is called after each table and after the rebuild. Returns {table: rows loaded}.
        """
        report = report or (lambda *args: None)
        conn = self._writer_conn()
        counts = {}
        try:
            with conn.transaction():
                for setting in (
                    "statement_timeout = 0",
                    "synchronous_commit = on",
                    f"maintenance_work_mem = '{IMPORT_MAINTENANCE_WORK_MEM}'",
                ):
                    conn.execute(f"SET LOCAL {setting}")
                conn.execute(f"LOCK TABLE {', '.join(TABLES)} IN ACCESS EXCLUSIVE MODE")
                held = [
                    table
                    for table in TABLES
                    if conn.execute(
                        f"SELECT EXISTS (SELECT 1 FROM {table})"
                    ).fetchone()[0]
                ]
                if held and not replace:
                    raise DbError(
                        "not_empty",
                        f"{self.location.path} already holds records (in "
                        f"{', '.join(held)}); import with --replace to replace them",
                    )
                # empty (or emptied): COPY ... FREEZE needs the truncation in this transaction
                conn.execute(f"TRUNCATE {', '.join(TABLES)} RESTART IDENTITY")
                if replace:
                    conn.execute(
                        "DELETE FROM metadata WHERE key <> ALL(%s)",
                        (list(DATABASE_METADATA),),
                    )
                restore = self._drop_keys(conn)
                for table, columns in dbmod.EXPORT_TABLES:
                    start = time.monotonic()
                    loaded = 0
                    with conn.cursor().copy(
                        f"COPY {table} ({', '.join(columns)}) FROM STDIN (FREEZE)"
                    ) as copy:
                        for row in rows(table):
                            copy.write_row(row)
                            loaded += 1
                    counts[table] = loaded
                    report(table, loaded, time.monotonic() - start)
                    dbmod._fault(f"import_{table}", psycopg.OperationalError)  # pylint: disable=protected-access
                self._collapse_environments(conn)
                start = time.monotonic()
                for statement in restore:
                    conn.execute(statement)
                for table in IDENTITY_TABLES:
                    conn.execute(
                        f"SELECT setval(pg_get_serial_sequence('{SCHEMA}.{table}', 'id'), "
                        f"coalesce((SELECT max(id) FROM {table}), 0) + 1, false)"
                    )
                conn.execute(f"ANALYZE {', '.join(TABLES)}")
                report("keys, indexes and statistics", None, time.monotonic() - start)
        except psycopg.Error as exc:
            raise classify(exc) from exc
        self._wrote = True
        return counts

    @staticmethod
    def _collapse_environments(conn):
        """Installed packages are not part of an environment's identity: the newest (highest
        id) environment of each (project, name, python_version) becomes its "" environment,
        records included. An older one that held "" is renamed "(superseded <id>)", so the
        keys stay unique; the older ones age out through gc."""
        conn.execute(
            "UPDATE environment e SET system_packages = '(superseded ' || e.id || ')' "
            "WHERE e.system_packages = '' AND EXISTS (SELECT 1 FROM environment n "
            "WHERE n.project = e.project AND n.name = e.name "
            "AND n.python_version = e.python_version AND n.id > e.id)"
        )
        conn.execute(
            "UPDATE environment e SET system_packages = '' "
            "WHERE e.system_packages <> '' AND NOT EXISTS (SELECT 1 FROM environment n "
            "WHERE n.project = e.project AND n.name = e.name "
            "AND n.python_version = e.python_version AND n.id > e.id)"
        )

    @staticmethod
    def _drop_keys(conn):
        """Drop the record tables' keys, foreign keys and other indexes; returns the
        statements that rebuild them as they were (indexes, then keys, then foreign keys)."""
        tables = list(TABLES)
        constraints = conn.execute(
            "SELECT t.relname, c.conname, c.contype, pg_get_constraintdef(c.oid) "
            "FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid "
            "JOIN pg_namespace n ON n.oid = t.relnamespace "
            "WHERE n.nspname = %s AND t.relname = ANY(%s) AND c.contype IN ('p', 'u', 'f')",
            (SCHEMA, tables),
        ).fetchall()
        indexes = conn.execute(
            "SELECT i.relname, pg_get_indexdef(i.oid) FROM pg_index x "
            "JOIN pg_class i ON i.oid = x.indexrelid JOIN pg_class t ON t.oid = x.indrelid "
            "JOIN pg_namespace n ON n.oid = t.relnamespace "
            "WHERE n.nspname = %s AND t.relname = ANY(%s) AND NOT EXISTS ("
            " SELECT 1 FROM pg_constraint c WHERE c.conindid = x.indexrelid)",
            (SCHEMA, tables),
        ).fetchall()
        foreign = [row for row in constraints if row[2] == "f"]
        keys = [row for row in constraints if row[2] != "f"]
        for table, name, _, _ in foreign + keys:
            conn.execute(f'ALTER TABLE {SCHEMA}.{table} DROP CONSTRAINT "{name}"')
        for name, _ in indexes:
            conn.execute(f'DROP INDEX {SCHEMA}."{name}"')
        return [definition for _, definition in indexes] + [
            f'ALTER TABLE {SCHEMA}.{table} ADD CONSTRAINT "{name}" {definition}'
            for table, name, _, definition in keys + foreign
        ]

    def backup(self, dest_path):
        raise DbError("unsupported", "back up a PostgreSQL database with pg_dump")

    def restore_from(self, src_path):
        raise DbError("unsupported", "restore a PostgreSQL database with pg_restore")

    def table_counts(self):
        rows = self._read(
            " UNION ALL ".join(
                f"SELECT '{table}', count(*) FROM {table}" for table in TABLES
            )
        )
        return {row[0]: row[1] for row in rows}
