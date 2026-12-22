import shutil
import sys

import pytest

from tests.postgres.backends import shared_database
from tests.shared.helpers import GitRepo

if shutil.which("git") is None:  # pragma: no cover
    pytest.skip("git is required", allow_module_level=True)

linux_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="the shared database targets Linux"
)


@pytest.fixture
def shared_db(tmp_path, backend):
    """The machine-wide database, outside every checkout (created as by testmon-admin init):
    a file, or on PostgreSQL its locator (tests/postgres/backends.py)."""
    return shared_database(tmp_path / "cache" / "testmon" / "shared.sqlite", backend)


@pytest.fixture
def repo(tmp_path):
    return GitRepo.init(tmp_path / "work" / "main-checkout")
