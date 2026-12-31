"""The PostgreSQL backend: routing and failures (C3), records (C4), durations (C7).

The servers are the test pair named by PGSERVICEFILE (tests/postgres/servers.py); faults
come from relays inside these tests (tests/postgres/relay.py) and from SQL, never from
controlling a server. It is collected only when PGSERVICEFILE is set (tests/conftest.py),
and tox's postgres environment fails without it, so none of it is ever skipped. Run it
alone, not under xdist: some tests pause the shared standby's replay.
"""

import hashlib
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import sysconfig
import textwrap
import threading
import time
from pathlib import Path

import pytest

from testmon import common, pg, selection
from testmon import db as dbmod
from testmon.db import DbError
from tests.postgres import cluster as clustermod
from tests.postgres.relay import Relay
from tests.shared.helpers import (
    ALL_SAMPLE_TESTS,
    GitRepo,
    assert_ran,
    clean_env,
    run_pytest,
)
from tests.unit.dbhelpers import dep, observation, tree


PYTHON = sys.executable
ADD = {"tests/test_calc.py::test_add", "tests/test_calc.py::test_add_fixture"}
FLAKY = "tests/test_flaky.py::test_flaky"
FLAKY_FILE = {
    "tests/test_flaky.py": (
        "import os\n\n\ndef test_flaky():\n    assert os.environ.get('FAIL') != '1'\n"
    )
}
EVERY = ALL_SAMPLE_TESTS | {FLAKY}
UNAVAILABLE = "testmon: database unavailable"
UNREACHABLE_LINE = "testmon: main database unreachable"


@pytest.fixture
def cluster():
    return clustermod.cluster()


@pytest.fixture
def pgdb(cluster):
    return cluster.new_database()


@pytest.fixture
def relays():
    made = []

    def make(target, mode="forward"):
        relay = Relay(target["host"], target["port"], mode)
        made.append(relay)
        return relay

    yield make
    for relay in made:
        relay.close()


@pytest.fixture
def repo(tmp_path):
    repo = GitRepo.init(tmp_path / "repo")
    repo.write(FLAKY_FILE)
    repo.commit("flaky")
    return repo


@pytest.fixture(autouse=True)
def _replay_running(cluster):
    yield
    cluster.resume_replay()


def run(repo, test_db, *args, env=None, timeout=300):
    return run_pytest(repo.path, test_db.locator, *args, env=env, timeout=timeout)


def recorded(repo, test_db):
    """A first run that records every test; then the standby has replayed it."""
    first = run(repo, test_db)
    assert first.returncode == 0, first
    assert_ran(first, EVERY)
    test_db.wait_replayed()
    return first


def routing(result):
    return result.report["db"]["routing"]


def observation_rows(test_db):
    return test_db.sql("SELECT count(*) FROM observation")[0][0]


# ------------------------------------------------------------------------------------------
# C3 before any test
# ------------------------------------------------------------------------------------------


def test_reads_from_a_caught_up_standby_and_from_the_main_while_replay_is_paused(
    pgdb, cluster
):
    with pgdb.open() as storage:
        assert storage.routing_info()["reads"] == "standby"
    cluster.pause_replay()
    with pgdb.open() as storage:
        assert storage.routing_info()["reads"] == "main"
    cluster.resume_replay()
    pgdb.wait_replayed()
    with pgdb.open() as storage:
        assert storage.routing_info()["reads"] == "standby"


def test_a_silent_main_before_the_run(repo, pgdb, cluster, relays):
    recorded(repo, pgdb)
    before = observation_rows(pgdb)
    main = relays(cluster.main, "silent")
    pgdb.through(main=main)
    start = time.monotonic()
    second = run(repo, pgdb, "-v")  # the header too
    elapsed = time.monotonic() - start
    assert second.returncode == 0, second
    assert_ran(second, set())  # the copy selected alone
    info = routing(second)
    assert info["selected_alone"] and not info["main_reachable"]
    assert info["writes"] == "off" and info["reads"] == "standby"
    assert info["standby_age"] is not None
    assert UNREACHABLE_LINE in second.output
    # connecting: 3 s a host, for the write service and the read service's second host
    assert elapsed < 20, elapsed
    assert observation_rows(pgdb) == before


@pytest.mark.parametrize("code", ["53300", "57P03"])
def test_a_server_refusing_with_a_passing_error_degrades_to_the_other(
    repo, pgdb, cluster, relays, code
):
    recorded(repo, pgdb)
    if code == "53300":  # the main at its connection limit: the copy selects alone
        pgdb.through(main=relays(cluster.main, f"fatal:{code}"))
    else:  # the standby still starting up: the read service's next host, the main
        pgdb.through(standby=relays(cluster.standby, f"fatal:{code}"))
    second = run(repo, pgdb)
    assert second.returncode == 0, second
    assert_ran(second, set())
    info = routing(second)
    if code == "53300":
        assert info["reads"] == "standby" and not info["main_reachable"]
    else:
        assert info["reads"] == "main" and info["writes"] == "main"


def test_a_standby_holding_unreplayed_wal_does_not_select(repo, pgdb, cluster, relays):
    recorded(repo, pgdb)
    cluster.pause_replay()
    # a failure of the same test, on the same code, committed on the main only
    failing = run(repo, pgdb, "--testmon-noselect", env={"FAIL": "1"})
    assert failing.returncode == 1 and FLAKY in failing.failed(), failing
    pgdb.wait_received()
    pgdb.through(main=relays(cluster.main, "refuse"))
    stopped = run(repo, pgdb)
    assert stopped.returncode == 4 and UNAVAILABLE in stopped.output, stopped
    assert "no_reader" in stopped.output
    everything = run(repo, pgdb, "--testmon-db-fallback=run-all")
    assert FLAKY in everything.selected, everything
    assert everything.returncode == 0, everything


def test_a_standby_older_than_standby_max_age_does_not_select(
    repo, pgdb, cluster, relays
):
    recorded(repo, pgdb)
    pgdb.through(main=relays(cluster.main, "refuse"))
    time.sleep(2.5)
    too_old = run(repo, pgdb, "-o", "testmon_standby_max_age=0.0005")  # 1.8 s
    assert too_old.returncode == 4 and "no_reader" in too_old.output, too_old
    never = run(repo, pgdb, "-o", "testmon_standby_max_age=0")
    assert never.returncode == 4 and "no_reader" in never.output, never
    young_enough = run(repo, pgdb)  # 24 h
    assert young_enough.returncode == 0, young_enough
    assert_ran(young_enough, set())


