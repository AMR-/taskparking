"""`taskparking check-server`: check a server against docs/SERVER_CONVENTION.md.

Checks at level 0 are optional features (v1.1 `continuation`): they count toward
pass/fail when you ask for them, but not toward the conformance level.

The check logic talks to a `Caller` (list tools, call a tool) so it can be tested with fakes;
`FastMCPCaller` adapts a real server reached by name (host configs), URL, or stdio command.
"""

from __future__ import annotations

import asyncio
import math
import re
import secrets
import shlex
import time
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol

CANONICAL = {"pending", "done", "failed"}
SYNONYMS = {
    "working": "pending",
    "running": "pending",
    "in_progress": "pending",
    "queued": "pending",
    "waiting": "pending",
    "completed": "done",
    "complete": "done",
    "ok": "done",
    "success": "done",
    "succeeded": "done",
    "finished": "done",
    "error": "failed",
    "cancelled": "failed",
    "canceled": "failed",
    "expired": "failed",
    "no_answer": "failed",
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
        for lvl in (
            1,
            2,
            3,
            4,
        ):  # level-0 checks are optional features and don't affect the level
            at = [c for c in self.checks if c.level == lvl]
            if any(c.status == FAIL for c in at) or not any(
                c.status == PASS for c in at
            ):
                break
            got = lvl
        return got

    def as_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "passed": self.passed,
            "level": self.level,
            "ticket_id": self.ticket_id,
            "terminal": self.terminal,
            "checks": [
                {
                    "name": c.name,
                    "level": c.level,
                    "status": c.status,
                    "detail": c.detail,
                }
                for c in self.checks
            ],
        }

    def text(self) -> str:
        sym = {PASS: "PASS", FAIL: "FAIL", WARN: "WARN", SKIP: "SKIP"}
        lines = [
            f"Checking {self.target} against the TaskParking ticket convention v1.2",
            "",
        ]
        for c in self.checks:
            lvl = "opt" if c.level == 0 else f"L{c.level}"
            lines.append(
                f"  {sym[c.status]:4}  {lvl:3}  {c.name}"
                + (f"  ({c.detail})" if c.detail else "")
            )
        lines.append("")
        verdict = "PASS" if self.passed else "FAIL"
        lines.append(
            f"{verdict}: conforms to level {self.level}"
            if self.passed or self.level
            else f"{verdict}"
        )
        return "\n".join(lines)


