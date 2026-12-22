"""Measure `testmon-admin import-sqlite` on a generated SQLite database of realistic shape.

    PGSERVICEFILE=DIR/pg_service.conf uv run --extra postgres \
        python tests/postgres/import_rate.py --observations 100000 --dir DIR

The shape follows the live database (110 environments, 4.34 million observations, about
10^8 dependency rows: about 23 dependencies an observation), scaled to --observations.
What the live database does not tell without opening it is assumed, and printed: one
fingerprint an observation, checksum blobs of 40 to 600 bytes, one memo row a fingerprint.
The import goes into a fresh database of the test servers (tests/postgres/servers.py).
Prints each table's rows and rate and the whole import's time, as JSON on the last line.
"""

import argparse
import json
import os
import random
import sqlite3
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

from testmon import db as dbmod  # noqa: E402  pylint: disable=wrong-import-position
from tests.postgres import cluster as clustermod  # noqa: E402  pylint: disable=wrong-import-position

LIVE_OBSERVATIONS = 4_340_000
LIVE_ENVIRONMENTS = 110
DEPS_PER_OBSERVATION = 23  # 10^8 / 4.34e6
FINGERPRINTS_PER_OBSERVATION = 1.0  # assumed
FILES = 3000  # assumed: source files fingerprinted


def generate(path, observations, seed=0):
    """A SQLite database of this fork with `observations` observations; returns its shape."""
    rng = random.Random(seed)
    dbmod.DB(path).close()  # a private file: no checks of its directory
    con = sqlite3.connect(path, isolation_level=None)
    con.execute("PRAGMA synchronous = OFF")
    con.execute("BEGIN")
    environments = max(2, round(LIVE_ENVIRONMENTS * observations / LIVE_OBSERVATIONS))
    environments = min(environments, LIVE_ENVIRONMENTS)
    now = time.time()
    con.executemany(
        "INSERT INTO environment VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            (
                i,
                "equicloud",
                f"env{i}",
                " ".join(f"pkg{j}=={i}.{j}" for j in range(150)),  # ~2.5 kB, as live
                "3.11",
                now,
                now,
            )
            for i in range(1, environments + 1)
        ],
    )
    fingerprints = max(FILES, int(observations * FINGERPRINTS_PER_OBSERVATION))
    by_file = [[] for _ in range(FILES)]

    def fp_rows():
        for fp_id in range(1, fingerprints + 1):
            file_index = fp_id % FILES
            by_file[file_index].append(fp_id)
            blob = rng.randbytes(4 * rng.randint(10, 150))
            yield fp_id, f"equicloud/pkg{file_index % 40}/module_{file_index}.py", blob

    con.executemany("INSERT INTO dep_fp VALUES (?, ?, ?)", fp_rows())
    con.executemany(
        "INSERT INTO fp_match VALUES (?, ?, ?, 1, ?)",
        ((i, f"{i:040x}", dbmod.parser_key(), now) for i in range(1, fingerprints + 1)),
    )
    dep_rows = 0

    def observation_rows():
        for obs_id in range(1, observations + 1):
            count = max(1, int(rng.gauss(DEPS_PER_OBSERVATION, 8)))
            yield (
                obs_id,
                rng.randint(1, environments),
                f"equicloud/tests/test_mod{obs_id % 900}.py::TestCase::test_case[{obs_id}]",
                rng.randbytes(32),
                count,
                int(rng.random() < 0.02),
                rng.random(),
                0,
                now,
                now,
                now,
            )

    pending = []
    for row in observation_rows():
        pending.append(row)
        if len(pending) == 5000:
            dep_rows += _insert_observations(con, pending, by_file, rng)
            pending = []
    if pending:
        dep_rows += _insert_observations(con, pending, by_file, rng)
    snapshots = [
        (
            rng.randint(1, environments),
            f"equicloud/tests/test_mod{i}.py",
            f"{i:016x}",
            json.dumps([f"test_case[{j}]" for j in range(60)]),
            now,
        )
        for i in range(max(10, observations // 50))
    ]
    con.executemany(
        "INSERT OR REPLACE INTO collection_snapshot VALUES (?, ?, ?, ?, ?)", snapshots
    )
    con.execute("COMMIT")
    con.close()
    return {
        "environments": environments,
        "fingerprints": fingerprints,
        "observations": observations,
        "dependency_rows": dep_rows,
        "bytes": os.path.getsize(path),
    }


def _insert_observations(con, rows, by_file, rng):
    con.executemany(
        "INSERT INTO observation VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows
    )
    deps = []
    for row in rows:
        for file_index in rng.sample(range(len(by_file)), row[4]):
            deps.append((row[0], rng.choice(by_file[file_index])))
    con.executemany("INSERT INTO observation_dep VALUES (?, ?)", deps)
    return len(deps)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--observations", type=int, default=100_000)
    parser.add_argument("--dir", default="/mnt/nvme2/cache/testmon-step4")
    args = parser.parse_args()
    os.makedirs(args.dir, mode=0o700, exist_ok=True)
    path = os.path.join(args.dir, f"import-rate-{args.observations}.sqlite")
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(path + suffix):
            os.remove(path + suffix)
    start = time.monotonic()
    shape = generate(path, args.observations)
    print(f"generated {shape} in {time.monotonic() - start:.1f} s", flush=True)
    test_db = clustermod.cluster().new_database()
    start = time.monotonic()
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "testmon.admin",
            "--db",
            test_db.locator,
            "--json",
            "import-sqlite",
            path,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    wall = time.monotonic() - start
    print(done.stderr, end="")
    if done.returncode:
        raise SystemExit(f"import failed ({done.returncode}): {done.stdout}")
    result = json.loads(done.stdout)
    size = test_db.sql("SELECT pg_database_size(current_database())")[0][0]
    total_rows = sum(result["rows"].values())
    summary = {
        "shape": shape,
        "assumed": {
            "fingerprints_per_observation": FINGERPRINTS_PER_OBSERVATION,
            "files": FILES,
        },
        "rows": result["rows"],
        "import_seconds": result["seconds"],
        "process_seconds": round(wall, 3),
        "rows_per_second": round(total_rows / result["seconds"]),
        "observations_per_second": round(shape["observations"] / result["seconds"]),
        "postgres_bytes": size,
    }
    print(json.dumps(summary))
    os.remove(path)


if __name__ == "__main__":
    main()
