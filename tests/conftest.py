import gc
import os
import warnings

import pytest

from tests.lib4tests import FLAVORS
from tests.postgres import cluster as clustermod
from tests.postgres.backends import backends_for


class TestmonTestHooks:
    def pytest_testmon_flavors(self, flavors):
        """Extend how the tests using the `local_remote` fixture run.

        `flavors` maps a name to `factory(testdir) -> LocalRemote`; add to it. Implement with
        `@pytest.hookimpl(optionalhook=True)` so the plugin loads before this spec is declared.
        """


def pytest_addhooks(pluginmanager):
    pluginmanager.add_hookspecs(TestmonTestHooks)


# the PostgreSQL tests exist only where PGSERVICEFILE names the test servers
collect_ignore = [] if clustermod.configured() else ["postgres/test_postgres.py"]


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "sqlite_only(reason): tests a SQLite mechanism; not run on PostgreSQL",
    )
    if os.environ.get("TESTMON_REQUIRE_POSTGRES") and not clustermod.configured():
        raise pytest.UsageError(
            "the PostgreSQL tests need PGSERVICEFILE naming the test servers "
            "(python tests/postgres/servers.py start)"
        )


def pytest_generate_tests(metafunc):
    if "backend" in metafunc.fixturenames:
        metafunc.parametrize(
            "backend", backends_for(list(metafunc.definition.iter_markers()))
        )
    if "local_remote" in metafunc.fixturenames:
        flavors = dict(FLAVORS)
        metafunc.config.hook.pytest_testmon_flavors(flavors=flavors)
        metafunc.parametrize(
            "local_remote", list(flavors.values()), ids=list(flavors), indirect=True
        )


@pytest.fixture(autouse=True)
def _no_leaked_connections():
    """Fail the test that leaked a sqlite connection.

    Under pytest a leaked connection is not finalized when the test returns but by a later garbage
    collection, so its ResourceWarning would surface at interpreter exit or in an unrelated test.
    Collecting here, with the warning recorded only for the duration of the collection, pins it on
    the right test without a process-wide warning filter (which in-process pytester runs inherit).
    """
    yield
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        gc.collect()
    leaks = [str(w.message) for w in caught if "unclosed database" in str(w.message)]
    assert not leaks, f"leaked sqlite connections: {leaks}"
