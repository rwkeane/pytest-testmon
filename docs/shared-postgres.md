# A testmon database on PostgreSQL, shared by several machines

[docs/shared-db.md](shared-db.md) describes the shared database: how selection works, the
settings, the report and the admin commands. All of that holds here too. This page covers
the second backend: one PostgreSQL database on a main server, with a read-only streaming
copy (a hot standby) on each machine that has one.

- A run reads from its machine's copy and writes to the main.
- A write that cannot reach the main is dropped. testmon queues nothing and merges nothing.
- While the main is down, a recent copy can still select tests. Below, "the copy selects
  alone" means this case, and it has a limit, stated under
  [The limit of a copy selecting alone](#the-limit-of-a-copy-selecting-alone).

SQLite remains the backend for every path location. The kind of location picks the backend.

## Install

```console
$ pip install "pytest-testmon[postgres] @ git+https://github.com/rwkeane/pytest-testmon@<commit>"
```

The `postgres` extra installs the driver (`psycopg`, `psycopg-binary`). Without the driver,
a PostgreSQL location stops the run with `driver_missing`. Nothing outside `testmon/pg.py`
imports the driver, so a SQLite location never needs it.

## The locator

```python
# conftest.py (rootdir)
@pytest.hookimpl(optionalhook=True)
def pytest_testmon_settings(config):
    return {"shared_db": "pg-service:equicloud-testmon"}
```

`pg-service:NAME` names two libpq services:

- `NAME-write` is the main. It must accept writes.
- `NAME-read` is the local copy first, then the main as a second host.

The locator works in every place a shared path does: `--testmon-shared-db=`,
`TESTMON_SHARED_DB`, the conftest's `shared_db`, the ini `testmon_shared_db`, and
`testmon-admin --db`. The tag is read before any path expansion.

- `NAME` is letters, digits, `_`, `.` and `-`, starting with a letter or digit.
- A malformed locator is a usage error.
- An address such as `postgresql://...` is a usage error too. A locator holds no address
  and no credential; the service entries hold them.

## Settings

PostgreSQL adds one setting. Two existing settings gain a PostgreSQL meaning.

| conftest key | ini option | default | on PostgreSQL |
|---|---|---|---|
| `standby_max_age` | `testmon_standby_max_age` | 24 | Hours. While the main is unreachable, a copy may select only if its newest replayed commit is younger than this. With 0, no copy ever selects alone. |
| `db_timeout` | `testmon_db_timeout` | 30 | Seconds for each write transaction, enforced by the server's `statement_timeout` and by cutting the connection from the client. It also bounds the other reads outside selection, never below 5 s. Opened read-only (another tool's durations), it is one deadline for the whole open and every read. |
| `db_fallback` | `testmon_db_fallback` | `error` | Applies only to faults that pass with time: no server answers, no copy may select alone, or the selection failed. `error` stops before any test with exit 4. `run-all` runs every test and records nothing. A fault of configuration exits 4 whatever this setting says. |

Fixed bounds, which are not settings:

| Contact | Bound |
|---|---|
| Connecting | 3 s a host. testmon sets `connect_timeout=3` over the entry's own value. |
| A probe of a server, and each reconnection to the main | 5 s |
| Waiting for the copy to catch up | 5 s |
| A selection | 300 s, every attempt included |
| Retrying the main after it became unreachable during a run | at most once every 60 s |

A server is unreachable when it does not answer within its bound. It is also unreachable
when it answers with an error that passes with time: a refused or reset connection, too
many connections, starting up, shutting down.

## The client files

testmon reads the service file itself. It looks for an entry in this order, and the first
file that defines it wins:

1. `PGSERVICEFILE`, or `~/.pg_service.conf` when it is unset.
2. `$PGSYSCONFDIR/pg_service.conf`, if `PGSYSCONFDIR` is set. libpq's compiled-in
   system directory is not consulted.

testmon then passes the entry's keywords to libpq. A missing entry is a fault of
configuration (`config`), and so is a file that cannot be read or parsed.

An example, with documentation addresses:

