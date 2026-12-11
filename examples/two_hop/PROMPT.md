# two-hop: orchestrator prompt

Give this prompt to an agent connected to `taskparking`. TaskParking must
be able to reach `slow-experiment` as an upstream; the agent doesn't need
to connect to it directly. See the [manual smoke test](../../CONTRIBUTING.md#manual-mcp-tasks-smoke-test)
if you're starting the server and agent yourself.

The point: after the wake, the agent must *use* the result (write it to a
file). The smoke test asserts the file, so a bad handoff note fails the test
even if the waker fired.

## Prompt

---

You have a TaskParking MCP server. Use its `call` tool to reach the
`slow-experiment` upstream.

Task: measure experiment "alpha" and record its value.

1. Call `taskparking.call` with server="slow-experiment", tool="run_experiment",
   args={"name": "alpha", "seconds": 90}. Include a `handoff` note using the
   TaskParking template. In the note's "What to do per outcome" section say:
   success → write the JSON result to `./alpha.result.json` in this directory
   and print "RECORDED <value>".
2. If the reply says `parked: true`, say "Parked as <id>" and STOP. Do not
   poll. You will be resumed. If the call fails, report the error; don't
   substitute a timer park.
3. When resumed, call `taskparking.resume` with the id, do what the note says,
   and read `./alpha.result.json` back to verify it contains the result.
