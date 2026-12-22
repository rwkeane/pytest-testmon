"""Disposable PostgreSQL servers for the PostgreSQL tests: a main and a streaming hot standby.

    python tests/postgres/servers.py start [--dir DIR] [--name NAME] [--main-port P]
                                           [--standby-port P] [--service-file PATH]
    python tests/postgres/servers.py stop  [--dir DIR] [--name NAME] [--keep-data]
    python tests/postgres/servers.py status [--name NAME]

`start` runs two containers of the official `postgres` image (pinned by digest) as the
calling user, on the host network, listening on 127.0.0.1 only: NAME-main and NAME-standby
(cloned from the main with pg_basebackup, then replaying it with hot_standby_feedback on).
Their data lives under DIR. It writes a libpq service file (mode 0600, default
DIR/pg_service.conf) with two superuser entries the tests read, `testmon-test-main` and
`testmon-test-standby`; point PGSERVICEFILE at it to run the PostgreSQL tests:

    PGSERVICEFILE=DIR/pg_service.conf uv run tox -e postgres-py311

`stop` removes both containers and, unless --keep-data, their data. Nothing here is used
by testmon itself: the tests find these servers only through PGSERVICEFILE.
"""

import argparse
import os
import secrets
import shutil
import subprocess
import sys
import time

IMAGE = "postgres@sha256:5bf055c7e002b432aea71501b03b09c53097f68e4456a87529efb48637fae579"  # 18.7
DEFAULT_DIR = "/mnt/nvme2/cache/testmon-step3"
DEFAULT_NAME = "tmpg-step3"
ADMIN = "tmadmin"
PGDATA = "/var/lib/postgresql/data/pgdata"

COMMON_SETTINGS = (
    "listen_addresses=127.0.0.1",
    "hot_standby_feedback=on",
    # a read that conflicts with replay is cancelled after 1 s (the default is 30 s)
    "max_standby_streaming_delay=1s",
    "synchronous_commit=off",
    "max_connections=200",
    "fsync=off",  # disposable test data
)


def docker(*args, check=True, capture=True):
    result = subprocess.run(
        ["docker", *args], capture_output=capture, text=True, check=False
    )
    if check and result.returncode:
        raise SystemExit(
            f"docker {' '.join(args[:3])} ... failed:\n{result.stdout}{result.stderr}"
        )
    return result


def user():
    return f"{os.getuid()}:{os.getgid()}"


def wait_ready(container, port, timeout=90):
    deadline = time.time() + timeout
    while time.time() < deadline:
        result = docker(
            "exec",
            container,
            "pg_isready",
            "-U",
            ADMIN,
            "-d",
            "postgres",
            "-h",
            "127.0.0.1",
            "-p",
            str(port),
            check=False,
        )
        if result.returncode == 0:
            return
        time.sleep(0.5)
    logs = docker("logs", "--tail", "40", container, check=False)
    raise SystemExit(f"{container} not ready:\n{logs.stdout}{logs.stderr}")


def run_server(container, data_dir, port, extra_env=()):
    args = [
        "run",
        "-d",
        "--name",
        container,
        "--network",
        "host",
        "--user",
        user(),
        "-v",
        f"{data_dir}:/var/lib/postgresql/data",
        "-e",
        f"PGDATA={PGDATA}",
    ]
    for item in extra_env:
        args += ["-e", item]
    args += [IMAGE, "postgres", "-c", f"port={port}"]
    for setting in COMMON_SETTINGS:
        args += ["-c", setting]
    docker(*args)


def write_service_file(path, main_port, standby_port, password):
    entries = []
    for name, port in (
        ("testmon-test-main", main_port),
        ("testmon-test-standby", standby_port),
    ):
        entries.append(
            f"[{name}]\nhost=127.0.0.1\nport={port}\nuser={ADMIN}\npassword={password}\n"
            "dbname=postgres\nsslmode=disable\ngssencmode=disable\nconnect_timeout=3\n"
        )
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write("\n".join(entries))
    os.chmod(path, 0o600)


def start(args):
    base = os.path.abspath(args.dir)
    main_dir = os.path.join(base, "main")
    standby_dir = os.path.join(base, "standby")
    main, standby = f"{args.name}-main", f"{args.name}-standby"
    for container in (main, standby):
        if docker("inspect", container, check=False).returncode == 0:
            raise SystemExit(f"{container} exists; run `stop` first")
    for directory in (main_dir, standby_dir):
        if os.path.exists(directory) and os.listdir(directory):
            raise SystemExit(f"{directory} is not empty; run `stop` first")
        os.makedirs(directory, mode=0o700, exist_ok=True)
    password = secrets.token_hex(16)
    run_server(
        main,
        main_dir,
        args.main_port,
        (f"POSTGRES_USER={ADMIN}", f"POSTGRES_PASSWORD={password}"),
    )
    wait_ready(main, args.main_port)
    # passwords over TCP (the image trusts 127.0.0.1), so refused credentials can be tested;
    # the standby inherits the file through pg_basebackup
    docker(
        "exec",
        main,
        "bash",
        "-c",
        f"printf '%s\\n' 'local all all trust' "
        f"'host replication all 127.0.0.1/32 scram-sha-256' "
        f"'host all all 127.0.0.1/32 scram-sha-256' > {PGDATA}/pg_hba.conf && "
        f"psql -U {ADMIN} -d postgres -p {args.main_port} -c 'SELECT pg_reload_conf()'",
    )
    conninfo = (
        f"host=127.0.0.1 port={args.main_port} user={ADMIN} password={password} "
        "sslmode=disable"
    )
    docker(
        "run",
        "--rm",
        "--network",
        "host",
        "--user",
        user(),
        "-v",
        f"{standby_dir}:/var/lib/postgresql/data",
        IMAGE,
        "bash",
        "-c",
        f"mkdir -m 0700 {PGDATA} && pg_basebackup -d '{conninfo}' -D {PGDATA} "
        f"-R -X stream -C -S {args.name.replace('-', '_')}_slot",
    )
    run_server(standby, standby_dir, args.standby_port)
    wait_ready(standby, args.standby_port)
    service_file = args.service_file or os.path.join(base, "pg_service.conf")
    write_service_file(service_file, args.main_port, args.standby_port, password)
    print(f"main {main} on 127.0.0.1:{args.main_port}")
    print(f"standby {standby} on 127.0.0.1:{args.standby_port}")
    print(f"PGSERVICEFILE={service_file}")


def stop(args):
    for container in (f"{args.name}-standby", f"{args.name}-main"):
        docker("rm", "-f", container, check=False)
    if not args.keep_data:
        base = os.path.abspath(args.dir)
        for sub in ("main", "standby"):
            shutil.rmtree(os.path.join(base, sub), ignore_errors=True)
        try:
            os.remove(os.path.join(base, "pg_service.conf"))
        except FileNotFoundError:
            pass
    print("stopped")


def status(args):
    for container in (f"{args.name}-main", f"{args.name}-standby"):
        result = docker("inspect", "-f", "{{.State.Status}}", container, check=False)
        print(container, (result.stdout or "absent").strip())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("start", "stop", "status"):
        command = sub.add_parser(name)
        command.add_argument("--dir", default=DEFAULT_DIR)
        command.add_argument("--name", default=DEFAULT_NAME)
        if name == "start":
            command.add_argument("--main-port", type=int, default=5452)
            command.add_argument("--standby-port", type=int, default=5453)
            command.add_argument("--service-file", default=None)
        if name == "stop":
            command.add_argument("--keep-data", action="store_true")
    args = parser.parse_args(argv)
    {"start": start, "stop": stop, "status": status}[args.command](args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