```ini
# ~/.pg_service.conf (mode 0600)
[equicloud-testmon-write]
host=192.0.2.10
port=5442
dbname=testmon
user=testmon
keepalives=1
keepalives_idle=30
keepalives_interval=10
keepalives_count=3
options=-c testmon.identity=3f1c0d6e9b2a4c7d8e5f6a7b8c9d0e1f

[equicloud-testmon-read]
host=127.0.0.1,192.0.2.10
port=5442,5442
dbname=testmon
user=testmon
keepalives=1
keepalives_idle=30
keepalives_interval=10
keepalives_count=3
options=-c testmon.identity=3f1c0d6e9b2a4c7d8e5f6a7b8c9d0e1f
```

What each part does:

- **The read entry's hosts.** libpq tries them in order, the copy first and then the
  main. A machine without a copy lists only the main.
- **`options=-c testmon.identity=<identity>`.** This is the identity the entry expects of
  its database. `testmon-admin init` makes it and prints it, so the entries name it only
  after `init`. The `options` value may hold other options too. testmon appends its own to
  the entry's: the `testmon` schema on the search path and a statement timeout. A write
  connection also gets `synchronous_commit=off`; a read connection gets
  `default_transaction_read_only=on`.
- **What testmon fills in when the entry leaves them out:** `target_session_attrs=read-write`
  on the write entry, and `application_name=testmon` on both.
- **Passwords.** Keep them out of the service file and put them in `~/.pgpass`, one
  `host:port:database:user:password` line per host (here `127.0.0.1:5442:testmon:testmon:...`
  and `192.0.2.10:5442:testmon:testmon:...`). libpq ignores that file unless its mode is
  0600. `PGPASSFILE` names another file.
- **`PGSERVICEFILE`.** It swaps the whole set of entries. A second service file whose
  entries have the same names but point at another database, a rehearsal database for
  example, sends one run there without changing any configuration.

## What a run does

Only the controller, or the single process without xdist, connects. xdist workers take the
controller's selection and open no database, as on SQLite.

### Before any test

The run probes the main through the write service, then the read service.

**Faults of configuration** stop the run before any test with exit 4 and
`testmon: database unavailable (<reason>: <detail>)`, whatever `db_fallback` says:

| Fault | Reason |
|---|---|
| The entry is missing, or the file cannot be read or parsed | `config` |
| Credentials refused | `auth` |
| A role that cannot write the tables | `permission` |
| The write service reaches a standby | `read_only` |
| No `testmon` schema | `missing` |
| A schema that is not this fork's | `foreign_db` |
| A schema that is too new or cannot be migrated | `incompatible_schema` |
| The driver is not installed | `driver_missing` |
| The read and write services reach databases of different identity | `identity` |
| A server reports another identity than its entry expects | `identity` |

**Main reachable.** The run's writes go to the main.

- Reads go to the copy once it has replayed the main's current position. The run waits at
  most 5 s for that.
- Reads go to the main instead when:
  - the copy has not caught up within those 5 s;
  - the copy's replay is paused;
  - the read service did not answer, or reached the main itself;
  - the copy has no schema yet.
- The environment's row is looked up on the main, and created there if it is new.
- Once the run has written, its later reads go to the main while it is reachable. The
  copy may not yet hold what the run wrote.

**Main unreachable.** The run's writes are off for the whole run. The main is not retried:
the 60 s retry applies only to a main lost after the run opened the database. What happens
depends on the read service:

| What the read service reaches | What the run does |
|---|---|
| Nothing | `unreachable`; `db_fallback` decides. |
| A main (not a copy) | Selects from it, with writes off. |
| A copy whose entry names no expected identity | `no_reader`; `db_fallback` decides. |
| A copy of another identity than its entry expects | Fault of configuration, exit 4. |
| A copy, with `standby_max_age` set to 0 | `no_reader`; `db_fallback` decides. |
| A copy that holds WAL it has not replayed, whose replay is paused, or that has received nothing | `no_reader`; `db_fallback` decides. |
| A copy whose newest replayed commit is `standby_max_age` old or older, or whose age is unknown | `no_reader`; `db_fallback` decides. |
| A copy that passes every check above | The copy selects alone; the header gives its age. |
| A copy that selects alone but does not know the run's environment | No test is deselected and every requested test runs. Nothing is stored, and no environment is created. |

