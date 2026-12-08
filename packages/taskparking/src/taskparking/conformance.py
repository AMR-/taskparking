"""`taskparking check-server`: verify a server against docs/SERVER_CONVENTION.md (v1.1).

Checks at level 0 are optional features (v1.1 `continuation`): they count toward
pass/fail when you ask for them, but not toward the conformance level.

The check logic talks to a `Caller` (list tools, call a tool) so it can be tested with fakes;
`FastMCPCaller` adapts a real server reached by name (host configs), URL, or stdio command.
"""

from __future__ import annotations

import asyncio
import re
import secrets
import shlex
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol

CANONICAL = {"pending", "done", "failed"}
SYNONYMS = {
    "working": "pending", "running": "pending", "in_progress": "pending", "queued": "pending", "waiting": "pending",
    "completed": "done", "complete": "done", "ok": "done", "success": "done", "succeeded": "done", "finished": "done",
    "error": "failed", "cancelled": "failed", "canceled": "failed", "expired": "failed", "no_answer": "failed",
}
TICKET_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
START_MAX_S = 10.0

PASS, FAIL, WARN, SKIP = "pass", "fail", "warn", "skip"


@dataclass
class CallResult:
    is_error: bool
    data: Any = None
    text: str = ""


class Caller(Protocol):
    async def list_tools(self) -> list[str]: ...
    async def call(self, tool: str, args: dict[str, Any]) -> CallResult: ...


@dataclass
class Check:
    name: str
    level: int
    status: str
    detail: str = ""


@dataclass
class Report:
    target: str
    checks: list[Check] = field(default_factory=list)
    ticket_id: str | None = None
    terminal: dict[str, Any] | None = None

    def add(self, name: str, level: int, status: str, detail: str = "") -> Check:
        c = Check(name, level, status, detail)
        self.checks.append(c)
        return c

    @property
    def passed(self) -> bool:
        return not any(c.status == FAIL for c in self.checks)

    @property
    def level(self) -> int:
        """Highest level with no failures (and at least one pass) at it and all levels below."""
        got = 0
        for lvl in (1, 2, 3, 4):  # level-0 checks are optional features and don't affect the level
            at = [c for c in self.checks if c.level == lvl]
            if any(c.status == FAIL for c in at) or not any(c.status == PASS for c in at):
                break
            got = lvl
        return got

    def as_dict(self) -> dict[str, Any]:
        return {"target": self.target, "passed": self.passed, "level": self.level, "ticket_id": self.ticket_id,
                "terminal": self.terminal,
                "checks": [{"name": c.name, "level": c.level, "status": c.status, "detail": c.detail} for c in self.checks]}

    def text(self) -> str:
        sym = {PASS: "PASS", FAIL: "FAIL", WARN: "WARN", SKIP: "SKIP"}
        lines = [f"Checking {self.target} against the TaskParking ticket convention v1.1", ""]
        for c in self.checks:
            lvl = "opt" if c.level == 0 else f"L{c.level}"
            lines.append(f"  {sym[c.status]:4}  {lvl:3}  {c.name}" + (f"  ({c.detail})" if c.detail else ""))
        lines.append("")
        verdict = "PASS" if self.passed else "FAIL"
        lines.append(f"{verdict}: conforms to level {self.level}" if self.passed or self.level else f"{verdict}")
        return "\n".join(lines)


def _status_of(r: Report, data: Any, where: str) -> str | None:
    """Return the canonical status from a check/start response, recording problems."""
    if not isinstance(data, dict) or "status" not in data:
        r.add(f"{where}: response has a status field", 1, FAIL, f"got {str(data)[:120]!r}")
        return None
    raw = str(data["status"])
    low = raw.lower()
    if raw in CANONICAL:
        return raw
    if low in CANONICAL:
        r.add(f"{where}: status values canonical", 1, WARN, f"{raw!r} should be lower-case {low!r}")
        return low
    if low in SYNONYMS:
        r.add(f"{where}: status values canonical", 1, WARN, f"{raw!r} is a synonym; use {SYNONYMS[low]!r}")
        return SYNONYMS[low]
    r.add(f"{where}: status values canonical", 1, FAIL, f"unknown status {raw!r}")
    return None


