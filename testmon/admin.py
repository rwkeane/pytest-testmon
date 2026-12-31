"""testmon-admin: inspect and maintain a testmon database outside pytest.

    testmon-admin [--db PATH | --db pg-service:NAME | --rootdir DIR] [--json] COMMAND

    init                       create the shared database (once per machine; for
                               PostgreSQL, the schema and identity on the main)
    stats                      row counts, file sizes (SQLite), sessions
    check [--dependencies]     SQLite: PRAGMA integrity_check; PostgreSQL: both services
                               answer, the schema is compatible, the identities agree;
                               --dependencies also finds observations without all their
                               dependencies, a scan of every dependency row (minutes on a
                               large database) (exit 1 when not ok)
    gc [--aggressive] [--retention-days N] [--max-versions N]
    checkpoint                 WAL checkpoint (TRUNCATE)                    SQLite only
    backup DEST                consistent online copy (safe while tests run) SQLite only
    restore SRC [--force]      replace the database content with SRC         SQLite only
    explain NODEID [--env NAME]
                               every observation of a test and, against the source in
                               --rootdir, which dependency makes it (in)valid
    migrate                    apply pending schema migrations
    import-sqlite SRC [--replace]
                               PostgreSQL only: load the records of the SQLite database
                               SRC (read-only; this fork's, at the current schema),
                               keeping every id, all or nothing. A target holding records
                               is refused unless --replace, which empties it first.
                               Run --replace only while no test run uses the database: a
                               running session could file its results under the wrong
                               environment or test. Sessions and counters are not copied.

On PostgreSQL, back up and restore with pg_dump and pg_restore; the file commands refuse
a pg-service: locator before touching any file.

Without --db the database is found like pytest finds it: TESTMON_SHARED_DB, then the
testmon_shared_db option in --rootdir's pytest config, then TESTMON_DATAFILE / .testmondata.
"""

import argparse
import json
import os
import shutil
import sys
import tempfile
import time

from testmon import db as dbmod
from testmon import selection
from testmon.config import (
    PG_SERVICE_PREFIX,
    DbLocation,
    parse_locator,
    read_project_ini,
    resolve_db_location,
)
from testmon.process_code import blob_to_checksums
from testmon.testmon_core import SourceTree


def resolve(args):
    """The database named by --db (a path or pg-service:NAME), else as pytest finds it.

    Raises ValueError for a malformed locator (main() reports it as a usage error).
    """
    rootdir = os.path.abspath(args.rootdir)
    if args.db:
        service = parse_locator(args.db)  # the tag is read before any path expansion
        if service is not None:
            return DbLocation(PG_SERVICE_PREFIX + service, True, "cli", service)
        return DbLocation(os.path.abspath(os.path.expanduser(args.db)), True, "cli")
    ini = read_project_ini(rootdir)
    return resolve_db_location(rootdir, ini_value=ini.get("testmon_shared_db"))


def open_db(args):
    location = resolve(args)
    if location.service is None and not os.path.exists(location.path):
        raise SystemExit(f"testmon-admin: no database at {location.path}")
    return dbmod.open_database(location)


