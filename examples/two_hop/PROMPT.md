# two-hop: orchestrator prompt

Give this prompt to an agent that has both `taskparking` and
`slow-experiment` (or `hello-long-running-task-agent`) configured as MCP servers. The
smoke scripts under `examples/smoke/` do exactly that.

The point: after the wake, the agent must *use* the result (write it to a
file). The smoke test asserts the file, so a bad handoff note fails the test
even if the waker fired.

---

You have two MCP servers: `taskparking` and `slow-experiment`.

Task: measure experiment "alpha" and record its value.

1. Call `taskparking.call` with server="slow-experiment", tool="run_experiment",
   args={"name": "alpha", "seconds": 90}. Include a `handoff` note using the
   TaskParking template. In the note's "What to do per outcome" section say:
   success → write the JSON result to `./alpha.result.json` in this directory
   and print "RECORDED <value>".
2. If the reply says `parked: true`, say "Parked as <id>" and STOP. Do not
   poll. You will be resumed.
3. When resumed, call `taskparking.resume` with the id, do what the note says,
   and run the verification: `cat ./alpha.result.json`.
