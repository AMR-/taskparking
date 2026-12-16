# Contributing

Use this guide to verify an installation, test an agent integration, or
contribute changes. The automated suite does not require agent credentials.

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
  for sign-in and webhook completion (pass two test tokens to check user
  isolation). For provisioning and wake destinations, use the
  [loopback Admin API checks](docs/HOSTED.md#try-it-on-loopback).

## Running the tests

```bash
uv sync --frozen
uv run pytest -q
uv run ruff check .
```

Use `uv run pytest -q -k webhook` to filter by name, or
`uv run pytest -q -x --lf` to rerun failures and stop at the first one.

To include PostgreSQL cases, set `TASKPARKING_TEST_PG_DSN` to a **disposable
test database** (the tests clear its TaskParking tables), then run:

```bash
uv run --with 'psycopg[binary]' pytest -q
```

Without a DSN, PostgreSQL cases are skipped and the same store tests run on SQLite.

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

3. If that daemon is already running, stop it with `uv run taskparking stop`
   from the checkout. Start the foreground daemon in a separate terminal,
   with the Tasks extension loaded before the first upstream connection:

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

Use the [shared pytest fixtures](packages/taskparking/tests/conftest.py)
for an isolated daemon, a fake clock, and a recorded waker. Advance the
clock and call `daemon.tick()` instead of sleeping in tests.

Run the automated suite and Ruff before opening a pull request. Run
credentialed smoke tests separately when changing agent integration or wake behavior.
