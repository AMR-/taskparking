"""The agent_guide checker, against a seeded store (no fastmcp needed)."""

import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CHECK = ROOT / "examples" / "agent_guide" / "check.py"


def _seed_store(home: Path, **fields):
    from taskparking.store import Store
    from taskparking.models import Parked

    s = Store(home / "parked.sqlite")
    base = dict(id="P-test01", created_at=time.time() - 60, handoff=(
        "## Original request\nx\n## Done so far\nx\n## Where the work lives\n./order.json\n## Blocked on\nticket\n"
        "## What to do per outcome\n- success: write order.json\n## How to verify\ncat order.json"),
        wait_kind="ticket", status="done", upstream_server="delay-server", check_tool="check_ticket",
        poll_interval_s=10.0, woken_at=time.time())
    base.update(fields)
    s.insert(Parked(**base))
    s.close()


def test_checker_passes_and_fails(tmp_path, monkeypatch):
    home = tmp_path / "home #1"
    home.mkdir()
    monkeypatch.setenv("TASKPARKING_HOME", str(home))
    work = tmp_path / "work"
    work.mkdir()
    (work / "order.json").write_text(json.dumps({"order": 4471, "status": "shipped"}))
    _seed_store(home, handoff=(
        "## Original request\nx\n## Done so far\nx\n## Where the work lives\n./order.json\n## Blocked on\nticket\n"
        "## What to do per outcome\n- success: write order.json\n## How to verify\ncat order.json"))
    r = subprocess.run([sys.executable, str(CHECK), "--scenario", "ticket_park", "--since", "10m", "--work-dir", str(work), "--json"],
                       capture_output=True, text=True)
    rep = json.loads(r.stdout)
    assert r.returncode == 0 and rep["passed"], rep

    # short_inline must fail when a park exists
    r = subprocess.run([sys.executable, str(CHECK), "--scenario", "short_inline", "--since", "10m"], capture_output=True, text=True)
    assert r.returncode == 1 and "FAIL" in r.stdout
