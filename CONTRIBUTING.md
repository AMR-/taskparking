# Contributing

Use this guide to verify an installation, test an agent integration, or
contribute changes. The automated suite does not require agent credentials.

## Testing paths

- **Just installed?** Run the [local install check](docs/DEPLOYMENT.md#10-verify-the-install)
  to verify the daemon and a timer park without an agent.
- **Testing a change?** Run the [automated suite](#running-the-tests),
  with PostgreSQL if you're working on hosted storage.
- **Testing an agent?** Run the [real-agent smoke tests](#smoke-tests-with-real-agents).
  There is also a [manual MCP Tasks smoke test](#manual-mcp-tasks-smoke-test)
  for an existing, approved TaskParking registration.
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
uv sync --frozen --all-packages --all-extras
TASKPARKING_REQUIRE_TEST_PG=1 uv run --no-sync pytest -q -ra packages/taskparking/tests/test_store_backends.py
```

Without a DSN, PostgreSQL cases are skipped and the same store tests run on SQLite.
CI runs the workspace suite on Python 3.11 and 3.12 and tests both storage backends
against a disposable PostgreSQL service without backend skips.

## Checking distributions

Run `uv build --all-packages` to build the wheels and source archives. CI checks the
MIT notice in all four artifacts, installs the helper on its own, then installs the
core wheel and runs the timer check outside the checkout. Publish `taskparking-server`
first so the published `taskparking` wheel can resolve its dependency.

The hosted Dockerfile pins uv. The default build preserves existing mount behavior;
`docker build -f deploy/hosted/Dockerfile --target nonroot -t taskparking:nonroot .`
opts into UID/GID `10001:10001`. Use a fresh Docker volume or one already writable by
that UID/GID, with a readable mounted config. Neither target changes existing
mount ownership.

## Smoke tests with real agents

```bash
examples/smoke/claude_code.sh
examples/smoke/codex.sh
examples/smoke/opencode.sh
```

Each script:

1. Sets both `TASKPARKING_HOME` and `TASKPARKING_CONFIG` to fresh test paths.
   The test daemon has its own SQLite store, with upstream discovery disabled.
2. Uses the command waker and a 1 s tick, with no notifications. A missing
   agent session ID fails the test instead of resuming the most recent session.
3. Registers only `taskparking` with the agent. The daemon starts the test
   upstream from its explicit `slow-experiment` config.
4. Runs the agent headless with the prompt from `examples/two_hop/PROMPT.md`.
   The agent should call `taskparking.call`, get `parked: true`, say
   "Parked as P-…" and exit.
5. Matches the reported ID to the one waiting Tasks park for this project
   and session, and checks that `alpha.result.json` does not yet exist.
6. Waits for the command wake to finish. Passes only when that park is
   `done`, and the parsed file and stored result both match the expected
   experiment name, seed, duration, and value.

Knobs:

| variable | default | meaning |
|---|---|---|
| `EXPERIMENT_SECONDS` | 90 | experiment length; > 60 so a plain call would time out |
| `WAKE_TIMEOUT` | 420 | seconds to wait for the result file |

On a verification failure the script prints the failing check and the recent
daemon and wake logs. The private temp directory is kept on success and
failure; its path is printed at the end.

Before you run them:

- **They spend tokens.** Two short agent runs per script.
- **Claude Code** requires `--restricted` (2.1.248 or later) and uses
  `dontAsk` for both hops. The first run has no built-in file or shell tools;
  the resumed run allows TaskParking `resume` and writes only the result path.
  An [exclusive managed MCP configuration](https://code.claude.com/docs/en/managed-mcp#exclusive-control-with-managed-mcpjson)
  blocks the test's temporary servers. The script reports `[smoke] BLOCKED`
  and exits nonzero without changing policy or retrying.
- **Codex** uses a read-only sandbox on the first hop and workspace-write on
  resume, with sandbox network access and escalations disabled. The script
  uses a private `CODEX_HOME` and removes its copied `auth.json` on exit.
- **OpenCode** uses isolated XDG directories and project-specific tool rules
  for supported v1 and v2 configs. V2 uses a standalone server. Supply test
  provider credentials via the environment; this script does not copy saved logins.
- These are agent-specific tool and workspace controls, not interchangeable
  OS sandboxes. Use approved test accounts. The checks do not certify every
  client version or prove what an agent did beyond the observed artifacts
  and park state.

Expected output on success:

```
[smoke] P-… is waiting; allowing 420s for the command wake.
[smoke] PASS: P-… completed its wake and recorded {"experiment": "alpha", "seed": 42, "value": 0.255521, "duration_s": 90}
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
