from __future__ import annotations

import pytest

from taskparking.clock import FakeClock
from taskparking.config import Config
from taskparking.daemon import Daemon
from taskparking.store import Store
from taskparking.wakers import Registry
from taskparking.wakers.fake import FakeWaker
from taskparking.wakers.notify import NotifyWaker


@pytest.fixture(autouse=True)
def _fast_polls(monkeypatch):
    """Production floors poll intervals at 1 s; tests use sub-second ones."""
    import taskparking.daemon as d

    monkeypatch.setattr(d, "MIN_POLL_S", 0.0)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(start=1_700_000_000.0)


@pytest.fixture
def fake_waker() -> FakeWaker:
    return FakeWaker()


@pytest.fixture
def registry(fake_waker: FakeWaker) -> Registry:
    reg = Registry()
    reg.register(fake_waker)
    # notify with no channels: harmless, used by blocked_auth notifications
    reg.register(NotifyWaker({"desktop": False}))
    return reg


@pytest.fixture
def cfg(tmp_path, monkeypatch) -> Config:
    monkeypatch.setenv("TASKPARKING_HOME", str(tmp_path / "home"))
    c = Config()
    c.wakers.default = "fake"
    c.notify.default = ["log"]  # never pop real desktop toasts from tests
    c.daemon.idle_upstream_seconds = 0.0
    c.discovery.claude_code = c.discovery.codex = c.discovery.opencode = c.discovery.project_mcp_json = False
    return c


@pytest.fixture
def make_daemon(cfg, clock, registry):
    """Factory: make_daemon(in_memory={"name": fastmcp_server}) -> Daemon (no IPC, no loop)."""

    def _make(in_memory=None, store: Store | None = None) -> Daemon:
        return Daemon(cfg=cfg, store=store or Store(":memory:"), clock=clock, wakers=registry,
                      in_memory_upstreams=in_memory or {})

    return _make


ORIGIN = {"agent": "claude", "session_id": "sess-123", "cwd": "/tmp/proj"}

HANDOFF = """## Original request
Measure experiment alpha.
## Done so far
Started it.
## Where the work lives
/tmp/proj
## Blocked on
the experiment result
## What to do per outcome
- success: write result to alpha.result.json
- failure: report
## How to verify
cat alpha.result.json
"""


@pytest.fixture
def origin():
    return dict(ORIGIN)


@pytest.fixture
def handoff():
    return HANDOFF