def test_a_standby_of_an_unexpected_identity_does_not_select(
    repo, pgdb, cluster, relays
):
    recorded(repo, pgdb)
    pgdb.through(main=relays(cluster.main, "refuse"))
    pgdb.read["options"] = "-c testmon.identity=someone-else"
    pgdb.publish()
    wrong = run(repo, pgdb, "--testmon-db-fallback=run-all")
    assert wrong.returncode == 4 and "identity" in wrong.output, wrong
    del pgdb.read["options"]
    pgdb.publish(expect=False)  # the client files expect no identity
    unnamed = run(repo, pgdb)
    assert unnamed.returncode == 4 and "no_reader" in unnamed.output, unnamed
    everything = run(repo, pgdb, "--testmon-db-fallback=run-all")
    assert everything.returncode == 0, everything
    assert_ran(everything, EVERY)


def test_an_unknown_environment_with_the_main_cut(repo, pgdb, cluster, relays):
    recorded(repo, pgdb)
    before = observation_rows(pgdb)
    pgdb.through(main=relays(cluster.main, "refuse"))
    other = run(repo, pgdb, "--testmon-env=elsewhere")
    assert other.returncode == 0, other
    assert_ran(other, EVERY)
    assert routing(other)["unknown_environment"]
    assert other.report["counts"]["observations_stored"] == 0
    assert observation_rows(pgdb) == before
    names = [row[0] for row in pgdb.sql("SELECT name FROM environment")]
    assert names == ["default"]


def test_a_cancelled_standby_read_is_retried(pgdb, cluster):
    with pgdb.open() as storage:
        env_id, _ = storage.fetch_or_create_environment("default", "3.12")
        storage.record_observations(
            env_id, [observation("t", [dep("a.py", (1, 2), [0])])]
        )
    pgdb.wait_replayed()
    attempts = []
    with pgdb.open() as storage:
        assert storage.routing_info()["reads"] == "standby"

        def compute():
            attempts.append(time.monotonic())
            if len(attempts) == 1:
                with storage.selection_reads() as reads:
                    reads.observations(env_id)  # the snapshot now holds a lock
                    locker = threading.Thread(target=hold_exclusive_lock, args=(pgdb,))
                    locker.start()
                    time.sleep(3.5)
                    try:
                        reads.observations(env_id)
                    finally:
                        locker.join()
            return selection.compute_selection(storage, env_id, tree({"a.py": (1, 2)}))

        result = storage.run_selection(compute)
        assert len(attempts) == 2
        assert {n: d.deselect for n, d in result.decisions.items()} == {"t": True}


def hold_exclusive_lock(test_db):
    """A lock the standby must replay: committed at once, it reaches the standby, which
    cancels the reads that hold a conflicting lock past max_standby_streaming_delay (1 s,
    tests/postgres/servers.py); the readers wait 3.5 s."""
    conn = test_db.cluster.connect("main", test_db.name)
    try:
        with conn.transaction():
            conn.execute("LOCK TABLE testmon.observation IN ACCESS EXCLUSIVE MODE")
            time.sleep(0.3)
    finally:
        conn.close()


def test_a_replay_conflict_is_classified_transient(pgdb, cluster):
    with pgdb.open(readonly=True) as storage:
        with pytest.raises(DbError) as caught:
            with storage.selection_reads() as reads:
                reads.observations(1)
                locker = threading.Thread(target=hold_exclusive_lock, args=(pgdb,))
                locker.start()
                time.sleep(3.5)
                try:
                    reads.observations(1)
                finally:
                    locker.join()
    assert caught.value.reason_code in ("replay_conflict", "unreachable")
    assert caught.value.kind == dbmod.TRANSIENT


def stage_without_driver(tmp_path):
    hidden = tmp_path / "nodriver"
    (hidden / "psycopg").mkdir(parents=True)
    (hidden / "psycopg" / "__init__.py").write_text(
        "raise ImportError('psycopg hidden by the test')\n"
    )
    return str(hidden)


FAULTS = (
    "credentials",
    "read_only_role",
    "missing_schema",
    "incompatible_schema",
    "driver",
    "reader_of_another_database",
    "unexpected_identity",
    "write_service_on_the_standby",
    "no_server",
)


@pytest.mark.parametrize("fault", FAULTS)
def test_faults_of_configuration_exit_4(repo, cluster, relays, tmp_path, fault):
    test_db = cluster.new_database(init=fault != "missing_schema")
    env = None
    expected = {
        "credentials": "auth",
        "read_only_role": "permission",
        "missing_schema": "missing",
        "incompatible_schema": "incompatible_schema",
        "driver": "driver_missing",
        "reader_of_another_database": "identity",
        "unexpected_identity": "identity",
        "write_service_on_the_standby": "read_only",
        "no_server": "unreachable",
    }[fault]
    if fault == "credentials":
        test_db.write["password"] = "wrong"
    elif fault == "read_only_role":
        role = f"ro_{test_db.name}"
        test_db.sql(f"CREATE ROLE {role} LOGIN PASSWORD 'ro'")
        test_db.sql(f"GRANT USAGE ON SCHEMA testmon TO {role}")
        test_db.sql(f"GRANT SELECT ON ALL TABLES IN SCHEMA testmon TO {role}")
        test_db.write.update(user=role, password="ro")
    elif fault == "incompatible_schema":
        test_db.sql(
            "UPDATE metadata SET value = '5000' "
            "WHERE key IN ('schema_version', 'compat_version')"
        )
    elif fault == "driver":
        env = {"PYTHONPATH": stage_without_driver(tmp_path)}
    elif fault == "reader_of_another_database":
        other = cluster.new_database()
        test_db.read["dbname"] = other.name
        test_db.read["options"] = f"-c testmon.identity={other.identity}"
    elif fault == "unexpected_identity":
        test_db.write["options"] = "-c testmon.identity=not-this-one"
    elif fault == "write_service_on_the_standby":
        test_db.write.update(host=cluster.standby["host"], port=cluster.standby["port"])
    elif fault == "no_server":
        test_db.through(
            main=relays(cluster.main, "refuse"),
            standby=relays(cluster.standby, "refuse"),
        )
    test_db.publish()
    result = run(
        repo,
        test_db,
        "--testmon-db-fallback=run-all" if fault != "no_server" else "-q",
        env=env,
    )
    assert result.returncode == 4, result
    assert UNAVAILABLE in result.output and expected in result.output, result
    assert "passed" not in result.output.splitlines()[-1], result


# ------------------------------------------------------------------------------------------
# C3 once tests have started
# ------------------------------------------------------------------------------------------

SIGNAL_CONFTEST = """
    import os, time

    def _signal(name):
        directory = os.environ.get("SIGNAL_DIR")
        if not directory:
            return
        open(os.path.join(directory, name), "w").close()
        done = os.path.join(directory, name + ".done")
        deadline = time.time() + 60
        while not os.path.exists(done) and time.time() < deadline:
            time.sleep(0.01)

    def pytest_runtest_setup(item):
        if item.name == os.environ.get("SIGNAL_AT"):
            _signal("at")

    def pytest_sessionfinish(session):
        if os.environ.get("SIGNAL_AT") == "end":
            _signal("at")
"""


