"""Exercise a hosted TaskParking's MCP endpoint the way a cloud agent would.

    uv run python examples/hosted/check_hosted.py https://tp.example.com/mcp tp_ALICE... [tp_BOB...]

Signs in with an API token, shows who you are, parks a webhook park,
completes it through its webhook_url, resumes it, and (with a second token)
checks that the other user can't see it. Exits non-zero on the first problem.
"""

from __future__ import annotations

import asyncio
import json
import sys
import urllib.request

from fastmcp import Client

NOTE = """## Original request
Check that hosted TaskParking works.
## Done so far
Parked a test webhook park.
## Where the work lives
examples/hosted/check_hosted.py
## Blocked on
the webhook POST this script sends
## What to do per outcome
- success: print the result
- failure / no answer: report it
## How to verify
the script prints OK
"""


def data(res):
    d = getattr(res, "data", None)
    return d if d is not None else res.structured_content


async def main(url: str, token: str, other: str | None) -> None:
    async with Client(url, auth=token) as c:
        tools = sorted(t.name for t in await c.list_tools())
        print("tools:", ", ".join(tools))
        st = data(await c.call_tool("parking_status", {}))
        print("signed in as:", json.dumps(st["you"]))
        print("wakers:", st["wakers"], "contacts:", st["contacts"])
        out = data(await c.call_tool("park", {"handoff": NOTE, "wait_on": {"kind": "webhook"},
                                              "label": "Hosted check", "notify": ["log"]}))
        pid, hook = out["parked_id"], out.get("webhook_url")
        print("parked:", pid, "webhook_url:", hook)
        if not hook:
            raise SystemExit("no webhook_url: is [hosted].public_url set?")
        req = urllib.request.Request(hook, data=json.dumps({"status": "done", "result": {"ok": True}}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            print("webhook:", r.status, r.read().decode())
        await asyncio.sleep(1)
        res = data(await c.call_tool("resume", {"parked_id": pid}))
        print("resume:", res["status"], res["result"])
        assert res["status"] == "done" and res["result"] == {"ok": True}, res
    if other:
        async with Client(url, auth=other) as c:
            r = await c.call_tool("resume", {"parked_id": pid}, raise_on_error=False)
            assert r.is_error, "the second user could read the first user's park!"
            print("second user can't see it: OK")
    print("OK")


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    asyncio.run(main(sys.argv[1], sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else None))
