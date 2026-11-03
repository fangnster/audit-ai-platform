"""Make destructive/live task-flow suites an explicit, fail-closed selection."""

import os
from pathlib import Path

import pytest


LIVE = {"test_taskflow_pg.py", "test_taskflow_celery.py", "test_taskflow_http.py"}
REQUIRED = ("AUDIT_FLOW_DSN", "AUDIT_FLOW_TEST_DSN", "AUDIT_FLOW_BASE_URL")


def pytest_addoption(parser):
    parser.addoption("--taskflow-live", action="store_true",
                     help="Select task-flow live modules; requires the dedicated CI lab")


def pytest_configure(config):
    selected = config.getoption("--taskflow-live")
    explicit = any(Path(str(arg).split("::")[0]).name in LIVE for arg in config.args)
    if explicit and not selected:
        raise pytest.UsageError("Live task-flow files require --taskflow-live; use scripts/ci/run_taskflow_ci.py")
    if selected:
        missing = [name for name in REQUIRED if not os.environ.get(name)]
        if missing or os.environ.get("AUDIT_FLOW_ENABLED") != "1":
            raise pytest.UsageError("Live task-flow configuration missing; run scripts/ci/run_taskflow_ci.py")


def pytest_ignore_collect(collection_path, config):
    return collection_path.name in LIVE and not config.getoption("--taskflow-live")


def pytest_terminal_summary(terminalreporter, config):
    if not config.getoption("--taskflow-live"):
        terminalreporter.write_line(
            "Task-flow live modules are excluded by default; this run does not establish live coverage."
        )