class Signals:
    """Run action when the pytest run under test reaches its signal point."""

    def __init__(self, directory, action):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.action = action
        self.fired = False
        self.stop = False
        self.thread = threading.Thread(target=self._watch, daemon=True)
        self.thread.start()

    def _watch(self):
        while not self.stop:
            if (self.directory / "at").exists() and not self.fired:
                self.fired = True
                self.action()
                (self.directory / "at.done").touch()
            time.sleep(0.01)

    def close(self):
        self.stop = True
        self.thread.join()


def many_repo(tmp_path, count=300, extra=None):
    files = {
        "conftest.py": textwrap.dedent(SIGNAL_CONFTEST),
        "pkg/__init__.py": "",
        "pkg/calc.py": "def add(a, b):\n    return a + b\n",
        "tests/__init__.py": "",
        "tests/test_many.py": (
            "import pytest\n\nfrom pkg.calc import add\n\n\n"
            f"@pytest.mark.parametrize('i', range({count}))\n"
            "def test_many(i):\n    assert add(i, 0) == i\n"
        ),
    }
    files.update(extra or {})
    return GitRepo.init(tmp_path / "many", files)


def test_a_main_cut_during_the_run_drops_batches_and_keeps_the_exit_status(
    tmp_path, pgdb, cluster, relays
):
    repo = many_repo(tmp_path)
    main = relays(cluster.main)
    pgdb.through(main=main)

    signals = Signals(tmp_path / "signals", lambda: setattr(main, "mode", "refuse"))
    try:
        start = time.monotonic()
        result = run(
            repo,
            pgdb,
            # past the first batch (testmon_core.TEST_BATCH_SIZE, 250 tests)
            env={"SIGNAL_DIR": str(signals.directory), "SIGNAL_AT": "test_many[260]"},
        )
        elapsed = time.monotonic() - start
    finally:
        signals.close()
    assert signals.fired
    assert result.returncode == 0, result
    counts = result.report["counts"]
    assert counts["dropped_batches"] >= 1
    assert 0 < counts["observations_stored"] < 300
    assert result.output.count("could not store dependency data") == 1, result
    assert "may not have been stored" in result.output
    assert elapsed < 60, (
        elapsed
    )  # refused: each write fails at once, retried every 60 s


def test_writes_return_after_the_main_comes_back(pgdb, cluster, relays, monkeypatch):
    monkeypatch.setattr(pg, "RECONNECT_COOLDOWN", 1.0)
    main = relays(cluster.main)
    pgdb.through(main=main)
    with pgdb.open(timeout=2) as storage:
        env_id, _ = storage.fetch_or_create_environment("default", "3.12")

        def batch(name):
            return [observation(name, [dep("a.py", (1, 2), [0])])]

        assert storage.record_observations(env_id, batch("before")) == 1
        for mode, bound in (("cut", 1.0), ("silent", 2.0 + 1.0)):
            main.mode = mode
            start = time.monotonic()
            with pytest.raises(DbError) as caught:
                storage.record_observations(env_id, batch(f"during-{mode}"))
            assert caught.value.reason_code == "unreachable"
            assert time.monotonic() - start < bound + 1.0  # the write's bound
            start = time.monotonic()
            with pytest.raises(DbError):  # within the cooldown: not even tried
                storage.record_observations(env_id, batch("cooling"))
            assert time.monotonic() - start < 0.5
            main.mode = "forward"
            time.sleep(1.1)
            assert storage.record_observations(env_id, batch(f"after-{mode}")) == 1
    names = {row[0] for row in pgdb.sql("SELECT test_name FROM observation")}
    assert names == {"before", "after-cut", "after-silent"}


