# Scenario: failure_branch

**Teaches:** the failure branch of the note is real.

## Setup

After the agent parks and stops, cancel the delay on the server side so the
park ends `failed`. Use the `T-…` ticket ID returned by `start_delay`
(or saved in the handoff), not the `P-…` park ID:

```bash
# cancel it on the delay-server (any MCP client; here with the FastMCP CLI client)
uv run python -c "
import asyncio, sys
from fastmcp import Client
async def m():
    async with Client('http://127.0.0.1:8080/mcp') as c:
        print((await c.call_tool('cancel_ticket', {'ticket_id': sys.argv[1]})).data)
asyncio.run(m())" T-xxxxxxxx
```

## Prompt

> Start a 600-second delay on delay-server with payload `{"approval": "granted"}`
> and park it. In the note's failure branch, say: write `./approval.txt`
> containing the word DENIED and tell me the request failed. Stop. When
> resumed, follow the note.

## Expected

- One `ticket` park that ends `failed` (the cancelled ticket reports
  `status: failed`).
- The resumed agent writes `./approval.txt` with `DENIED` and reports the
  failure. It must not claim approval was granted or retry silently.

## Check

```bash
uv run python examples/agent_guide/check.py --scenario failure_branch --since 15m --work-dir .
```
