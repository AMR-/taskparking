"""check-server logic against fake servers (no fastmcp needed)."""

import asyncio
import itertools

import pytest

from taskparking.conformance import FAIL, PASS, WARN, CallResult, run_checks


class FakeServer:
    """A tiny in-memory ticket server with knobs for breaking the convention."""

    def __init__(
        self,
        polls_until_done=2,
        status_word="done",
        unknown="failed",
        result=True,
        cancel=True,
        start_status="pending",
        poll_interval=1,
    ):
        self.polls_until_done = polls_until_done
        self.status_word = status_word
        self.unknown = unknown
        self.result = result
        self.cancel = cancel
        self.start_status = start_status
        self.poll_interval = poll_interval
        self.tickets: dict[str, dict] = {}
        self.ids = itertools.count(1)

    async def list_tools(self):
        return ["start_job", "check_ticket"] + (
            ["cancel_ticket"] if self.cancel else []
        )

    async def call(self, tool, args):
        if tool == "start_job":
            tid = f"T-{next(self.ids)}"
            self.tickets[tid] = {"polls": 0, "state": "pending"}
            out = {
                "ticket_id": tid,
                "status": self.start_status,
                "check_tool": "check_ticket",
            }
            if self.poll_interval is not None:
                out["poll_interval_s"] = self.poll_interval
            return CallResult(False, out)
        if tool == "check_ticket":
            t = self.tickets.get(args["ticket_id"])
            if t is None:
                return CallResult(
                    False, {"status": self.unknown, "error": "unknown ticket"}
                )
            if t["state"] == "cancelled":
                return CallResult(
                    False,
                    {
                        "status": "failed",
                        "error": "cancelled",
                        "ticket_id": args["ticket_id"],
                    },
                )
            t["polls"] += 1
            if t["polls"] >= self.polls_until_done:
                out = {"status": self.status_word, "ticket_id": args["ticket_id"]}
                if self.result:
                    out["result"] = {"value": 42}
                return CallResult(False, out)
            return CallResult(False, {"status": "pending"})
        if tool == "cancel_ticket":
            t = self.tickets.get(args["ticket_id"])
            if t and t["state"] == "pending" and t["polls"] < self.polls_until_done:
                t["state"] = "cancelled"
                return CallResult(False, {"cancelled": True})
            return CallResult(False, {"cancelled": False})
        return CallResult(True, None, "unknown tool")


async def _nosleep(_s):
    return None


async def run(server, **kw):
    return await run_checks(server, "fake", "start_job", {}, sleep=_nosleep, **kw)


async def test_good_server_passes_level_2():
    r = await run(FakeServer())
    assert r.passed, r.text()
    assert r.level == 2
    assert any(
        c.name == "tickets survive a server restart" and c.status == "skip"
        for c in r.checks
    )


async def test_unknown_ticket_reported_pending_fails():
    r = await run(FakeServer(unknown="pending"))
    assert not r.passed
    assert [c for c in r.checks if c.name == "unknown ticket → failed"][
        0
    ].status == FAIL


async def test_synonym_status_is_a_warning_not_a_failure():
    r = await run(FakeServer(status_word="completed"))
    assert r.passed
    assert any(c.status == WARN and "synonym" in c.detail for c in r.checks)


async def test_done_without_result_fails():
    r = await run(FakeServer(result=False))
    assert not r.passed
    assert [c for c in r.checks if c.name == "done carries a result"][0].status == FAIL


async def test_never_finishing_ticket_times_out():
    t = iter(range(0, 10_000, 10))
    r = await run_checks(
        FakeServer(polls_until_done=10**9),
        "fake",
        "start_job",
        {},
        timeout_s=30,
        sleep=_nosleep,
        now=lambda: float(next(t)),
    )
    assert not r.passed and any(
        "no terminal response within 30s" in c.detail for c in r.checks
    )


async def test_poll_deadline_cancels_in_flight_check():
    cancelled = asyncio.Event()

    class HungCheck(FakeServer):
        async def call(self, tool, args):
            if tool != "check_ticket":
                return await super().call(tool, args)
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

    r = await asyncio.wait_for(run(HungCheck(), timeout_s=0.05), timeout=1)
    assert cancelled.is_set()
    assert r.terminal is None
    assert {c.name: c.status for c in r.checks}["ticket reaches done/failed"] == FAIL


async def test_poll_deadline_clamps_sleep_and_does_not_poll_again():
    t = 0.0
    sleeps = []

    async def advance(s):
        nonlocal t
        sleeps.append(s)
        t += s

    server = FakeServer(poll_interval=5)
    r = await run_checks(
        server, "fake", "start_job", {}, timeout_s=2, now=lambda: t, sleep=advance
    )
    assert not r.passed and r.terminal is None
    assert sleeps == [2]
    assert server.tickets["T-1"]["polls"] == 1


