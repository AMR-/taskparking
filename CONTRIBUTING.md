# Contributing

TaskParking is about waiting for hours or days, but its tests run in
seconds. This page covers running them, the smoke tests with real agents,
and writing new tests.

## Testing paths

- **Just installed?** Run the [local install check](docs/DEPLOYMENT.md#10-verify-the-install)
  to verify the daemon and a timer park without an agent.
- **Testing a change?** Run the [automated suite](#running-the-tests),
  with PostgreSQL if you're working on hosted storage.
- **Testing an agent?** Run the [real-agent smoke tests](#smoke-tests-with-real-agents).
  If Claude Code blocks temporary MCP configs, use the
  [manual MCP Tasks smoke test](#manual-mcp-tasks-smoke-test).
  To check when an agent chooses to park and how it resumes, use the
  [agent scenarios](examples/agent_guide/README.md#running-a-scenario).
- **Testing hosted?** Use the [hosted MCP check](examples/hosted/check_hosted.py)
  for sign-in, webhook completion, and user isolation with two test tokens.

## Running the tests

```bash
uv sync                             # both packages, FastMCP and the test tools
uv run pytest -q                    # everything
uv run pytest -q -k webhook         # by keyword
uv run pytest -q packages/taskparking-server
uv run pytest -q -x --lf            # stop at first failure; rerun last failures
```

The Postgres store tests run only when `TASKPARKING_TEST_PG_DSN` points at
a database you can write to (for example
`postgresql://postgres:pw@localhost:5432/postgres`); otherwise they're
skipped. `uv sync` installs `pytest-asyncio`; without it, a fallback in
the root `conftest.py` still runs the async tests.

## Making time fast

Nothing in the tests waits for real hours:

- **Fake clock.** The daemon reads time only through `Clock`. Tests use
  `FakeClock` and call `clock.advance(seconds)`; timers and expiry fire
  immediately. (`TASKPARKING_CLOCK=fake:<epoch>` only helps in-process: a
  running daemon's fake clock can't be advanced from outside. For manual
  runs, use short real timers.)
- **Durations are arguments.** `run_experiment(seconds=…)`,
  `ask_expert(delay_s=…)`, `weather_at(…, now="2026-12-01")` (the oracle
  takes a pretend "today").
- **Fast polling.** Waits accept `poll_interval_s`; the example task
  servers report a 1 s poll interval.
- **Fake waker.** Records calls in memory instead of running anything;
  the `fake_waker` fixture exposes them.
- **Short daemon ticks.** `[daemon].tick_seconds = 1.0` in the smoke
  config.

So a "wait until Friday's forecast" scenario is a timer park,
`clock.advance(3 * 86400)`, one tick, and an assertion.

## Running the example servers

Each example is a normal MCP server you can run alone:

```bash
uv run python examples/slow_experiment/server.py              # stdio
uv run python examples/slow_experiment/server.py --http 8701  # Streamable HTTP at 127.0.0.1:8701/mcp
uv run python examples/hello_long_running_task_agent/server.py --http 8702
uv run python examples/oracle/server.py --http 8703
```

Poke them with a FastMCP client:

```python
import asyncio
from fastmcp import Client

async def main():
    async with Client("http://127.0.0.1:8702/mcp") as c:
        print([t.name for t in await c.list_tools()])
        t = (await c.call_tool("start_ask_expert", {"question": "how do deploys work", "delay_s": 3})).data
        print(t)
        await asyncio.sleep(4)
        print((await c.call_tool("check_ticket", {"ticket_id": t["ticket_id"]})).data)

asyncio.run(main())
```

Or point any MCP inspector at the HTTP URL. Useful variants:

- `AUTH_REQUIRED=1` on `hello_long_running_task_agent`: with `TASKPARKING_WATCHER=1`
  it fails fast (drives `blocked_auth`); without it, it errors asking for
  `HELLO_LRTA_TOKEN`.
- `HELLO_LRTA_DB=/tmp/x.sqlite` to use a scratch ticket store.
- `run_experiment(fail=true)` and `run_experiment_with_question` on
  `slow_experiment`.

## Smoke tests with real agents

```bash
examples/smoke/claude_code.sh
examples/smoke/codex.sh
examples/smoke/opencode.sh
```

Each script:

1. Creates a temp directory with its own `TASKPARKING_HOME`, so it starts
   a fresh daemon and never touches your real parks or config.
2. Sets the command waker as default and a 1 s tick.
3. Registers `taskparking` and `slow-experiment` with the agent for that
   directory only.
4. Runs the agent headless with the prompt from `examples/two_hop/PROMPT.md`.
   The agent should call `taskparking.call`, get `parked: true`, say
   "Parked as P-…" and exit.
5. Waits for the daemon to resume the agent's session; the resumed
   agent must write `alpha.result.json`.
6. **Passes only if that file appears.** So a vague handoff note fails
   the test even if the waker fired.

Knobs:

| variable | default | meaning |
|---|---|---|
| `EXPERIMENT_SECONDS` | 90 | experiment length; > 60 so a plain call would time out |
| `WAKE_TIMEOUT` | 420 | seconds to wait for the result file |

On failure the script prints the parks, the last 80 lines of the daemon
log and the wake logs. The temp directory is kept; its path is printed at
the end. Successful runs leave the directory too, so you can read the
wake logs.

Before you run them:

- **They spend tokens.** Two short agent runs per script.
- **They skip permission prompts** (`--dangerously-skip-permissions` for
  Claude Code; `sandbox_mode = "workspace-write"` and `approval_policy = "never"` in
  the isolated Codex config) because nobody is there to
  approve writing the result file. That's acceptable only because they run
  in a throwaway temp directory. Don't copy those flags into real configs.
- **Codex** gets an isolated `CODEX_HOME` with a copy of your
  `~/.codex/auth.json`.
- **Claude Code**: the resumed `claude --print --resume` session reads
  `.mcp.json` from the working directory; the script writes one there.
  An [exclusive managed MCP configuration](https://code.claude.com/docs/en/managed-mcp#exclusive-control-with-managed-mcpjson)
  blocks the test's temporary servers. The script reports `[smoke] BLOCKED`
  and exits nonzero without changing policy or retrying. Use the
  [manual MCP Tasks smoke test](#manual-mcp-tasks-smoke-test) on that machine.
- **OpenCode**: its headless flags differ between
  versions. If it parks but never resumes, check `wakes/*.log` and adjust
  `[wakers.command].opencode` (see the comments in `opencode.sh`).

Expected output on success:

```
[smoke] first run finished (should say 'Parked as P-...').
[ { "parked_id": "P-…", "status": "waiting", … } ]
[smoke] waiting up to 420s for /tmp/tp-smoke-…/alpha.result.json ...
[smoke] PASS: result recorded:
{"experiment": "alpha", "seed": 42, "value": 0.…, "duration_s": 90}
```

### Manual MCP Tasks smoke test

Use your existing, approved TaskParking MCP registration with a local
daemon and a working [`command` waker](docs/DEPLOYMENT.md#82-command-resume-the-agents-own-session).
You start the example server and the first agent session yourself; TaskParking
still has to resume the agent automatically. Claude does not need its own
`slow-experiment` registration or any temporary MCP config.

1. From the TaskParking checkout, start the example server and leave it running:

   ```bash
   uv run python examples/slow_experiment/server.py --http 8701
   ```

2. In the config used by your local daemon (`uv run taskparking config path`),
   add this upstream. If it already exists, update it to use the HTTP URL.

   ```toml
   [upstreams.slow-experiment]
   url = "http://127.0.0.1:8701/mcp"
   ```

3. If the daemon is already running, stop it with `uv run taskparking stop`
   from the checkout. Then start it in a separate terminal with the Tasks
   extension preloaded. This works around a startup issue where the first
   upstream connection can be opened before the extension is registered.

   ```bash
   uv run python -c 'import fastmcp_tasks; from taskparking.cli import main; raise SystemExit(main())' daemon --foreground
   ```

4. Use a test project with no old `alpha.result.json`. Allow the resumed agent
   to write and read that file in the project. Open the agent normally from
   that folder. Call `parking_status` and confirm `origin.cwd` is the test
   project and `upstreams` includes `slow-experiment`.
5. Paste the [two-hop prompt](examples/two_hop/PROMPT.md#prompt) and ask the
   agent to set `waker` to `command` on `taskparking.call`. It should return
   `parked: true` and a `P-…` ID. Exit the agent once it hands you the ID;
   leave the server and daemon running. Don't resume it by hand.
6. After about 90 seconds from the start of the experiment, plus time for
   polling and the headless agent run, check the exact park from the checkout
   with `uv run taskparking resume P-YOUR-ID`. **Pass:** the park has
   `wait_kind: "task"`, `upstream_server: "slow-experiment"`, and `status: "done"`,
   and `alpha.result.json` appeared in the test project with the park's JSON
   result. If the file is missing, check the wake log under `wakes/` in your
   `TASKPARKING_HOME` (normally `~/.taskparking`).

## Writing new tests

Fixtures in `packages/taskparking/tests/conftest.py`:

| fixture | gives you |
|---|---|
| `clock` | a `FakeClock` |
| `fake_waker` | records wakes in `fake_waker.calls` |
| `registry` | waker registry with `fake` and a silent `notify` (in production the `fake` waker exists only with `TASKPARKING_ENABLE_FAKE_WAKER=1`) |
| `cfg` | `Config` with an isolated `TASKPARKING_HOME`, discovery off, default waker `fake`, idle reaping immediate |
| `make_daemon(in_memory={...})` | a `Daemon` with no IPC or loop; pass FastMCP server objects to serve them in-memory as upstreams |
| `handoff`, `origin` | a valid note and an origin dict |

Pattern:

```python
async def test_my_case(make_daemon, clock, fake_waker, handoff, origin):
    d = make_daemon(in_memory={"srv": build_my_fastmcp_server()})
    out = await d.park(handoff, {"kind": "ticket", "server": "srv", "tool": "check_ticket",
                                 "args": {"ticket_id": "T-1"}, "poll_interval_s": 1}, origin=origin)
    clock.advance(2)
    assert await d.tick() == 1
    assert fake_waker.calls[0]["parked_id"] == out["parked_id"]
```

Call `d.tick()` yourself instead of running the daemon loop. For IPC-level
tests, start `Daemon.run()` as a task (see `test_ipc_kill_client.py`).

## Continuous integration

The test suite is suitable for every push:

```yaml
# .github/workflows/test.yml
name: test
on: [push, pull_request]
jobs:
  pytest:
    strategy:
      matrix: { os: [ubuntu-latest, macos-latest], python: ["3.11", "3.13"] }
    runs-on: ${{ matrix.os }}
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v5
        with: { python-version: "${{ matrix.python }}" }
      - run: uv sync
      - run: uv run pytest -q
```

Run the smoke tests nightly or by hand. It needs agent credentials as secrets and
costs tokens.