async def run_checks(
    caller: Caller,
    target: str,
    start_tool: str,
    start_args: dict[str, Any],
    check_tool: str | None = None,
    cancel_tool: str | None = None,
    timeout_s: float = 120.0,
    skip_cancel: bool = False,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    check_continuation: bool = False,
) -> Report:
    r = Report(target)

    tools = await caller.list_tools()
    if start_tool not in tools:
        r.add(f"start tool {start_tool!r} is listed", 1, FAIL, f"tools: {', '.join(sorted(tools)) or 'none'}")
        return r

    # -- start -----------------------------------------------------------------------
    t0 = now()
    res = await caller.call(start_tool, start_args)
    took = now() - t0
    if res.is_error:
        r.add("start tool succeeds", 1, FAIL, res.text[:200] or "tool returned an error")
        return r
    r.add("start tool returns quickly", 1, PASS if took <= START_MAX_S else FAIL, f"{took:.1f}s")
    start = res.data
    if not isinstance(start, dict):
        r.add("start returns a JSON object", 1, FAIL, f"got {str(start)[:120]!r}")
        return r
    tid = start.get("ticket_id")
    if not isinstance(tid, str) or not TICKET_RE.match(tid):
        r.add("ticket_id present and well-formed", 1, FAIL, f"got {tid!r}")
        return r
    r.ticket_id = tid
    r.add("ticket_id present and well-formed", 1, PASS, tid)
    first = _status_of(r, start, "start")
    if first is None:
        return r
    pi = start.get("poll_interval_s")
    if pi is None:
        r.add("poll_interval_s given", 1, WARN, "recommended so clients know how often to check")
        pi = 2.0
    elif not isinstance(pi, (int, float)) or pi < 1:
        r.add("poll_interval_s ≥ 1", 1, WARN, f"got {pi!r}")
        pi = 2.0
    else:
        r.add("poll_interval_s given", 1, PASS, f"{pi}s")

    chk = check_tool or start.get("check_tool") or "check_ticket"
    if chk not in tools:
        r.add(f"check tool {chk!r} is listed", 1, FAIL, "name it in check_tool, or provide check_ticket")
        return r
    r.add(f"check tool {chk!r} is listed", 1, PASS)

    # -- poll to a terminal state -----------------------------------------------------
    deadline = now() + timeout_s
    interval = min(float(pi), 5.0)
    status, data, polls = first, start, 0
    while True:
        res = await caller.call(chk, {"ticket_id": tid})
        polls += 1
        if res.is_error:
            r.add("check tool succeeds for a live ticket", 1, FAIL, res.text[:200])
            return r
        data = res.data
        status = _status_of(r, data, "check")
        if status is None:
            return r
        if status in ("done", "failed"):
            break
        if now() >= deadline:
            r.add("ticket reaches done/failed", 1, FAIL, f"still pending after {timeout_s:.0f}s ({polls} checks)")
            return r
        await sleep(interval)
    r.terminal = data
    r.add("ticket reaches done/failed", 1, PASS, f"{status} after {polls} check(s)")
    if status == "done":
        r.add("done carries a result", 1, PASS if "result" in data else FAIL)
    else:
        r.add("failed carries an error", 1, PASS if data.get("error") else FAIL)

    # -- terminal state is stable --------------------------------------------------------
    stable = True
    for _ in range(2):
        again = await caller.call(chk, {"ticket_id": tid})
        if again.is_error or not isinstance(again.data, dict) or again.data.get("status") != data.get("status") \
                or again.data.get("result") != data.get("result"):
            stable = False
    r.add("terminal state is stable", 1, PASS if stable else FAIL)

    # -- unknown ticket ----------------------------------------------------------------
    bogus = "T-taskparking-check-" + secrets.token_hex(6)
    res = await caller.call(chk, {"ticket_id": bogus})
    if res.is_error:
        r.add("unknown ticket → failed", 1, PASS, "tool error (accepted; status 'failed' preferred)")
    elif isinstance(res.data, dict) and str(res.data.get("status", "")).lower() in ("failed", "error"):
        r.add("unknown ticket → failed", 1, PASS)
    else:
        r.add("unknown ticket → failed", 1, FAIL, f"got {str(res.data)[:120]!r}; never report an unknown ticket as pending")

    # -- cancel (level 2) ----------------------------------------------------------------
    cxl = cancel_tool or ("cancel_ticket" if "cancel_ticket" in tools else None)
    if skip_cancel:
        r.add("cancel", 2, SKIP, "--skip-cancel")
    elif not cxl or cxl not in tools:
        r.add("cancel tool listed", 2, SKIP, "no cancel_ticket (level 2 is recommended, not required)")
    else:
        res = await caller.call(start_tool, start_args)
        t2 = res.data.get("ticket_id") if not res.is_error and isinstance(res.data, dict) else None
        if not t2:
            r.add("cancel: second ticket starts", 2, FAIL, res.text[:120])
        else:
            c1 = await caller.call(cxl, {"ticket_id": t2})
            after = await caller.call(chk, {"ticket_id": t2})
            c2 = await caller.call(cxl, {"ticket_id": t2})
            st = after.data.get("status") if isinstance(after.data, dict) else None
            ok1 = not c1.is_error and isinstance(c1.data, dict) and "cancelled" in c1.data
            if ok1 and c1.data.get("cancelled") is False and st == "done":
                r.add("cancel stops a pending ticket", 2, WARN, "the ticket finished before it could be cancelled; use a longer job")
            else:
                r.add("cancel stops a pending ticket", 2, PASS if ok1 and c1.data.get("cancelled") and st == "failed" else FAIL,
                      f"cancel → {str(c1.data)[:60]}, then status {st!r}")
            r.add("cancel is idempotent", 2,
                  PASS if not c2.is_error and isinstance(c2.data, dict) and c2.data.get("cancelled") is False else FAIL,
                  f"second cancel → {str(c2.data if not c2.is_error else c2.text)[:60]}")

    # -- continuation (v1.1, optional) ---------------------------------------------------
    if check_continuation:
        marker = "taskparking-check-" + secrets.token_hex(6)
        res = await caller.call(start_tool, {**start_args, "continuation": marker})
        t3 = res.data.get("ticket_id") if not res.is_error and isinstance(res.data, dict) else None
        if not t3:
            r.add("start accepts continuation", 0, FAIL, (res.text or str(res.data))[:160])
        else:
            r.add("start accepts continuation", 0, PASS)
            got = await caller.call(chk, {"ticket_id": t3})
            echoed = isinstance(got.data, dict) and got.data.get("continuation") == marker
            r.add("check returns continuation verbatim", 0, PASS if echoed else FAIL,
                  "" if echoed else f"got {str(got.data)[:120]!r}")
            if cxl and cxl in tools and not skip_cancel:
                await caller.call(cxl, {"ticket_id": t3})  # tidy up

    r.add("tickets survive a server restart", 1, SKIP,
          "can't be checked from outside: restart your server while a ticket is pending, then check it")
    return r