def refuse_service(args, command):
    """The location of a command that works on a SQLite file; a PostgreSQL location is
    refused before any file is touched (exit 2)."""
    location = resolve(args)
    if location.service is not None:
        print(
            f"testmon-admin: {command} works on a SQLite file, and {location.path} is a "
            "PostgreSQL database: back it up with pg_dump and restore it with pg_restore",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return location


def open_file_readonly(path):
    """A database file named on the command line (backup, restore), read-only."""
    return dbmod.open_database(DbLocation(path, False, "cli"), readonly=True)


def emit(args, data, text=None):
    if args.json:
        print(json.dumps(data, indent=1, sort_keys=True, default=str))
    else:
        print(text if text is not None else json.dumps(data, indent=1, default=str))


def cmd_init(args):
    location = resolve(args)
    if location.service is not None:
        return init_postgres(args, location)
    path = location.path
    existed = os.path.exists(path) and os.path.getsize(path) > 0
    with dbmod.open_database(location, create=True) as database:
        version = database.schema_version()
    state = "already existed" if existed else "created"
    emit(
        args,
        {"path": path, "created": not existed, "schema_version": version},
        f"{path}: {state} (schema {version})",
    )
    return 0


def init_postgres(args, location):
    """Create the schema and the database's identity on the main (repeatable)."""
    with dbmod.open_database(location, create=True) as database:
        info = database.routing_info()
        version = database.schema_version()
    created = bool(database.file_created)
    state = "created" if created else "already existed"
    emit(
        args,
        {
            "path": location.path,
            "created": created,
            "schema_version": version,
            "identity": info["identity"],
        },
        f"{location.path}: {state} (schema {version}, identity {info['identity']})",
    )
    return 0


def cmd_stats(args):
    location = resolve(args)
    with open_db(args) as database:
        counts = database.table_counts()
        sizes = {}
        if location.service is None:  # file sizes: SQLite's own
            sizes = {
                suffix or "db": os.path.getsize(location.path + suffix)
                for suffix in ("", "-wal", "-shm")
                if os.path.exists(location.path + suffix)
            }
        sessions = database.session_counts()
        data = {
            "path": location.path,
            "schema_version": database.schema_version(),
            "counts": counts,
            "bytes": sizes,
            "sessions": sessions,
        }
    lines = [f"{data['path']} (schema {data['schema_version']})"]
    lines += [f"  {table}: {count}" for table, count in counts.items()]
    lines += [f"  size {name}: {size} bytes" for name, size in sizes.items()]
    emit(args, data, "\n".join(lines))
    return 0


def cmd_check(args):
    try:
        with open_db(args) as database:
            result = database.integrity_check(dependencies=args.dependencies)
    except dbmod.DbError as exc:
        emit(args, {"ok": False, "error": str(exc)}, f"not ok: {exc}")
        return 1
    ok = result == ["ok"]
    emit(args, {"ok": ok, "integrity_check": result}, "ok" if ok else "\n".join(result))
    return 0 if ok else 1


def cmd_gc(args):
    location = resolve(args)
    with open_db(args) as database:
        stats = database.gc(
            retention_days=args.retention_days,
            max_versions=args.max_versions,
            aggressive=args.aggressive,
            memo_retention_days=args.memo_retention_days,
        )
        if location.service is None:  # a WAL checkpoint is SQLite's own
            database.checkpoint("TRUNCATE")
    emit(args, stats, "\n".join(f"{key}: {value}" for key, value in stats.items()))
    return 0


def cmd_checkpoint(args):
    refuse_service(args, "checkpoint")
    with open_db(args) as database:
        busy, log, checkpointed = database.checkpoint("TRUNCATE")
    emit(
        args,
        {"busy": busy, "log_frames": log, "checkpointed": checkpointed},
        f"busy={busy} log={log} checkpointed={checkpointed}",
    )
    return 0 if not busy else 1


def cmd_backup(args):
    refuse_service(args, "backup")
    with open_db(args) as database:
        database.backup(args.dest)
    with open_file_readonly(args.dest) as copy:
        result = copy.integrity_check()
    ok = result == ["ok"]
    emit(
        args,
        {"dest": args.dest, "ok": ok},
        f"backup written to {args.dest}: {result[0]}",
    )
    return 0 if ok else 1


def cmd_restore(args):
    path = refuse_service(args, "restore").path
    with open_file_readonly(args.src) as source:
        if source.integrity_check() != ["ok"]:
            raise SystemExit(f"testmon-admin: {args.src} fails integrity_check")
    try:
        dbmod.restore_file(path, args.src)
    except dbmod.DbError as exc:
        if not args.force:
            raise SystemExit(
                f"testmon-admin: cannot restore into {path} ({exc.detail}); stop every pytest "
                "process using it and re-run with --force to replace the file"
            ) from exc
        directory = os.path.dirname(os.path.abspath(path))
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".testmon-restore-")
        os.close(fd)
        shutil.copyfile(args.src, tmp)
        os.chmod(tmp, 0o600)
        for suffix in ("-wal", "-shm"):
            if os.path.exists(path + suffix):
                os.remove(path + suffix)
        os.replace(tmp, path)
    emit(args, {"restored": path, "from": args.src}, f"restored {path} from {args.src}")
    return 0


def explain(database, nodeid, rootdir, env_name=None):
    """Every observation of nodeid, each dependency checked against the source in rootdir."""
    tree = SourceTree(rootdir)
    env_ids = None
    if env_name is not None:
        env_ids = database.environment_ids(env_name)
    observations = []
    for row in database.observations_of(nodeid):
        if env_ids is not None and row["env_id"] not in env_ids:
            continue
        deps = []
        valid = True
        for dep in database.observation_deps(row["id"]):
            module = tree.get_file(dep["filename"])
            if module is None:
                status = selection.MISSING
            elif selection.fingerprint_matches(module, dep["checksums"]):
                status = "valid"
            else:
                status = selection.MISMATCH
            valid = valid and status == "valid"
            deps.append(
                {
                    "filename": dep["filename"],
                    "status": status,
                    "blocks": len(blob_to_checksums(dep["checksums"])),
                }
            )
        observations.append(
            {
                "id": row["id"],
                "env_id": row["env_id"],
                "env_name": row["env_name"],
                "failed": bool(row["failed"]),
                "superseded": bool(row["superseded"]),
                "valid": valid and len(deps) == row["dep_count"],
                "last_seen_at": row["last_seen_at"],
                "deps": deps,
            }
        )
    by_env = {}
    for obs in observations:
        by_env.setdefault(obs["env_id"], []).append(obs)
    decisions = {}
    for env_id, rows in by_env.items():
        obs_rows = [
            selection.ObservationRow(
                o["id"], nodeid, o["failed"], None, o["superseded"], o["last_seen_at"]
            )
            for o in rows
        ]
        decision = selection.decide(
            nodeid, obs_rows, {o["id"] for o in rows if o["valid"]}, None
        )
        decisions[env_id] = {"deselect": decision.deselect, **decision.as_dict()}
    return {"test": nodeid, "observations": observations, "decisions": decisions}


