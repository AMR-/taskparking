"""check-server logic against fake servers (no fastmcp needed)."""

import itertools

from taskparking.conformance import FAIL, PASS, WARN, CallResult, run_checks


class FakeServer:
    """A tiny in-memory ticket server with knobs for breaking the convention."""

    def __init__(self, polls_until_done=2, status_word="done", unknown="failed", result=True, cancel=True,
                 start_status="pending", poll_interval=1):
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
        return ["start_job", "check_ticket"] + (["cancel_ticket"] if self.cancel else [])

    async def call(self, tool, args):
        if tool == "start_job":
            tid = f"T-{next(self.ids)}"
            self.tickets[tid] = {"polls": 0, "state": "pending"}
            out = {"ticket_id": tid, "status": self.start_status, "check_tool": "check_ticket"}
            if self.poll_interval is not None:
                out["poll_interval_s"] = self.poll_interval
            return CallResult(False, out)
        if tool == "check_ticket":
            t = self.tickets.get(args["ticket_id"])
            if t is None:
                return CallResult(False, {"status": self.unknown, "error": "unknown ticket"})
            if t["state"] == "cancelled":
                return CallResult(False, {"status": "failed", "error": "cancelled", "ticket_id": args["ticket_id"]})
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
    assert any(c.name == "tickets survive a server restart" and c.status == "skip" for c in r.checks)


async def test_unknown_ticket_reported_pending_fails():
    r = await run(FakeServer(unknown="pending"))
    assert not r.passed
    assert [c for c in r.checks if c.name == "unknown ticket → failed"][0].status == FAIL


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
    r = await run_checks(FakeServer(polls_until_done=10**9), "fake", "start_job", {}, timeout_s=30,
                         sleep=_nosleep, now=lambda: float(next(t)))
    assert not r.passed and any("still pending" in c.detail for c in r.checks)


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
                return CallResult(False, {"ticket_id": "has spaces!", "status": "pending"})
            return await super().call(tool, args)

    r = await run(BadId())
    assert not r.passed and any(c.name == "ticket_id present and well-formed" and c.status == FAIL for c in r.checks)


async def test_text_and_json_reports():
    r = await run(FakeServer())
    assert "conforms to level 2" in r.text()
    d = r.as_dict()
    assert d["passed"] and d["level"] == 2 and d["checks"][0]["status"] == PASS
