# taskparking

TaskParking persists an agent's handoff and a wait condition so the session
can close. The daemon then watches for completion and notifies you or starts
the configured wake.

- [`taskparking serve`](../../docs/DEPLOYMENT.md#4-register-with-your-agents)
  exposes the MCP tools to an agent.
- [`taskparking daemon`](../../docs/DEPLOYMENT.md#5-run-the-daemon) owns the
  store and runs waits and wakes. It can also serve [hosted clients](../../docs/HOSTED.md).

Start with the [repository quick start](../../README.md#quick-start).
