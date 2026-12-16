"""Fail early if the workspace test environment is incomplete."""

import os
from importlib import import_module

import pytest


def pytest_sessionstart(session):
    if not session.config.pluginmanager.hasplugin("asyncio"):
        raise pytest.UsageError("The workspace suite requires the pytest-asyncio plugin. Run uv sync --frozen.")
    modules = ["fastmcp", "fastmcp_tasks", "fastmcp_events.webhooks", "taskparking", "taskparking_server.callbacks"]
    pg_dsn = os.environ.get("TASKPARKING_TEST_PG_DSN")
    if os.environ.get("TASKPARKING_REQUIRE_TEST_PG") == "1" and not pg_dsn:
        raise pytest.UsageError("Set TASKPARKING_TEST_PG_DSN to a disposable database for this run.")
    if pg_dsn:
        modules.append("psycopg")
    for module in modules:
        try:
            import_module(module)
        except ImportError as exc:
            raise pytest.UsageError(f"Cannot import required test dependency {module}: {exc}") from exc