def cmd_explain(args):
    with open_db(args) as database:
        data = explain(database, args.nodeid, os.path.abspath(args.rootdir), args.env)
    lines = [f"{data['test']}: {len(data['observations'])} observation(s)"]
    for env_id, decision in data["decisions"].items():
        verdict = "deselect" if decision["deselect"] else "run"
        lines.append(f"  env {env_id}: {verdict} ({decision['reason']})")
    for obs in data["observations"]:
        state = "valid" if obs["valid"] else "invalid"
        flags = (" failed" if obs["failed"] else "") + (
            " superseded" if obs["superseded"] else ""
        )
        lines.append(f"  observation {obs['id']} env {obs['env_name']}: {state}{flags}")
        for dep in obs["deps"]:
            lines.append(f"      {dep['status']:9} {dep['filename']}")
    emit(args, data, "\n".join(lines))
    return 0 if data["observations"] else 1


def cmd_migrate(args):
    with open_db(args) as database:
        applied = database.migrate()
    emit(args, {"applied": applied}, f"applied migrations: {applied or 'none'}")
    return 0


REPLACE_WARNING = (
    "testmon-admin: --replace empties {target} and loads {source} in its place. Run it "
    "only while no test run uses {target}: a running session could file its results "
    "under the wrong environment or test."
)


def cmd_import_sqlite(args):
    location = resolve(args)
    if location.service is None:
        print(
            "testmon-admin: import-sqlite loads a PostgreSQL database (--db "
            "pg-service:NAME); copy a SQLite file with backup and restore",
            file=sys.stderr,
        )
        return 2
    if args.replace:
        print(
            REPLACE_WARNING.format(target=location.path, source=args.src),
            file=sys.stderr,
            flush=True,
        )
    start = time.monotonic()

    def progress(phase, rows, seconds):
        shown = "rebuilt" if rows is None else f"{rows} rows"
        print(f"  {phase}: {shown} in {seconds:.1f} s", file=sys.stderr, flush=True)

    # the source is opened read-only and checked before the target is touched
    with open_file_readonly(args.src) as source, source.export_records() as rows:
        with dbmod.open_database(location) as target:
            counts = target.import_records(rows, replace=args.replace, report=progress)
    seconds = time.monotonic() - start
    data = {
        "source": args.src,
        "target": location.path,
        "replaced": bool(args.replace),
        "rows": counts,
        "seconds": round(seconds, 3),
    }
    lines = [f"imported {args.src} into {location.path} in {seconds:.1f} s"]
    lines += [f"  {table}: {count} rows" for table, count in counts.items()]
    emit(args, data, "\n".join(lines))
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog="testmon-admin", description=__doc__.split("\n")[0]
    )
    parser.add_argument("--db", help="database path, or pg-service:NAME")
    parser.add_argument("--rootdir", default=".", help="project/checkout directory")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init").set_defaults(func=cmd_init)
    sub.add_parser("stats").set_defaults(func=cmd_stats)
    check_parser = sub.add_parser("check")
    check_parser.add_argument(
        "--dependencies",
        action="store_true",
        help="also find observations without all their dependencies (scans every row)",
    )
    check_parser.set_defaults(func=cmd_check)
    gc_parser = sub.add_parser("gc")
    gc_parser.add_argument("--aggressive", action="store_true")
    gc_parser.add_argument(
        "--retention-days", type=float, default=dbmod.DEFAULT_RETENTION_DAYS
    )
    gc_parser.add_argument(
        "--max-versions",
        type=int,
        default=dbmod.DEFAULT_MAX_VERSIONS,
        help="observations kept per test and environment (default: every one)",
    )
    gc_parser.add_argument(
        "--memo-retention-days", type=float, default=dbmod.DEFAULT_MEMO_RETENTION_DAYS
    )
    gc_parser.set_defaults(func=cmd_gc)
    sub.add_parser("checkpoint").set_defaults(func=cmd_checkpoint)
    backup = sub.add_parser("backup")
    backup.add_argument("dest")
    backup.set_defaults(func=cmd_backup)
    restore = sub.add_parser("restore")
    restore.add_argument("src")
    restore.add_argument("--force", action="store_true")
    restore.set_defaults(func=cmd_restore)
    explain_parser = sub.add_parser("explain")
    explain_parser.add_argument("nodeid")
    explain_parser.add_argument("--env", default=None)
    explain_parser.set_defaults(func=cmd_explain)
    sub.add_parser("migrate").set_defaults(func=cmd_migrate)
    import_parser = sub.add_parser("import-sqlite")
    import_parser.add_argument("src")
    import_parser.add_argument("--replace", action="store_true")
    import_parser.set_defaults(func=cmd_import_sqlite)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.db:
        try:
            parse_locator(args.db)
        except ValueError as exc:
            parser.error(str(exc))  # usage error: exit status 2
    try:
        return args.func(args)
    except dbmod.DbError as exc:
        print(f"testmon-admin: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
