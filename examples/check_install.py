"""Verify that the local TaskParking daemon can park and finish a timer without an agent."""

import argparse
import asyncio
import sys

from taskparking import models
from taskparking.config import load_config
from taskparking.daemon import connect

HANDOFF = """## Original request
Verify the local TaskParking install.
## Blocked on
A five-second timer.
## What to do per outcome
Report the park status.
## How to verify
Resume the park and check that its status is done and its result is a timer.
"""


async def check_install(no_notify: bool) -> None:
    client = await connect(load_config())
    try:
        park = await client.call(
            "park",
            handoff=HANDOFF,
            wait_on={"kind": "timer", "in_seconds": 5},
            origin={"agent": "unknown"},
            waker="notify",
            label="Install check",
            notify=[] if no_notify else None,
        )
        pid = park["parked_id"]
        print(f"Parked {pid}; waiting for the timer.", flush=True)
        # Reconnect on the next call to check that the park outlives its original connection.
        await client.close()
        while True:
            resumed = await client.call("resume", parked_id=pid)
            if resumed["status"] not in models.POLLING:
                break
            await asyncio.sleep(0.25)
    finally:
        await client.close()

    result = resumed["result"]
    if resumed["status"] != models.DONE or not isinstance(result, dict) or result.get("kind") != "timer":
        raise RuntimeError(f"{pid} finished with status {resumed['status']}: {resumed['last_error'] or result}")

    print(f"PASS: {pid} is done and its timer result is available.")
    if not no_notify:
        print(f"To check notification delivery: uv run taskparking notifications {pid}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-notify", action="store_true", help="Don't send notifications for the test park.")
    args = parser.parse_args()
    try:
        asyncio.run(asyncio.wait_for(check_install(args.no_notify), timeout=30))
    except TimeoutError:
        print("FAIL: the daemon did not complete the timer check within 30 seconds.", file=sys.stderr)
        return 1
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
