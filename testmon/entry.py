"""The pytest11 entry point of testmon.

Where testmon cannot work (coverage is absent, or a stage built for another Python version),
the plugin registers no option and no hook, and INACTIVE_REASON says why (EquiCloud's
conftest can read it from testmon.entry). Otherwise this module is testmon.pytest_testmon.
"""

from testmon.common import inactive_reason

INACTIVE_REASON = inactive_reason()

if INACTIVE_REASON is None:
    from testmon.pytest_testmon import *  # noqa: F401,F403  pylint: disable=wildcard-import,unused-wildcard-import