# -- real servers --------------------------------------------------------------------------

def resolve_target(target: str, cwd: str | None = None):
    """Name (from host configs / TaskParking config), http(s) URL, or a stdio command line."""
    from taskparking.config import UpstreamSpec, load_config
    from taskparking.discovery import discover_all

    if target.startswith(("http://", "https://")):
        return UpstreamSpec(name="check-target", url=target, source="cli")
    found = discover_all(load_config(), cwd)
    if target in found:
        return found[target]
    argv = shlex.split(target)
    if not argv:
        raise ValueError("empty target")
    return UpstreamSpec(name="check-target", command=argv[0], args=argv[1:], source="cli")


class FastMCPCaller:
    def __init__(self, client: Any):
        self.client = client

    async def list_tools(self) -> list[str]:
        return [t.name for t in await self.client.list_tools()]

    async def call(self, tool: str, args: dict[str, Any]) -> CallResult:
        from taskparking.upstream import UpstreamToolError, normalize_result

        try:
            try:
                res = await self.client.call_tool(tool, args, raise_on_error=False)
            except TypeError:
                res = await self.client.call_tool(tool, args)
        except Exception as e:  # noqa: BLE001 — FastMCP raises ToolError for is_error results by default
            return CallResult(True, None, f"{type(e).__name__}: {e}")
        try:
            return CallResult(False, normalize_result(res))
        except UpstreamToolError as e:
            return CallResult(True, None, str(e))


async def check_server(target: str, start_tool: str, start_args: dict[str, Any], **kw: Any) -> Report:
    import os

    from taskparking.upstream import _make_client, build_transport

    spec = resolve_target(target, os.getcwd())
    client = _make_client(build_transport(spec))
    async with client:
        return await run_checks(FastMCPCaller(client), target, start_tool, start_args, **kw)
