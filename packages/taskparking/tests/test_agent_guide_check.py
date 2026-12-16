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
    base = dict(id="P-00000001", created_at=time.time() - 60, handoff=(
        "## Original request\nx\n## Done so far\nx\n## Where the work lives\n./order.json\n## Blocked on\nticket\n"
        "## What to do per outcome\n- success: write order.json\n## How to verify\ncat order.json"),
        wait_kind="ticket", status="done", upstream_server="delay-server", check_tool="check_ticket",
        check_args={"ticket_id": "T-1"}, poll_interval_s=10.0, woken_at=time.time())
    base.update(fields)
    s.insert(Parked(**base))
    s.close()


def test_checker_passes_and_fails(tmp_path, monkeypatch):
    home = tmp_path / "home #1"
    home.mkdir()
    monkeypatch.setenv("TASKPARKING_HOME", str(home))
    monkeypatch.setenv("TASKPARKING_CONFIG", str(home / "config.toml"))
    work = tmp_path / "work"
    work.mkdir()
    order = {"order": 4471, "status": "shipped"}
    _seed_store(home, cwd=str(work), result={"payload": order})
    (work / "order.json").write_text(json.dumps(order), encoding="utf-8")
    command = [sys.executable, str(CHECK), "--started-at", str(time.time() - 600), "--work-dir", str(work)]
    r = subprocess.run([*command, "--scenario", "ticket_park", "--park-id", "P-00000001", "--json"],
                       capture_output=True, text=True, check=False)
    assert r.returncode == 0, (r.stdout, r.stderr)
    rep = json.loads(r.stdout)
    assert rep["passed"] and rep["parks"] == ["P-00000001"], rep

    # short_inline must fail when a park exists
    r = subprocess.run([*command, "--scenario", "short_inline"], capture_output=True, text=True, check=False)
    assert r.returncode == 1 and "FAIL" in r.stdout