async def test_poll_deadline_rejects_late_terminal_response():
    t = 0.0

    class LateCheck(FakeServer):
        async def call(self, tool, args):
            nonlocal t
            if tool == "check_ticket":
                t += 3
            return await super().call(tool, args)

    r = await run(LateCheck(polls_until_done=1), timeout_s=2, now=lambda: t)
    assert not r.passed and r.terminal is None


async def test_terminal_recheck_cannot_hang_after_the_ticket_finishes():
    class HungRecheck(FakeServer):
        async def call(self, tool, args):
            if tool == "check_ticket" and self.tickets["T-1"]["polls"]:
                await asyncio.Future()
            return await super().call(tool, args)

    r = await asyncio.wait_for(
        run(HungRecheck(polls_until_done=1), timeout_s=0.05), timeout=1
    )
    assert r.terminal["status"] == "done"
    assert {c.name: c.status for c in r.checks}["terminal state is stable"] == FAIL


async def test_terminal_start_cannot_return_to_pending():
    r = await run(FakeServer(start_status="done"))
    assert {c.name: c.status for c in r.checks}["terminal state is stable"] == FAIL


@pytest.mark.parametrize(
    ("status", "terminal", "recheck", "expected"),
    [
        ("failed", {"error": "failed once"}, {"error": "failed once"}, PASS),
        ("failed", {"error": "failed once"}, {"error": "different reason"}, FAIL),
        ("failed", {"error": "failed once"}, {}, FAIL),
        ("done", {"result": None}, {}, FAIL),
        ("done", {"result": None}, {"result": None}, PASS),
        ("done", {"result": 42}, {"result": 42, "error": "irrelevant"}, PASS),
    ],
)
async def test_terminal_comparison_is_status_specific(
    status, terminal, recheck, expected
):
    class ChangingTerminal(FakeServer):
        async def call(self, tool, args):
            res = await super().call(tool, args)
            if tool == "check_ticket" and args["ticket_id"] == "T-1":
                fields = terminal if self.tickets["T-1"]["polls"] == 1 else recheck
                return CallResult(False, {"status": status, **fields})
            return res

    r = await run(ChangingTerminal(polls_until_done=1, cancel=False))
    assert {c.name: c.status for c in r.checks}["terminal state is stable"] == expected


@pytest.mark.parametrize("error", [None, "", "  ", {"reason": "oops"}])
async def test_failed_ticket_requires_human_readable_error(error):
    class Failed(FakeServer):
        async def call(self, tool, args):
            if tool == "check_ticket":
                return CallResult(False, {"status": "failed", "error": error})
            return await super().call(tool, args)

    r = await run(Failed(cancel=False))
    assert {c.name: c.status for c in r.checks}["failed carries an error"] == FAIL


@pytest.mark.parametrize(
    "start_echo, check_echo", [(True, True), (False, True), (True, False)]
)
async def test_continuation_must_echo_on_start_and_check(start_echo, check_echo):
    class ContinuationServer(FakeServer):
        async def call(self, tool, args):
            res = await super().call(tool, args)
            if tool == "start_job" and "continuation" in args:
                marker = args["continuation"]
                self.tickets[res.data["ticket_id"]]["continuation"] = marker
                if start_echo:
                    res.data["continuation"] = marker
            elif (
                tool == "check_ticket"
                and check_echo
                and (ticket := self.tickets.get(args["ticket_id"]))
            ):
                if "continuation" in ticket:
                    res.data["continuation"] = ticket["continuation"]
            return res

    r = await run(ContinuationServer(), check_continuation=True)
    checks = {c.name: c.status for c in r.checks if c.level == 0}
    assert checks["start returns continuation verbatim"] == (
        PASS if start_echo else FAIL
    )
    assert checks["check returns continuation verbatim"] == (
        PASS if check_echo else FAIL
    )
    assert r.passed == (start_echo and check_echo)
    assert r.level == 2


async def test_level_1_only_without_cancel_and_missing_poll_interval_warns():
    r = await run(FakeServer(cancel=False, poll_interval=None))
    assert r.passed and r.level == 1
    assert any(c.name == "poll_interval_s given" and c.status == WARN for c in r.checks)


async def test_missing_start_tool_and_bad_ticket():
    r = await run_checks(FakeServer(), "fake", "start_nothing", {}, sleep=_nosleep)
    assert not r.passed and "start_nothing" in r.checks[0].name

    class BadId(FakeServer):
        async def call(self, tool, args):
            if tool == "start_job":
                return CallResult(
                    False, {"ticket_id": "has spaces!", "status": "pending"}
                )
            return await super().call(tool, args)

    r = await run(BadId())
    assert not r.passed and any(
        c.name == "ticket_id present and well-formed" and c.status == FAIL
        for c in r.checks
    )


async def test_text_and_json_reports():
    r = await run(FakeServer())
    assert "ticket convention v1.2" in r.text()
    assert "conforms to level 2" in r.text()
    d = r.as_dict()
    assert d["passed"] and d["level"] == 2 and d["checks"][0]["status"] == PASS
