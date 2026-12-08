"""hello-long-running-task-agent: the reference TaskParking-compatible server.

Built with `taskparking-server`, so from one function it offers:
  ask_expert          (task=True, for Tasks-capable hosts)
  start_ask_expert    (ticket; for TaskParking's side-by-side path and plain hosts)
  check_ticket / cancel_ticket

If the process that started a ticket dies (its agent session closed), the
`recover` hook lets any other instance, such as TaskParking's daemon copy,
finish it on schedule.

The "expert" answers after `delay_s` seconds (default 120 so a direct call
crosses the ~60 s tool timeout; tests pass 1). Set AUTH_REQUIRED=1 to make it
demand interactive auth, which fails fast under TASKPARKING_WATCHER=1 and
drives TaskParking's blocked_auth path.

Run:  uv run python examples/hello_long_running_task_agent/server.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import time

from fastmcp import FastMCP
from taskparking_server import Parkable, require_noninteractive

mcp = FastMCP("hello-long-running-task-agent", instructions="Routes questions to a (simulated) coworker. Answers take a while.")


async def recover(ticket, parkable):
    """The process that started this ticket is gone (e.g. its Claude Code session closed).

    A real help-desk server would re-check the Slack thread here. The simulation knows the coworker
    answers `delay_s` after the question was asked, so any process can finish the job."""
    if ticket.tool != "ask_expert":
        parkable.store.finish(ticket.id, status="failed", error=f"cannot recover {ticket.tool}")
        return
    due = ticket.created_at + int(ticket.args.get("delay_s", 120))

    async def finish_when_due():
        await asyncio.sleep(max(0.0, due - time.time()))
        return _answer(ticket.args["question"])

    parkable.run_in_background(ticket, finish_when_due())


parkable = Parkable(mcp, store_path=os.environ.get("HELLO_LRTA_DB", "~/.hello-long-running-task-agent/tickets.sqlite"),
                    recover=recover)

ANSWERS = {
    "deploy": "Deploys go through the `release` GitHub Action; tag v* and it runs. Ask Priya for the prod approval.",
    "vpn": "Use the split-tunnel profile; the full-tunnel one breaks Docker DNS.",
}


def _maybe_auth() -> None:
    if os.environ.get("AUTH_REQUIRED") == "1" and not os.environ.get("HELLO_LRTA_TOKEN"):
        require_noninteractive("Slack login")
        # interactive path would open a browser here
        raise RuntimeError("not authenticated: set HELLO_LRTA_TOKEN")


@parkable.tool(poll_interval_s=2)
async def ask_expert(question: str, delay_s: int = 120) -> dict:
    """Ask the right coworker `question`. Returns {"answer", "answered_by"} after they reply."""
    _maybe_auth()
    await asyncio.sleep(delay_s)
    return _answer(question)


def _answer(question: str) -> dict:
    key = next((k for k in ANSWERS if k in question.lower()), None)
    if key is None:
        return {"answer": None, "answered_by": None, "status": "no_answer",
                "note": "nobody on the team knew; try rephrasing"}
    return {"answer": ANSWERS[key], "answered_by": "priya@example.com"}


if __name__ == "__main__":
    if "--http" in sys.argv:
        port = int(sys.argv[sys.argv.index("--http") + 1])
        mcp.run(transport="http", host="127.0.0.1", port=port)
    else:
        mcp.run(transport="stdio")