A copy's age is the time since its newest replayed commit, measured by the copy's clock
against the main's commit timestamp.

**Selection.** Selection reads one consistent snapshot: a `REPEATABLE READ READ ONLY`
transaction, with no temporary tables, so a hot standby can serve it.

- A standby may cancel a read that conflicts with replay. When a selection fails for a
  reason that passes with time, it is retried as a whole:
  1. once more on the same server, reconnecting if its connection broke;
  2. then on the main, if the first server was the copy and the main is reachable.
- A fault of configuration is not retried.
- An incomplete selection is never used. When every attempt fails, `db_fallback` decides.

### The limit of a copy selecting alone

A copy that selects alone knows only what it replayed. Suppose the main recorded a
failure in its last instants before it went down, or while this machine was cut off from
it. The copy does not hold that failure. A test it still shows as passing on the same code
is then deselected as passing. `standby_max_age` bounds how old the copy may be, not what
it missed. The header says when a copy selected alone. With `standby_max_age = 0` this
cannot happen, and a run fails or runs everything (`db_fallback`) whenever the main is
down.

### Once tests have started

- **Each write** is one transaction on the main. Deadlocks, serialization failures and
  key conflicts with a concurrent writer are retried, up to 5 attempts.
- **A write that fails for any other reason is dropped**, and the run goes on.
  - The first dropped batch prints one warning: `testmon: could not store dependency data
    (...); the records of the affected tests may not have been stored`.
  - The warning promises no rerun.
  - The report counts the dropped batches in `counts.dropped_batches`.
- **No database failure after tests start changes a test's outcome or the exit status.**
  That includes a failed reporting read.
- **After the main becomes unreachable** during a run, writes are not attempted for 60 s.
  After that, each write tries the main again, at most once every 60 s. Batches written
  after it answers are stored.
- **After a fault of configuration** in a write (credentials, permissions, schema,
  identity), the run's writes stay off to its end. The summary and the report name the
  reason. Any other error drops only its own batch.

### What the run says

The header lines are written only when pytest shows its header. They are hidden under `-q`
and `--no-header`. The summary line and the report are written in every case.

- **Header, while the main is unreachable:**
  `testmon: main database unreachable - <reads>; writes off: this run's records are not stored`.
  `<reads>` takes one of three forms:
  - `selecting from the local copy alone (its newest record is N h old; ...)`;
  - `the local copy does not know this environment: no test is deselected`;
  - `reads: main`.
- **Header, while writes are off for another reason:**
  `testmon: writes off (<reason>: <detail>): this run's records are not stored`.
- **Header, always:**
  `testmon: postgres pg-service:NAME database <identity>: reads from the local copy|main, writes to the main|off`.
- **Summary, at the end:**
  `testmon: stored N observation(s) in database <identity>`. It adds `; K batch(es) not
  stored` when writes were dropped, and `; writes off (<reason>)` when writes are off.
- **Report** (`--testmon-report`):
  - `db.routing` holds `locator`, `identity`, `reads`, `writes`, `writes_off_reason`,
    `main_reachable`, `selected_alone`, `standby_age` (seconds) and `unknown_environment`,
    as they stood at the end of the run;
  - `counts.observations_stored` and `counts.dropped_batches`.

## The staged client

The client can be staged: a directory that holds this testmon, its plugin metadata and the
driver, put first on `sys.path` through pytest's `pythonpath`. testmon treats a directory as
a stage when both hold:

- it holds the `testmon` package and an `equicloud-testmon-stage.json` at its root (the note `stage.sh` writes), a note of the form
  `{"python": "MAJOR.MINOR", ...}`;
- it is not one of the interpreter's own site directories.

**Environment identity.** An environment is its project, its name and its Python minor
version; neither the patch release nor installed packages are part of it
(`docs/shared-db.md`, "Environments", which says how the environments older clients kept
per patch release are folded into it). On PostgreSQL the fold moves at most `GC_CHUNK`
observations of each kind per transaction, and records the environment's use only once it
is done, so that a fold of any size stays within `db_timeout` and one interrupted is taken
up again by the next run that finds the environment unused for a day. A stage, the
driver and any other package therefore leave an environment, and its records, as they were.
A mismatch of installed packages between machines or runs is the user's to manage; CI's
full runs catch what it breaks.