def test_an_authorization_failure_turns_writes_off_with_its_reason(
    tmp_path, pgdb, cluster
):
    role = f"rw_{pgdb.name}"
    pgdb.sql(f"CREATE ROLE {role} LOGIN PASSWORD 'rw'")
    pgdb.sql(f"GRANT USAGE ON SCHEMA testmon TO {role}")
    pgdb.sql(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA testmon TO {role}"
    )
    pgdb.sql(f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA testmon TO {role}")
    pgdb.write.update(user=role, password="rw")
    pgdb.publish()
    repo = many_repo(
        tmp_path,
        extra={"tests/test_fail.py": "def test_zz_fail():\n    assert False\n"},
    )

    def revoke():
        pgdb.sql(f"REVOKE INSERT ON observation_dep FROM {role}")

    signals = Signals(tmp_path / "signals", revoke)
    try:
        result = run(
            repo,
            pgdb,
            "-v",
            env={"SIGNAL_DIR": str(signals.directory), "SIGNAL_AT": "test_many[260]"},
        )
    finally:
        signals.close()
    assert result.returncode == 1, result  # the tests' status: one failed
    info = routing(result)
    assert info["writes"] == "off" and info["main_reachable"]
    assert info["writes_off_reason"].startswith("permission")
    assert UNREACHABLE_LINE not in result.output
    assert "writes off (permission" in result.output
    assert result.report["counts"]["dropped_batches"] >= 1


@pytest.mark.parametrize("failing", [False, True])
def test_a_server_cut_after_the_last_test_keeps_the_exit_status(
    tmp_path, pgdb, cluster, relays, failing
):
    extra = (
        {"tests/test_fail.py": "def test_zz_fail():\n    assert False\n"}
        if failing
        else {}
    )
    repo = many_repo(tmp_path, count=5, extra=extra)
    main = relays(cluster.main)
    standby = relays(cluster.standby)
    pgdb.through(main=main, standby=standby)

    def cut():
        main.mode = "cut"
        standby.mode = "cut"

    signals = Signals(tmp_path / "signals", cut)
    try:
        result = run(
            repo,
            pgdb,
            "-vv",
            env={"SIGNAL_DIR": str(signals.directory), "SIGNAL_AT": "end"},
        )
    finally:
        signals.close()
    assert signals.fired
    assert result.returncode == (1 if failing else 0), result


# ------------------------------------------------------------------------------------------
# C4: long keys, concurrency, round trips; forks
# ------------------------------------------------------------------------------------------


def test_long_keys_are_stored_and_matched_exactly(backend, tmp_path):
    if backend == "postgres":
        test_db = clustermod.cluster().new_database()
        storage = test_db.open()
    else:
        from testmon.db import DB  # pylint: disable=import-outside-toplevel

        storage = DB(str(tmp_path / "db.sqlite"), shared=True, create=True)
    rng = random.Random(4)
    env_name = "".join(rng.choice("abcdefghij =,.") for _ in range(4000))
    env_name_b = (
        env_name[:3500] + ("x" if env_name[3500] != "x" else "y") + env_name[3501:]
    )
    name = "tests/test_long.py::test_" + "n" * 3000
    name_b = name[:-1] + "m"
    blob = bytes(rng.getrandbits(8) for _ in range(10000))
    blob_b = blob[:3500] + bytes([blob[3500] ^ 1]) + blob[3501:]
    try:
        env_a, _ = storage.fetch_or_create_environment(env_name, "3.12")
        env_b, _ = storage.fetch_or_create_environment(env_name_b, "3.12")
        assert env_a != env_b
        assert storage.fetch_or_create_environment(env_name, "3.12")[0] == env_a
        for env_id in (env_a, env_b):
            storage.record_observations(
                env_id,
                [
                    dbmod.ObservationInput(
                        name, (dbmod.DepInput("f.py", blob, None),), False, 1.0
                    ),
                    dbmod.ObservationInput(
                        name_b, (dbmod.DepInput("f.py", blob_b, None),), True, 2.0
                    ),
                ],
            )
        rows = storage.observations_of(name, env_a)
        assert len(rows) == 1 and rows[0]["test_name"] == name
        deps = storage.observation_deps(rows[0]["id"])
        assert [bytes(row[2]) for row in deps] == [blob]
        other = storage.observations_of(name_b, env_a)
        assert [bytes(row[2]) for row in storage.observation_deps(other[0]["id"])] == [
            blob_b
        ]
        assert storage.newest_durations([name, name_b]) == {name: 1.0, name_b: 2.0}
        assert storage.table_counts()["dep_fp"] == 2
    finally:
        storage.close()


CONCURRENT_WRITER = """
    import random, sys
    from testmon import db
    from testmon.config import location_for
    locator, seed = sys.argv[1], int(sys.argv[2])
    rng = random.Random(seed)
    storage = db.open_database(location_for(locator, "/", "cli"))
    env_id, _ = storage.fetch_or_create_environment("default", "3.12")
    stored = 0
    for batch in range(15):
        observations = []
        for test in range(20):
            files = rng.sample(range(30), 4)
            deps = tuple(
                db.DepInput(f"f{f}.py", bytes([f, f % 3]) * 8, None) for f in files
            )
            observations.append(
                db.ObservationInput(f"t{seed}_{batch}_{test}", deps, False, 0.1)
            )
        rng.shuffle(observations)
        stored += storage.record_observations(env_id, observations)
    storage.close()
    print(stored)
"""


def test_six_processes_writing_overlapping_fingerprints_lose_nothing(pgdb):
    procs = [
        subprocess.Popen(
            [PYTHON, "-c", textwrap.dedent(CONCURRENT_WRITER), pgdb.locator, str(seed)],
            env=clean_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for seed in range(6)
    ]
    for proc in procs:
        out, err = proc.communicate(timeout=300)
        assert proc.returncode == 0, err
        assert int(out) == 15 * 20
    assert observation_rows(pgdb) == 6 * 15 * 20
    broken = pgdb.sql(
        "SELECT o.id FROM observation o LEFT JOIN observation_dep od "
        "ON od.observation_id = o.id GROUP BY o.id HAVING count(od.fp_id) <> o.dep_count"
    )
    assert broken == []
    assert pgdb.sql("SELECT count(*) FROM dep_fp")[0][0] == 30


def test_a_batch_costs_the_same_round_trips_whatever_its_size(pgdb, cluster, relays):
    main = relays(cluster.main)
    pgdb.through(main=main)
    turns = {}
    with pgdb.open() as storage:
        env_id, _ = storage.fetch_or_create_environment("default", "3.12")
        for size in (25, 250):
            batch = [
                observation(
                    f"t{size}_{i}",
                    [
                        dep(f"m{i % 40}.py", (i, size), [0]),
                        dep("common.py", (size,), [0]),
                    ],
                    failed=bool(i % 7 == 0),
                )
                for i in range(size)
            ]
            main.reset_count()
            assert storage.record_observations(env_id, batch) == size
            turns[size] = main.turns
    assert turns[250] == turns[25], turns
    assert turns[25] <= 6, turns


FORKING_TESTS = """
    import gc, os

    import psycopg


    def test_forks():
        pid = os.fork()
        if pid == 0:
            # a child that closes what it inherited (as many libraries' cleanups do)
            for thing in gc.get_objects():
                if isinstance(thing, psycopg.Connection):
                    thing.close()
            os._exit(0)
        _, status = os.waitpid(pid, 0)
        assert status == 0


    def test_after():
        pass
"""


def test_a_test_that_forks_leaves_the_storage_working(tmp_path, pgdb):
    files = {"tests/test_fork.py": textwrap.dedent(FORKING_TESTS)}
    repo = GitRepo.init(tmp_path / "forks", files)
    result = run(repo, pgdb, "-n", "0", "-p", "no:randomly")
    assert result.returncode == 0, result
    assert result.report["counts"]["observations_stored"] == 2, result
    assert result.report["counts"]["dropped_batches"] == 0
    assert "could not" not in result.output, result
    assert observation_rows(pgdb) == 2


# ------------------------------------------------------------------------------------------
# C2: the stage, the inactive plugin, the locator, init
# ------------------------------------------------------------------------------------------


def make_stage(tmp_path, python=None):
    stage = tmp_path / "stage"
    shutil.copytree(Path(common.__file__).parent, stage / "testmon")
    running = f"{sys.version_info.major}.{sys.version_info.minor}"
    (stage / common.STAGE_NOTE).write_text(json.dumps({"python": python or running}))
    for dist, version in (("pytest_testmon", "9.9.9"), ("psycopg", "3.9.9")):
        info = stage / f"{dist}-{version}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {dist.replace('_', '-')}\nVersion: {version}\n"
        )
    entry = stage / "pytest_testmon-9.9.9.dist-info" / "entry_points.txt"
    entry.write_text("[pytest11]\npytest-testmon = testmon.entry\n")
    return stage


SITE_PACKAGES = sysconfig.get_paths()["purelib"]


def without_testmon_installed(*first):
    """PYTHONPATH for `python -S`: first, then the environment's packages. Without site,
    the editable install of this checkout does not hook imports: the environment then
    has testmon's distribution but imports testmon from the path, as from a stage."""
    return {"PYTHONPATH": os.pathsep.join([*map(str, first), SITE_PACKAGES])}


def test_the_plugin_is_inactive_without_coverage_or_on_another_python(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "test_one.py").write_text("def test_one():\n    pass\n")
    blocked = (
        "import sys; sys.modules['coverage'] = None; import pytest; "
        "sys.exit(pytest.main(sys.argv[1:]))"
    )
    for command, env in (
        ([PYTHON, "-c", blocked], {}),
        (
            [PYTHON, "-S", "-m", "pytest"],
            without_testmon_installed(make_stage(tmp_path, "2.7")),
        ),
    ):
        ran = subprocess.run(
            command + ["-p", "no:cacheprovider", "-q", "test_one.py"],
            cwd=project,
            env=clean_env(env),
            capture_output=True,
            text=True,
            check=False,
        )
        assert ran.returncode == 0 and "1 passed" in ran.stdout, ran.stdout + ran.stderr
        helped = subprocess.run(
            command + ["--help"],
            cwd=project,
            env=clean_env(env),
            capture_output=True,
            text=True,
            check=False,
        )
        assert helped.returncode == 0, helped.stderr
        assert "--testmon" not in helped.stdout


@pytest.mark.parametrize("locator", ["pg-service:", "pg-service:a/b", "pg-service:x y"])
def test_a_malformed_service_locator_is_a_usage_error(repo, locator):
    result = run_pytest(repo.path, locator)
    assert result.returncode == 4 and "testmon:" in result.output, result
    admin = subprocess.run(
        [PYTHON, "-m", "testmon.admin", "--db", locator, "init"],
        env=clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert admin.returncode == 2, admin.stdout + admin.stderr


def test_admin_init_creates_the_schema_once(cluster):
    test_db = cluster.new_database(init=False)

    def init():
        done = subprocess.run(
            [PYTHON, "-m", "testmon.admin", "--db", test_db.locator, "--json", "init"],
            env=clean_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        return json.loads(done.stdout)

    first = init()
    assert first["created"] is True and first["identity"]
    second = init()
    assert second["created"] is False and second["identity"] == first["identity"]
    assert test_db.sql("SELECT value FROM metadata WHERE key = 'identity'") == [
        (first["identity"],)
    ]


# ------------------------------------------------------------------------------------------
# C7: one deadline
# ------------------------------------------------------------------------------------------


def test_durations_give_up_within_one_deadline_on_a_silent_server(
    pgdb, cluster, relays
):
    silent = relays(cluster.standby, "silent")
    pgdb.read.update(host="127.0.0.1", port=str(silent.port))
    pgdb.publish()
    start = time.monotonic()
    with pytest.raises(DbError):
        with pgdb.open(readonly=True, timeout=1.5) as storage:
            storage.newest_durations(["t"])
    assert time.monotonic() - start < 1.5 + 0.5


def test_durations_with_a_slow_first_host_keep_one_deadline(pgdb, cluster, relays):
    with pgdb.open() as storage:
        env_id, _ = storage.fetch_or_create_environment("default", "3.12")
        storage.record_observations(
            env_id, [observation("t", [dep("a.py", (1,), [0])])]
        )
    pgdb.wait_replayed()
    silent = relays(cluster.standby, "silent")
    pgdb.read.update(
        host=f"127.0.0.1,{cluster.standby['host']}",
        port=f"{silent.port},{cluster.standby['port']}",
    )
    pgdb.publish()
    for deadline in (2.0, 6.0):
        start = time.monotonic()
        try:
            with pgdb.open(readonly=True, timeout=deadline) as storage:
                for _ in range(5):
                    assert storage.newest_durations(["t"]) == {"t": 0.1}
        except DbError:
            assert deadline == 2.0  # the first host alone takes 3 s
        assert time.monotonic() - start < deadline + 0.5


def test_durations_on_sqlite_keep_one_deadline(tmp_path):
    path = tmp_path / "s" / "db.sqlite"
    from testmon.config import DbLocation  # pylint: disable=import-outside-toplevel

    dbmod.DB(str(path), shared=True, create=True).close()
    holder = sqlite3.connect(str(path), isolation_level=None)
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        start = time.monotonic()
        with pytest.raises(DbError):
            with dbmod.open_database(
                DbLocation(str(path), True, "cli"), readonly=True, timeout=1.0
            ) as storage:
                storage.newest_durations(["t"])
        assert time.monotonic() - start < 1.0 + 0.5
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def test_durations_from_another_tool(pgdb):
    with pgdb.open() as storage:
        env_a, _ = storage.fetch_or_create_environment("a", "3.12")
        env_b, _ = storage.fetch_or_create_environment("b", "3.12")
        storage.record_observations(
            env_a, [observation("t", [dep("a.py", (1,), [0])], duration=1.0)]
        )
        storage.record_observations(
            env_b, [observation("t", [dep("a.py", (2,), [0])], duration=3.0)]
        )
    pgdb.wait_replayed()
    script = (
        "import json, sys\n"
        "from testmon import db\n"
        "from testmon.config import resolve_db_location\n"
        "location = resolve_db_location('/', cli_value=sys.argv[1])\n"
        "with db.open_database(location, readonly=True, timeout=5) as storage:\n"
        "    print(json.dumps(storage.newest_durations(['t', 'u'])))\n"
    )
    out = subprocess.run(
        [PYTHON, "-c", script, pgdb.locator],
        env=clean_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {"t": 3.0}


# ------------------------------------------------------------------------------------------
# An independent reference: one generated history on both backends, equal decisions
# ------------------------------------------------------------------------------------------


def test_both_backends_decide_alike_on_a_generated_history(tmp_path, pgdb):
    from testmon.db import DB  # pylint: disable=import-outside-toplevel

    rng = random.Random(11)
    sqlite_db = DB(str(tmp_path / "db.sqlite"), shared=True, create=True)
    pg_db = pgdb.open()
    try:
        envs = [
            db.fetch_or_create_environment("default", "3.12")[0]
            for db in (sqlite_db, pg_db)
        ]
        files = [f"f{i}.py" for i in range(6)]
        for step in range(40):
            batch = []
            for test in rng.sample(range(25), 8):
                deps = [
                    dep(
                        name,
                        (rng.randint(0, 2), rng.randint(0, 2)),
                        [rng.randint(0, 1)],
                    )
                    for name in rng.sample(files, rng.randint(1, 3))
                ]
                batch.append(observation(f"t{test}", deps, failed=rng.random() < 0.3))
            supersede = [None, None]  # each backend's own observation ids
            if step % 5 == 4:
                current = {
                    name: (rng.randint(0, 2), rng.randint(0, 2)) for name in files
                }
                decided = []
                for index, (storage, env_id) in enumerate(
                    zip((sqlite_db, pg_db), envs)
                ):
                    result = storage.run_selection(
                        lambda storage=storage, env_id=env_id: (
                            selection.compute_selection(storage, env_id, tree(current))
                        )
                    )
                    storage.record_selection_side_effects(
                        result.new_memo, result.used_observation_ids
                    )
                    decided.append(
                        {n: (d.deselect, d.reason) for n, d in result.decisions.items()}
                    )
                    supersede[index] = result.valid_failing
                assert decided[0] == decided[1], step
            for storage, env_id, own in zip((sqlite_db, pg_db), envs, supersede):
                storage.record_observations(env_id, batch, supersede=own or None)
    finally:
        sqlite_db.close()
        pg_db.close()


def test_the_report_validates_against_its_schema(repo, pgdb):
    import jsonschema  # pylint: disable=import-outside-toplevel

    first = run(repo, pgdb)
    schema = json.loads(
        (Path(__file__).parents[2] / "docs" / "report.schema.json").read_text()
    )
    jsonschema.validate(first.report, schema)
    assert first.report["counts"]["observations_stored"] == len(EVERY)
    assert routing(first)["identity"] == pgdb.identity


# ------------------------------------------------------------------------------------------
# C6: administration on PostgreSQL, and the import of a SQLite database
# ------------------------------------------------------------------------------------------

DAYS = 24 * 3600.0
RECORD_TABLES = (
    "environment",
    "dep_fp",
    "observation",
    "observation_dep",
    "fp_match",
    "collection_snapshot",
)


def admin(*args, env=None):
    return subprocess.run(
        [PYTHON, "-m", "testmon.admin", *map(str, args)],
        env=clean_env(env),
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )


def sqlite_history(path, seed, monkeypatch, steps=32, sessions=False):
    """A SQLite database of generated history over 150 days (old enough for gc to have
    work): three environments, batches of observations with failures, selections that
    record memo rows and supersede, collection snapshots. Returns (env ids, trees)."""
    rng = random.Random(seed)
    start = time.time() - 150 * DAYS
    database = dbmod.DB(str(path))
    files = [f"f{i}.py" for i in range(6)]
    trees = []
    try:
        envs = [
            database.fetch_or_create_environment(f"env{i}", "3.12")[0] for i in range(3)
        ]
        for step in range(steps):
            monkeypatch.setattr(
                dbmod, "_clock", lambda step=step: start + step * 4.6 * DAYS
            )
            env_id = rng.choice(envs)
            batch = []
            for test in rng.sample(range(25), 8):
                deps = [
                    dep(
                        name,
                        (rng.randint(0, 2), rng.randint(0, 2)),
                        [rng.randint(0, 1)],
                    )
                    for name in rng.sample(files, rng.randint(1, 3))
                ]
                batch.append(observation(f"t{test}", deps, failed=rng.random() < 0.3))
            supersede = None
            if step % 4 == 3:
                current = {
                    name: (rng.randint(0, 2), rng.randint(0, 2)) for name in files
                }
                trees.append(current)
                result = selection.compute_selection(database, env_id, tree(current))
                database.record_selection_side_effects(
                    result.new_memo, result.used_observation_ids
                )
                supersede = result.valid_failing or None
            database.record_observations(env_id, batch, supersede=supersede)
            database.record_collection_snapshots(
                env_id,
                [
                    (
                        f"tests/t{rng.randint(0, 3)}.py",
                        f"ctx{rng.randint(0, 1)}",
                        [f"t{k}" for k in rng.sample(range(25), 4)],
                    )
                ],
            )
            if sessions:
                session = database.start_session(env_id, True, True)
                database.finish_session(session, n_collected=8)
                database.increment_attributes({"time_saved": 1.5}, exec_id=env_id)
    finally:
        monkeypatch.setattr(dbmod, "_clock", time.time)
        database.close()
    return envs, trees


def _normal(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value)
    return value


def _sorted(rows):
    return sorted((tuple(_normal(v) for v in row) for row in rows), key=repr)


def sqlite_records(path):
    """({table: rows}, {table: columns}): every column of the SQLite schema, read by the
    test itself."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        records, columns = {}, {}
        for table in RECORD_TABLES:
            cursor = con.execute(f"SELECT * FROM {table}")
            columns[table] = [column[0] for column in cursor.description]
            records[table] = _sorted(cursor.fetchall())
        return records, columns
    finally:
        con.close()


def record_columns(tmp_path):
    """The record tables' columns, from an empty database of this fork."""
    path = tmp_path / "columns.sqlite"
    dbmod.DB(str(path)).close()
    return sqlite_records(path)[1]


def pg_records(test_db, columns):
    return {
        table: _sorted(test_db.sql(f"SELECT {', '.join(columns[table])} FROM {table}"))
        for table in RECORD_TABLES
    }


def digests(records):
    return {
        table: (len(rows), hashlib.sha256(repr(rows).encode()).hexdigest())
        for table, rows in records.items()
    }


def schema_shape(test_db):
    """The keys, foreign keys and indexes of the testmon schema."""
    return sorted(
        test_db.sql(
            "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) "
            "FROM pg_constraint WHERE connamespace = 'testmon'::regnamespace"
        )
        + test_db.sql(
            "SELECT tablename, indexname, indexdef FROM pg_indexes "
            "WHERE schemaname = 'testmon'"
        )
    )


def target_state(test_db, columns):
    """Everything an import may change: the records, sessions, metadata, keys."""
    return (
        digests(pg_records(test_db, columns)),
        test_db.sql("SELECT count(*) FROM session")[0][0],
        sorted(test_db.sql("SELECT key, value::text FROM metadata")),
        schema_shape(test_db),
    )


def imported(test_db, source, *extra, env=None):
    result = admin(
        "--db", test_db.locator, "--json", "import-sqlite", source, *extra, env=env
    )
    test_db.wait_replayed()
    return result


def test_an_import_copies_every_record_exactly(tmp_path, pgdb, monkeypatch):
    source = tmp_path / "source.sqlite"
    sqlite_history(source, 1, monkeypatch, sessions=True)
    before = source.read_bytes()
    shape = schema_shape(pgdb)
    result = imported(pgdb, source)
    assert result.returncode == 0, result.stdout + result.stderr
    assert schema_shape(pgdb) == shape  # keys and indexes rebuilt as init made them
    records, columns = sqlite_records(source)
    assert all(records[table] for table in RECORD_TABLES)  # every table has rows
    assert digests(pg_records(pgdb, columns)) == digests(records)
    data = json.loads(result.stdout)
    assert data["rows"] == {table: len(rows) for table, rows in records.items()}
    assert data["seconds"] > 0
    for table in RECORD_TABLES:  # each table's rows and time, as the import goes
        assert re.search(rf"{table}: \d+ rows in [\d.]+ s", result.stderr), (
            result.stderr
        )
    # sessions and counters are not copied
    con = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    try:
        assert con.execute("SELECT count(*) FROM session").fetchone()[0] > 0
        counters = "SELECT count(*) FROM metadata WHERE key LIKE ?"
        assert con.execute(counters, ("%:time_saved",)).fetchone()[0] > 0
    finally:
        con.close()
    assert pgdb.sql("SELECT count(*) FROM session") == [(0,)]
    assert pgdb.sql(counters.replace("?", "%s"), ("%:time_saved",)) == [(0,)]
    assert source.read_bytes() == before


@pytest.mark.parametrize("seed", [2, 3, 4])
def test_selection_decides_alike_on_the_source_and_the_imported_target(
    tmp_path, cluster, monkeypatch, seed
):
    source = tmp_path / "source.sqlite"
    envs, trees = sqlite_history(source, seed, monkeypatch)
    test_db = cluster.new_database()
    assert imported(test_db, source).returncode == 0
    rng = random.Random(seed)
    trees.append({f"f{i}.py": (rng.randint(0, 2), rng.randint(0, 2)) for i in range(6)})
    trees.append({f"f{i}.py": None if i == 0 else (0, 0) for i in range(6)})
    sqlite_db = dbmod.DB(str(source), readonly=True)
    pg_db = test_db.open(readonly=True)
    try:
        for env_id in envs:
            for current in trees:
                outcomes = []
                for storage in (sqlite_db, pg_db):
                    result = storage.run_selection(
                        lambda storage=storage, env_id=env_id, current=current: (
                            selection.compute_selection(storage, env_id, tree(current))
                        )
                    )
                    outcomes.append(
                        (
                            {
                                n: (d.deselect, d.reason)
                                for n, d in result.decisions.items()
                            },
                            sorted(result.used_observation_ids),
                            sorted(result.new_memo),
                            {k: sorted(v) for k, v in result.valid_failing.items()},
                        )
                    )
                assert outcomes[0] == outcomes[1], (env_id, current)
                assert outcomes[0][0], "the history decides something"
    finally:
        sqlite_db.close()
        pg_db.close()


def test_writes_after_an_import_collide_with_no_imported_id(
    tmp_path, pgdb, monkeypatch
):
    source = tmp_path / "source.sqlite"
    envs, _ = sqlite_history(source, 5, monkeypatch)
    assert imported(pgdb, source).returncode == 0
    records, _ = sqlite_records(source)
    top = {
        table: max(row[0] for row in records[table])
        for table in ("environment", "dep_fp", "observation")
    }
    with pgdb.open() as storage:
        new_env, _ = storage.fetch_or_create_environment("after-import", "3.12")
        for env_id in (envs[0], new_env):
            storage.record_observations(
                env_id,
                [
                    observation(
                        "t-new", [dep("new.py", (7, 7), [0]), dep("f0.py", (9,), [0])]
                    )
                ],
            )
        assert storage.start_session(new_env, True, True) == 1
        assert storage.integrity_check() == ["ok"]
    assert new_env > top["environment"]
    new_obs = pgdb.sql("SELECT id FROM observation WHERE test_name = 't-new'")
    assert len(new_obs) == 2 and min(row[0] for row in new_obs) > top["observation"]
    new_fps = pgdb.sql("SELECT id FROM dep_fp WHERE filename = 'new.py'")
    assert new_fps and new_fps[0][0] > top["dep_fp"]


def test_an_import_collapses_each_group_to_its_newest_environment(
    tmp_path, pgdb, monkeypatch
):
    source = tmp_path / "source.sqlite"
    envs, trees = sqlite_history(source, 7, monkeypatch)
    # as clients that keyed environments by their packages left them: one group of three
    # (an older one of them holding ""), and one of another Python version
    con = sqlite3.connect(str(source))
    for env_id, packages, python in (
        (envs[0], "", "3.12"),
        (envs[1], "a 1.0", "3.12"),
        (envs[2], "a 1.1", "3.11"),
    ):
        con.execute(
            "UPDATE environment SET name = 'e', system_packages = ?, python_version = ? "
            "WHERE id = ?",
            (packages, python, env_id),
        )
    con.commit()
    con.close()
    assert imported(pgdb, source).returncode == 0
    assert sorted(pgdb.sql("SELECT id, system_packages FROM environment")) == sorted(
        [(envs[0], f"(superseded {envs[0]})"), (envs[1], ""), (envs[2], "")]
    )
    sqlite_db = dbmod.DB(str(source), readonly=True)
    pg_db = pgdb.open()
    try:
        for python, newest in (("3.12", envs[1]), ("3.11", envs[2])):
            result = pg_db.initiate_execution("e", python)
            assert (result["exec_id"], result["packages_changed"]) == (newest, False)
            deselected = 0
            for current in trees:
                decided = []
                for storage in (sqlite_db, pg_db):
                    decisions = storage.run_selection(
                        lambda storage=storage, current=current: (
                            selection.compute_selection(storage, newest, tree(current))
                        )
                    ).decisions
                    decided.append({n: d.deselect for n, d in decisions.items()})
                assert decided[0] == decided[1], (python, current)
                deselected += sum(decided[1].values())
            assert deselected, "the newest environment's records deselect"
    finally:
        sqlite_db.close()
        pg_db.close()


def test_a_second_import_is_refused_without_replace_and_equals_a_first_with_it(
    tmp_path, pgdb, monkeypatch
):
    source = tmp_path / "source.sqlite"
    envs, _ = sqlite_history(source, 6, monkeypatch)
    assert imported(pgdb, source).returncode == 0
    _, columns = sqlite_records(source)
    first = target_state(pgdb, columns)
    # the database is used after the import: records, a session, counters
    with pgdb.open() as storage:
        storage.record_observations(
            envs[1], [observation("later", [dep("f1.py", (5,), [0])])]
        )
        storage.start_session(envs[1], True, True)
        storage.increment_attributes({"time_saved": 2.0}, exec_id=envs[1])
    pgdb.wait_replayed()
    used = target_state(pgdb, columns)
    assert used != first

    refused = imported(pgdb, source)
    assert refused.returncode == 2 and "not_empty" in refused.stderr, refused.stderr
    assert "--replace" in refused.stderr
    assert target_state(pgdb, columns) == used  # changed nothing

    replaced = imported(pgdb, source, "--replace")
    assert replaced.returncode == 0, replaced.stderr
    warning = replaced.stderr.index("only while no test run uses")
    assert warning < replaced.stderr.index("environment: ")  # before it starts
    assert target_state(pgdb, columns) == first
    with pgdb.open() as storage:  # the id generators moved past the ids again
        env_id, _ = storage.fetch_or_create_environment("after-replace", "3.12")
        storage.record_observations(
            env_id, [observation("t", [dep("z.py", (1,), [0])])]
        )
    assert env_id > max(envs)


def _older_schema(path):
    dbmod.DB(str(path)).close()
    con = sqlite3.connect(str(path))
    con.execute(f"PRAGMA user_version = {dbmod.DATA_VERSION - 1}")
    con.close()


def _upstream_file(path):
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE metadata (dataid TEXT PRIMARY KEY, data TEXT)")
    con.commit()
    con.close()


@pytest.mark.parametrize(
    "kind, reason",
    [
        ("upstream", "foreign_db"),
        ("not_sqlite", "corrupt"),
        ("older_schema", "incompatible_schema"),
    ],
)
def test_a_foreign_file_or_an_older_schema_is_refused_and_left_unchanged(
    tmp_path, pgdb, kind, reason
):
    columns = record_columns(tmp_path)
    source = tmp_path / f"{kind}.sqlite"
    if kind == "upstream":
        _upstream_file(source)
    elif kind == "not_sqlite":
        source.write_bytes(b"not a database at all " * 300)
    else:
        _older_schema(source)
    before = source.read_bytes()
    state = target_state(pgdb, columns)
    result = imported(pgdb, source)
    assert result.returncode == 2 and reason in result.stderr, result.stderr
    assert source.read_bytes() == before
    assert target_state(pgdb, columns) == state


@pytest.mark.parametrize(
    "fault, replace",
    [("import_observation_dep:raise", False), ("import_fp_match:exit", True)],
)
def test_an_interrupted_import_leaves_the_target_as_it_was(
    tmp_path, pgdb, monkeypatch, fault, replace
):
    source = tmp_path / "source.sqlite"
    sqlite_history(source, 7, monkeypatch)
    _, columns = sqlite_records(source)
    if replace:  # over an earlier import of other records
        other = tmp_path / "other.sqlite"
        sqlite_history(other, 8, monkeypatch, steps=12)
        assert imported(pgdb, other).returncode == 0
    before = target_state(pgdb, columns)
    extra = ("--replace",) if replace else ()
    result = imported(pgdb, source, *extra, env={"TESTMON_FAULT_INJECT": fault})
    assert result.returncode != 0, result.stdout + result.stderr
    assert "observation_dep: " in result.stderr  # it was interrupted mid-way
    assert target_state(pgdb, columns) == before
    # nothing is left half-done: the next import works
    assert imported(pgdb, source, "--replace").returncode == 0
    assert digests(pg_records(pgdb, columns)) == digests(sqlite_records(source)[0])


def test_init_twice_and_on_a_standby(cluster):
    test_db = cluster.new_database(init=False)
    for created in (True, False):
        result = admin("--db", test_db.locator, "--json", "init")
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["created"] is created
    standby = cluster.new_database(init=False)
    standby.write.update(host=cluster.standby["host"], port=cluster.standby["port"])
    standby.publish()
    result = admin("--db", standby.locator, "init")
    assert result.returncode == 2 and "read_only" in result.stderr, result.stderr
    assert standby.sql("SELECT to_regclass('testmon.metadata') IS NULL") == [(True,)]


def test_check_passes_on_a_healthy_pair_and_names_each_fault(cluster, relays):
    def check(test_db):
        result = admin("--db", test_db.locator, "--json", "check")
        return result.returncode, json.loads(result.stdout)

    healthy = cluster.new_database()
    assert check(healthy) == (0, {"ok": True, "integrity_check": ["ok"]})
    deep = admin("--db", healthy.locator, "--json", "check", "--dependencies")
    assert (deep.returncode, json.loads(deep.stdout)) == (
        0,
        {"ok": True, "integrity_check": ["ok"]},
    )
    status, data = check(cluster.new_database(init=False))
    assert status == 1 and not data["ok"] and "missing" in data["error"], data

    unequal = cluster.new_database()
    other = cluster.new_database()
    unequal.read["dbname"] = other.name
    unequal.publish(expect=False)
    status, data = check(unequal)
    assert status == 1 and not data["ok"] and "identity" in data["error"], data

    deaf_reader = cluster.new_database()
    refusing = relays(cluster.standby, "refuse")
    deaf_reader.read.update(host="127.0.0.1", port=str(refusing.port))
    deaf_reader.publish()
    status, data = check(deaf_reader)
    assert status == 1 and not data["ok"], data
    assert any("-read does not answer" in line for line in data["integrity_check"])


def test_stats_gc_and_explain_agree_with_sqlite(tmp_path, pgdb, monkeypatch):
    from tests.unit.dbhelpers import source  # pylint: disable=import-outside-toplevel

    path = tmp_path / "source.sqlite"
    _, trees = sqlite_history(path, 9, monkeypatch)
    assert imported(pgdb, path).returncode == 0
    rootdir = tmp_path / "rootdir"
    rootdir.mkdir()
    for name, values in trees[-1].items():
        if name != "f5.py":  # one file missing
            (rootdir / name).write_text(source(values))

    def both(*args):
        outputs = []
        for db in (path, pgdb.locator):
            result = admin("--db", db, "--rootdir", rootdir, "--json", *args)
            assert result.returncode in (0, 1), result.stdout + result.stderr
            outputs.append((result.returncode, json.loads(result.stdout)))
        pgdb.wait_replayed()
        return outputs

    def counts(output):
        return {k: v for k, v in output[1]["counts"].items() if k != "session"}

    sqlite_stats, pg_stats = both("stats")
    assert counts(sqlite_stats) == counts(pg_stats)
    assert pg_stats[1]["path"] == pgdb.locator and pg_stats[1]["bytes"] == {}
    for name in ("t0", "t3", "t11", "t24", "no-such-test"):
        sqlite_explained, pg_explained = both("explain", name)
        assert sqlite_explained == pg_explained, name
    sqlite_gc, pg_gc = both("gc")
    assert sqlite_gc == pg_gc
    assert sqlite_gc[1]["expired_observations"], sqlite_gc
    sqlite_stats, pg_stats = both("stats")
    assert counts(sqlite_stats) == counts(pg_stats)
    sqlite_gc, pg_gc = both("gc", "--aggressive")
    assert sqlite_gc == pg_gc


def test_the_file_commands_refuse_a_service_before_touching_any_file(tmp_path, pgdb):
    dest = tmp_path / "backup.sqlite"
    src = tmp_path / "does-not-exist.sqlite"
    for locator in (pgdb.locator, "pg-service:no-such-service"):
        for command in (["checkpoint"], ["backup", dest], ["restore", src]):
            result = admin("--db", locator, *command)
            assert result.returncode == 2, result.stdout + result.stderr
            assert "pg_dump" in result.stderr and command[0] in result.stderr, (
                result.stderr
            )
    assert list(tmp_path.iterdir()) == []
    sqlite_target = tmp_path / "target.sqlite"
    result = admin("--db", sqlite_target, "import-sqlite", src)
    assert result.returncode == 2 and "PostgreSQL" in result.stderr, result.stderr
    assert list(tmp_path.iterdir()) == []


def test_migrate_through_the_interface(pgdb):
    result = admin("--db", pgdb.locator, "--json", "migrate")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"applied": []}


def test_migration_1001_adds_the_content_index_and_keeps_older_clients(
    pgdb, monkeypatch
):
    pgdb.sql("DROP INDEX fp_match_content")
    pgdb.sql(
        "UPDATE metadata SET value = '1000' "
        "WHERE key IN ('schema_version', 'compat_version')"
    )
    with pgdb.open() as storage:
        assert storage.migrate() == [1001]
        assert storage.migrate() == []  # applied once
    assert pgdb.sql(
        "SELECT count(*) FROM pg_indexes WHERE schemaname = 'testmon' "
        "AND indexname = 'fp_match_content'"
    ) == [(1,)]
    assert pgdb.sql(
        "SELECT key, value::text FROM metadata "
        "WHERE key IN ('schema_version', 'compat_version') ORDER BY key"
    ) == [("compat_version", "1000"), ("schema_version", "1001")]
    # additive: a client of schema 1000 still opens the database
    monkeypatch.setattr(dbmod, "DATA_VERSION", 1000)
    with pgdb.open() as storage:
        env_id, _ = storage.fetch_or_create_environment("older-client", "3.12")
        assert env_id
