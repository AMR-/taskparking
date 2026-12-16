"""Exercise a hosted TaskParking's MCP endpoint the way a cloud agent would.

    uv run python examples/hosted/check_hosted.py https://tp.example.com/mcp [tp_ALICE... [tp_BOB...]]

Signs in with an API token, shows who you are, parks a webhook park,
completes it through its webhook_url, resumes it, and (with a second token)
checks that the other user can't see it. Exits non-zero on the first problem.
If you omit the token, the script prompts for it without echoing your input.
"""

from __future__ import annotations

import asyncio
import getpass
import json
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

from fastmcp import Client
from fastmcp.exceptions import ToolError

from taskparking.stdwebhooks import new_message_id, signed_headers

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


def complete_park(url: str, secret: str | None) -> int:
    completion = {"status": "done", "result": {"ok": True}}
    if secret:
        message_id = new_message_id()
        body = json.dumps({
            "eventId": message_id,
            "name": "ticket.finished",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": completion,
        }).encode()
        headers = signed_headers(secret, message_id, body)
    else:
        body = json.dumps(completion).encode()
        headers = {"Content-Type": "application/json"}
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        exc.close()
        raise SystemExit(f"FAIL: completion webhook returned HTTP {exc.code}.") from None
    except (urllib.error.URLError, TimeoutError):
        raise SystemExit("FAIL: could not reach the completion webhook. Check [hosted].public_url.") from None


async def wait_for_result(client: Client, parked_id: str) -> dict:
    try:
        async with asyncio.timeout(15):
            while True:
                result = data(await client.call_tool("resume", {"parked_id": parked_id}))
                if result["status"] not in {"waiting", "waking"}:
                    return result
                await asyncio.sleep(0.25)
    except TimeoutError:
        raise SystemExit(f"FAIL: {parked_id} did not finish within 15 seconds of the webhook POST.") from None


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
        print("parked:", pid)
        if not hook:
            raise SystemExit("FAIL: no completion webhook URL. Check [hosted].public_url.")
        print("webhook:", await asyncio.to_thread(complete_park, hook, out.get("webhook_secret")))
        res = await wait_for_result(c, pid)
        if res["status"] != "done" or res.get("result") != {"ok": True}:
            raise SystemExit(f"FAIL: {pid} ended with status {res['status']!r} or an unexpected result.")
        print("resume: done", res["result"])
    if other:
        async with Client(url, auth=other) as c:
            other_status = data(await c.call_tool("parking_status", {}))
            if all(other_status["you"][key] == st["you"][key] for key in ("tenant", "user")):
                raise SystemExit("FAIL: the isolation check needs a token for a different account.")
            try:
                await c.call_tool("resume", {"parked_id": pid})
            except ToolError as exc:
                if f"no park {pid!r}" not in str(exc):
                    raise SystemExit("FAIL: the isolation check returned an unexpected tool error.") from None
            else:
                raise SystemExit("FAIL: the second user could read the first user's park.")
            print("second user can't see it: OK")
    print("OK")


if __name__ == "__main__":
    if not 2 <= len(sys.argv) <= 4:
        raise SystemExit(__doc__)
    token = sys.argv[2] if len(sys.argv) >= 3 else getpass.getpass("TaskParking API token: ")
    if not token:
        raise SystemExit("A TaskParking API token is required.")
    asyncio.run(main(sys.argv[1], token, sys.argv[3] if len(sys.argv) > 3 else None))