**When the plugin stays inactive.** The plugin entry point registers no option and no hook
in two cases:

- `coverage` cannot be imported;
- the stage's note names another Python version than the interpreter's, or cannot be read.

`testmon.entry.INACTIVE_REASON` then holds the reason. It is `None` when the plugin is
active. pytest runs as without testmon, and a command line that passes `--testmon` fails
with pytest's "unrecognized arguments" error.

## Administration on PostgreSQL

`testmon-admin --db pg-service:NAME COMMAND`. `testmon-admin` reads no conftest. It runs
with the defaults: `db_timeout` 30 s and `standby_max_age` 24 h.

Every command but `init` and `import-sqlite` opens the database as a run does. It reads from
a caught-up copy or the main, and writes to the main. With the main unreachable, a read
command may run on a copy alone. A command that writes then fails, because writes are off.

A database error exits 2 with `testmon-admin: <reason>: <detail>`.

| Command | On PostgreSQL |
|---|---|
| `init` | Connects to the write service only and refuses a standby (`read_only`). Creates the `testmon` schema and a new random identity in one transaction. Repeating it is harmless: it reports `already existed` and checks the identity the write entry expects, if it names one. Prints `pg-service:NAME: created (schema N, identity <identity>)`. Put that identity in both entries. |
| `check` | Checks that both services answer, that the read service has a compatible schema, and that every observation has all its dependencies. A pair whose identities disagree fails at the open. Prints `ok`, else exits 1 with the problems or `not ok: <error>`. `--json` gives `{"ok", "integrity_check"}`, or `{"ok", "error"}`. |
| `stats` | Row counts per table, the schema version, sessions by status. There are no file sizes. |
| `gc [--aggressive] [--retention-days N] [--max-versions N]` | The same retention rules as SQLite, in short transactions on the main. Runs no checkpoint. |
| `explain NODEID [--env NAME]` | As on SQLite. |
| `migrate` | Applies pending migrations on the main, in one transaction. No PostgreSQL migration exists yet. |
| `checkpoint`, `backup DEST`, `restore SRC` | Refused with exit 2 before any file is touched. Use `pg_dump` and `pg_restore`. |
| `import-sqlite SRC [--replace]` | Loads a SQLite database. See the next section. |

### `import-sqlite`

```console
$ testmon-admin --db ~/.cache/testmon/project.sqlite backup /path/to/copy.sqlite
$ testmon-admin --db pg-service:NAME import-sqlite /path/to/copy.sqlite [--replace]
```

The command loads the records of a SQLite database of this fork into the PostgreSQL
database.

**What it copies.** Environments, fingerprints, observations and their dependencies, the
fingerprint memo, and the collection snapshots. It keeps every id, then moves each id
generator past the largest id it loaded. It does not copy sessions or the time-saved
counters.

