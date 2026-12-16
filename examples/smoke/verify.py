"""Verify the waiting and completed states of one isolated two-hop smoke run."""

import argparse
import hashlib
import json
import re
import sqlite3
import stat
import time
from contextlib import closing
from pathlib import Path


def read_park(store: Path) -> sqlite3.Row:
    with closing(sqlite3.connect(store.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, status, wait_kind, upstream_server, upstream_task_id, cwd, "
            "origin_agent, origin_session_id, waker, woken_at, result FROM parked LIMIT 2"
        ).fetchall()
    if len(rows) != 1:
        raise ValueError(f"expected exactly one park, found {[row['id'] for row in rows]}")
    return rows[0]


def check_first_hop(park: sqlite3.Row, work: Path, agent: str, output: str) -> str:
    if agent == "claude":
        response = json.loads(output)
        if not isinstance(response, dict) or response.get("is_error") is not False:
            raise ValueError("Claude did not report a successful first run")
        if response.get("session_id") != park["origin_session_id"]:
            raise ValueError("park is not linked to the Claude session that reported it")
        output = response.get("result")
    if not isinstance(output, str):
        raise ValueError("first run did not return text")
    ids = set(re.findall(r"\bParked\s+as\s+`?(P-[0-9a-f]{8})\b", output, re.IGNORECASE))
    if ids != {park["id"]}:
        raise ValueError(f"first run did not report the waiting park {park['id']}")
    if (
        park["status"] != "waiting"
        or park["wait_kind"] != "task"
        or park["upstream_server"] != "slow-experiment"
        or not park["upstream_task_id"]
        or park["origin_agent"] != agent
        or not park["origin_session_id"]
        or not park["cwd"]
        or Path(park["cwd"]).resolve() != work
        or park["waker"] != "command"
        or park["woken_at"] is not None
    ):
        raise ValueError(f"{park['id']} was not a waiting command-wake Tasks park for this session")
    if (artifact := work / "alpha.result.json").exists() or artifact.is_symlink():
        raise ValueError("alpha.result.json already exists at the end of the first hop")
    return park["id"]


def check_result(park: sqlite3.Row, artifact: Path, seconds: int) -> dict:
    if park["status"] != "done" or park["woken_at"] is None:
        raise ValueError(f"{park['id']} did not finish its wake successfully (status: {park['status']})")
    digest = hashlib.sha256(b"alpha:42").hexdigest()
    expected = {
        "experiment": "alpha",
        "seed": 42,
        "value": round(int(digest[:8], 16) / 0xFFFFFFFF, 6),
        "duration_s": seconds,
    }
    if json.loads(park["result"] or "null") != expected:
        raise ValueError(f"{park['id']} has the wrong stored experiment result")
    if not stat.S_ISREG(artifact.lstat().st_mode):
        raise ValueError(f"{artifact.name} is not a regular file")
    if json.loads(artifact.read_text(encoding="utf-8")) != expected:
        raise ValueError(f"{artifact.name} does not contain the exact experiment result")
    return expected


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("store", type=Path)
    parser.add_argument("work", type=Path)
    parser.add_argument("agent", choices=("claude", "codex", "opencode"))
    parser.add_argument("first_output", type=Path)
    parser.add_argument("seconds", type=int)
    parser.add_argument("timeout", type=int)
    args = parser.parse_args()
    try:
        park = read_park(args.store)
        park_id = check_first_hop(park, args.work.resolve(), args.agent, args.first_output.read_text(encoding="utf-8"))
        print(f"[smoke] {park_id} is waiting; allowing {args.timeout}s for the command wake.", flush=True)
        deadline = time.monotonic() + args.timeout
        while True:
            park = read_park(args.store)
            if park["id"] != park_id:
                raise ValueError(f"{park_id} was replaced by {park['id']}")
            if park["status"] not in ("waiting", "waking"):
                result = check_result(park, args.work / "alpha.result.json", args.seconds)
                print(f"[smoke] PASS: {park_id} completed its wake and recorded {json.dumps(result)}")
                return 0
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError(f"{park_id} is still {park['status']} after {args.timeout}s")
            time.sleep(min(1, remaining))
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"[smoke] FAIL: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