def _status_of(r: Report, data: Any, where: str) -> str | None:
    """Return the canonical status from a check/start response, recording problems."""
    if not isinstance(data, dict) or "status" not in data:
        r.add(
            f"{where}: response has a status field", 1, FAIL, f"got {str(data)[:120]!r}"
        )
        return None
    raw = str(data["status"])
    low = raw.lower()
    if raw in CANONICAL:
        return raw
    if low in CANONICAL:
        r.add(
            f"{where}: status values canonical",
            1,
            WARN,
            f"{raw!r} should be lower-case {low!r}",
        )
        return low
    if low in SYNONYMS:
        r.add(
            f"{where}: status values canonical",
            1,
            WARN,
            f"{raw!r} is a synonym; use {SYNONYMS[low]!r}",
        )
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
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        r.add("ticket wait timeout is positive and finite", 1, FAIL)
        return r

    tools = await caller.list_tools()
    if start_tool not in tools:
        r.add(
            f"start tool {start_tool!r} is listed",
            1,
            FAIL,
            f"tools: {', '.join(sorted(tools)) or 'none'}",
        )
        return r

    # -- start -----------------------------------------------------------------------
    t0 = now()
    try:
        async with asyncio.timeout(START_MAX_S):
            res = await caller.call(start_tool, start_args)
    except TimeoutError:
        r.add(
            "start tool returns quickly", 1, FAIL, f"timed out after {START_MAX_S:g}s"
        )
        return r
    took = now() - t0
    if res.is_error:
        r.add(
            "start tool succeeds", 1, FAIL, res.text[:200] or "tool returned an error"
        )
        return r
    r.add(
        "start tool returns quickly",
        1,
        PASS if took <= START_MAX_S else FAIL,
        f"{took:.1f}s",
    )
    start = res.data
    if not isinstance(start, dict):
        r.add("start returns a JSON object", 1, FAIL, f"got {str(start)[:120]!r}")
        return r
    tid = start.get("ticket_id")
    if not isinstance(tid, str) or not TICKET_RE.fullmatch(tid):
        r.add("ticket_id present and well-formed", 1, FAIL, f"got {tid!r}")
        return r
    r.ticket_id = tid
    r.add("ticket_id present and well-formed", 1, PASS, tid)
    first = _status_of(r, start, "start")
    if first is None:
        return r
    pi = start.get("poll_interval_s")
    if pi is None:
        r.add(
            "poll_interval_s given",
            1,
            WARN,
            "recommended so clients know how often to check",
        )
        pi = 2.0
    elif (
        type(pi) not in (int, float)
        or (isinstance(pi, float) and not math.isfinite(pi))
        or pi < 1
    ):
        r.add("poll_interval_s ≥ 1", 1, WARN, f"got {pi!r}")
        pi = 2.0
    else:
        r.add("poll_interval_s given", 1, PASS, f"{pi}s")

    chk = check_tool or start.get("check_tool") or "check_ticket"
    if chk not in tools:
        r.add(
            f"check tool {chk!r} is listed",
            1,
            FAIL,
            "name it in check_tool, or provide check_ticket",
        )
        return r
    r.add(f"check tool {chk!r} is listed", 1, PASS)

    # -- poll to a terminal state -----------------------------------------------------
    deadline = now() + timeout_s
    interval = min(pi, 5.0)
    polls = 0
    try:
        while (remaining := deadline - now()) > 0:
            async with asyncio.timeout(remaining):
                res = await caller.call(chk, {"ticket_id": tid})
            polls += 1
            remaining = deadline - now()
            if remaining <= 0:
                raise TimeoutError
            if res.is_error:
                r.add("check tool succeeds for a live ticket", 1, FAIL, res.text[:200])
                return r
            data = res.data
            status = _status_of(r, data, "check")
            if status is None:
                return r
            if status != "pending":
                break
            if first != "pending":
                r.add(
                    "terminal state is stable",
                    1,
                    FAIL,
                    "start was terminal, but check returned pending",
                )
                return r
            async with asyncio.timeout(remaining):
                await sleep(min(interval, remaining))
        else:
            raise TimeoutError
    except TimeoutError:
        r.add(
            "ticket reaches done/failed",
            1,
            FAIL,
            f"no terminal response within {timeout_s:g}s ({polls} checks)",
        )
        return r
    r.terminal = deepcopy(data)
    r.add("ticket reaches done/failed", 1, PASS, f"{status} after {polls} check(s)")
    terminal_field = "result" if status == "done" else "error"
    if status == "done":
        r.add("done carries a result", 1, PASS if "result" in data else FAIL)
    else:
        error = data.get("error")
        r.add(
            "failed carries an error",
            1,
            PASS if isinstance(error, str) and error.strip() else FAIL,
        )

    # -- terminal state is stable --------------------------------------------------------
    terminal = r.terminal
    stable = first == "pending" or (
        first == status
        and (
            (first == "failed" and terminal_field not in start)
            or (
                terminal_field in start
                and start[terminal_field] == terminal.get(terminal_field)
            )
        )
    )
    try:
        # Verification gets its own finite budget: a ticket can finish just
        # before the polling deadline and still be verified.
        async with asyncio.timeout(timeout_s):
            for _ in range(2):
                again = await caller.call(chk, {"ticket_id": tid})
                if (
                    again.is_error
                    or not isinstance(again.data, dict)
                    or again.data.get("status") != terminal["status"]
                    or terminal_field not in again.data
                    or again.data[terminal_field] != terminal.get(terminal_field)
                ):
                    stable = False
    except TimeoutError:
        r.add("terminal state is stable", 1, FAIL, "terminal recheck timed out")
        return r
    r.add("terminal state is stable", 1, PASS if stable else FAIL)

    # -- unknown ticket ----------------------------------------------------------------
    bogus = "T-taskparking-check-" + secrets.token_hex(6)
    try:
        async with asyncio.timeout(timeout_s):
            res = await caller.call(chk, {"ticket_id": bogus})
    except TimeoutError:
        r.add("unknown ticket → failed", 1, FAIL, "check timed out")
        return r
    if res.is_error:
        r.add(
            "unknown ticket → failed",
            1,
            PASS,
            "tool error (accepted; status 'failed' preferred)",
        )
    elif isinstance(res.data, dict) and str(res.data.get("status", "")).lower() in (
        "failed",
        "error",
    ):
        r.add("unknown ticket → failed", 1, PASS)
    else:
        r.add(
            "unknown ticket → failed",
            1,
            FAIL,
            f"got {str(res.data)[:120]!r}; never report an unknown ticket as pending",
        )

    # -- cancel (level 2) ----------------------------------------------------------------
    cxl = cancel_tool or ("cancel_ticket" if "cancel_ticket" in tools else None)
    if skip_cancel:
        r.add("cancel", 2, SKIP, "--skip-cancel")
    elif not cxl or cxl not in tools:
        r.add(
            "cancel tool listed",
            2,
            SKIP,
            "no cancel_ticket (level 2 is recommended, not required)",
        )
    else:
        res = await caller.call(start_tool, start_args)
        t2 = (
            res.data.get("ticket_id")
            if not res.is_error and isinstance(res.data, dict)
            else None
        )
        if not t2:
            r.add("cancel: second ticket starts", 2, FAIL, res.text[:120])
        else:
            c1 = await caller.call(cxl, {"ticket_id": t2})
            after = await caller.call(chk, {"ticket_id": t2})
            c2 = await caller.call(cxl, {"ticket_id": t2})
            st = after.data.get("status") if isinstance(after.data, dict) else None
            ok1 = (
                not c1.is_error and isinstance(c1.data, dict) and "cancelled" in c1.data
            )
            if ok1 and c1.data.get("cancelled") is False and st == "done":
                r.add(
                    "cancel stops a pending ticket",
                    2,
                    WARN,
                    "the ticket finished before it could be cancelled; use a longer job",
                )
            else:
                r.add(
                    "cancel stops a pending ticket",
                    2,
                    PASS
                    if ok1 and c1.data.get("cancelled") and st == "failed"
                    else FAIL,
                    f"cancel → {str(c1.data)[:60]}, then status {st!r}",
                )
            r.add(
                "cancel is idempotent",
                2,
                PASS
                if not c2.is_error
                and isinstance(c2.data, dict)
                and c2.data.get("cancelled") is False
                else FAIL,
                f"second cancel → {str(c2.data if not c2.is_error else c2.text)[:60]}",
            )

    # -- continuation (v1.1, optional) ---------------------------------------------------
    if check_continuation:
        marker = "taskparking-check-" + secrets.token_hex(6)
        res = await caller.call(start_tool, {**start_args, "continuation": marker})
        t3 = (
            res.data.get("ticket_id")
            if not res.is_error and isinstance(res.data, dict)
            else None
        )
        if not t3:
            r.add(
                "start accepts continuation", 0, FAIL, (res.text or str(res.data))[:160]
            )
        else:
            r.add("start accepts continuation", 0, PASS)
            echoed = res.data.get("continuation") == marker
            r.add(
                "start returns continuation verbatim",
                0,
                PASS if echoed else FAIL,
                "" if echoed else f"got {res.data.get('continuation')!r}"[:160],
            )
            got = await caller.call(chk, {"ticket_id": t3})
            echoed = (
                not got.is_error
                and isinstance(got.data, dict)
                and got.data.get("continuation") == marker
            )
            r.add(
                "check returns continuation verbatim",
                0,
                PASS if echoed else FAIL,
                "" if echoed else f"got {str(got.data)[:120]!r}",
            )
            if cxl and cxl in tools and not skip_cancel:
                await caller.call(cxl, {"ticket_id": t3})  # tidy up

    r.add(
        "tickets survive a server restart",
        1,
        SKIP,
        "can't be checked from outside: restart your server while a ticket is pending, then check it",
    )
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
    return UpstreamSpec(
        name="check-target", command=argv[0], args=argv[1:], source="cli"
    )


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


async def check_server(
    target: str, start_tool: str, start_args: dict[str, Any], **kw: Any
) -> Report:
    import os

    from taskparking.upstream import _make_client, build_transport

    spec = resolve_target(target, os.getcwd())
    client = _make_client(build_transport(spec))
    async with client:
        return await run_checks(
            FastMCPCaller(client), target, start_tool, start_args, **kw
        )