**Environments keyed by packages.** A source written while installed packages were part of
an environment's identity holds one environment per package list. The import collapses each
(project, name, Python version) to its newest environment (the highest id): that one becomes
the environment runs use, records included. An older one that already had the new form is
renamed `(superseded <id>)` in its `system_packages`, so the keys stay unique. The others
are no longer used, and `gc` removes them once their observations pass `retention_days`.
Every other record is copied exactly. PostgreSQL adopts no environment keyed by packages at
run time: in a database that older clients filled directly, a client of this version
starts new environments for them (it folds only patch releases' environments).

**All or nothing.** The load is one transaction on the main. A failure leaves the target as
it was and exits 2.

**Its output.** As it goes, it prints rows and seconds per table to stderr. At the end it
prints the rows per table and the total time; `--json` gives `source`, `target`,
`replaced`, `rows` and `seconds`.

**The source.** It is opened read-only and never changed.

- A file that is not this fork's is refused, and so is one whose schema is older than this
  testmon's or newer and incompatible.
- A source in WAL mode, opened read-only, can still leave `-wal` and `-shm` files beside
  it. SQLite needs a writable directory to make them. Import a copy made with
  `testmon-admin backup` that sits in a writable directory.

**The target.**

- **The role.** Run the import as the role that owns the tables, the role `init` ran as.
  The import drops the keys and indexes and rebuilds them before its commit.
- **The main.** The import needs the main. With the main unreachable it fails before it
  loads anything.
- **No time bound.** The import runs with no statement timeout. It holds an exclusive lock
  on every record table until it commits. Runs that reach the database meanwhile wait on
  that lock up to their own bounds, and their writes are dropped at `db_timeout`.
- **A target that holds records** is refused (`not_empty`), unless `--replace` is given.
  `--replace` empties the target, its sessions and counters included, in the same
  transaction. It keeps the database's identity, so the client files still match.
- **`--replace` only while no test run uses the database.** The command prints this
  warning before it starts. Ids are reused, so a run in flight could file its results
  under the wrong environment or test. Nothing fences against this.

**What is lost at a switch.** An import is a baseline taken when its source was copied.

- **SQLite to PostgreSQL.** What SQLite records after the backup is not in PostgreSQL.
  Suppose a test passed before the baseline and has failed since on unchanged code. After
  the switch, PostgreSQL deselects it as passing until its code changes; the failure is
  unknown to it.
- **PostgreSQL to SQLite.** A switch back has the mirror limit: a failure recorded only in
  PostgreSQL is unknown to SQLite.
- **A later import.** A later `--replace` discards everything PostgreSQL recorded after
  the earlier import.

## Limits

- **One PostgreSQL major version on every server.** Physical streaming replication needs
  it.
- **Clocks kept in step.** A copy's age compares the copy's clock with the main's commit
  timestamps. Retention and last-use times come from each client's clock. A clock that is
  off by hours changes which copy may select alone and what `gc` keeps.
- **Not copied by an import:** sessions and the time-saved counters. Session rows record
  their host, and a stale session is judged only on its own host.
- **Writer commits are asynchronous** (`synchronous_commit=off`). A crash of the main can
  lose its last commits, which only means records to collect again. The import itself
  commits synchronously.
- **Lost records are accepted by design.** A dropped write, and a write while the main is
  down, are not stored. A test that fails in such a run keeps any earlier passing record
  for the same code. The run itself still fails.
- **`--replace` is not fenced** against running tests. See above.

## Durations for other tools

`testmon.db.open_database(location, readonly=True, timeout=T)` opens only the read service,
whatever its role. Its `newest_durations(names)` returns each named test's newest recorded
duration in any environment. `T` is one deadline for the connection, every host and every
read. A location from `testmon.config.resolve_db_location` works the same way on both
backends.

## Running the PostgreSQL tests

The tests find their servers only through `PGSERVICEFILE`.
`tests/postgres/servers.py` starts a disposable pair: a main and a streaming hot standby.

- They run in docker, from the official `postgres` image pinned by digest (18.7), as the
  calling user, on the host network, listening on 127.0.0.1.
- Their data goes under `--dir`.
- `start` writes a service file with two superuser entries, `testmon-test-main` and
  `testmon-test-standby`.

```console
$ python tests/postgres/servers.py start --dir /path/to/scratch [--name NAME] [--main-port 5452] [--standby-port 5453]
$ PGSERVICEFILE=/path/to/scratch/pg_service.conf uv run tox -e postgres-py311
$ python tests/postgres/servers.py stop --dir /path/to/scratch [--name NAME]
```

The `postgres-py311` environment runs two commands:

1. `tests/postgres`, without xdist. Some of its tests pause the standby's replay.
2. Every test parametrized or flavoured `postgres` elsewhere in `tests`, under `-n 4`.

Nothing is skipped silently:

- Without `PGSERVICEFILE`, `tests/postgres/test_postgres.py` is not collected and no
  PostgreSQL parametrization exists.
- The tox environment sets `TESTMON_REQUIRE_POSTGRES`, so it refuses to start without
  `PGSERVICEFILE`.

The CI workflow's `postgres` job does the same on GitHub's Ubuntu runners.
