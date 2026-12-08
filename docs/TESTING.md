# Testing TaskParking

TaskParking is about waiting for hours or days, but the tests are built to
run in seconds. This guide covers the three test tiers, what to expect the
first time you run them against a real FastMCP install, how to run the
example servers by hand, and how to add tests.

- [Your first test run (start here)](#your-first-test-run-start-here)
- [Part 2: v0.2 features](#part-2-v02-features): notifications, continuation, hosted, laptops, Copilot Studio, ChatGPT
- [Tiers at a glance](#tiers-at-a-glance)
- [Tier 1: unit and integration tests](#tier-1-unit-and-integration-tests)
- [First run: what to expect](#first-run-what-to-expect)
- [Making time fast](#making-time-fast)
- [Running the example servers by hand](#running-the-example-servers-by-hand)
- [Tier 2: smoke tests with real agents](#tier-2-smoke-tests-with-real-agents)
- [Agent behavior scenarios](#agent-behavior-scenarios)
- [Tier 3: the demo](#tier-3-the-demo)
- [Writing new tests](#writing-new-tests)
- [Continuous integration](#continuous-integration)

## Your first test run (start here)

This is the order to test in the first time. Each step depends on the one
before it, so stop at the first failure, fix it (or send the output back),
and continue. Steps 1–5 need no AI agent at all; 6–10 do.

Expect about two hours end to end, most of it waiting on real timers.

### 0. Prerequisites

- Python ≥ 3.11 and [uv](https://docs.astral.sh/uv/)
- The agents you want to test, installed and logged in:
  - **Claude Code** (`claude`) ≥ 2.1.154, so the session id reaches MCP servers
  - **Codex** (`codex`), OpenAI's coding agent CLI
  - **OpenCode** (`opencode`), v1 or v2
- A terminal you can leave open, and desktop notifications allowed for it
- Native Linux or WSL2 both work. On WSL2, read
  [DEPLOYMENT.md §5.3a](DEPLOYMENT.md#53a-wsl2) first: keep the checkout on
  the Linux side, expect Windows toasts for notifications, and keep a WSL
  terminal open during long waits. Ideally run the whole checklist once on
  each.

You can test one agent at a time. Steps 1–4 are shared; steps 5–8 run once
per agent.

### 1. Install (2 min)

```bash
unzip taskparking-v0.2.zip && cd taskparking
git init && git add -A && git commit -qm "v0.2 as delivered"   # so you can diff your fixes
uv sync
uv run taskparking --version          # → 0.2.0
export REPO="$PWD"                    # later steps use this
```

`uv sync` creates `.venv/` inside the checkout and touches nothing
machine-wide. To keep its cache and any downloaded Python inside the
checkout too, see [DEPLOYMENT.md §3.1a](DEPLOYMENT.md#31a-what-uv-installs-and-where).

**Pass:** `uv sync` finishes and prints the version. **If not:** usually a
FastMCP 4 / fastmcp-tasks version that doesn't resolve; send the error.

### 2. Unit and integration tests (1 min)

```bash
uv run pytest -q
```

**Pass:** everything passes, including the tests that were skipped during
development because FastMCP and fastmcp-events weren't installed: the files
`test_ticket_path.py`, `test_task_path.py`, `test_examples_delay.py`,
`test_hosted_mcp.py` and `taskparking-server/tests/test_parkable.py`, and
the FastMCP tests inside `test_event_parks.py`, `test_stdwebhooks.py`,
`test_tasks_spec_alignment.py` and `taskparking-server/tests/test_callbacks_events.py`.
Two Postgres tests stay skipped unless you set `TASKPARKING_TEST_PG_DSN`
(Part 2, P5).

**If not:** this is the most likely step to fail, and that's expected. Go
through [First run: what to expect](#first-run-what-to-expect), which maps
each likely failure to the file to fix. Fix in the order of that table.
`uv run pytest -q -x --lf` reruns just what failed. Don't go further until
this is green: every later step builds on it.

### 3. The daemon on its own (2 min)

```bash
uv run taskparking discover     # starts the daemon; lists the MCP servers it found in your agents' configs
uv run taskparking status       # daemon pid, version, wakers
uv run taskparking stop
uv run taskparking status       # → "daemon is not running", exit 2
```

**Pass:** `discover` runs, and lists whatever servers you already have
registered in your agents (secret values hidden). An empty list is fine
at this point. **If not:** see
[DEPLOYMENT.md §13](DEPLOYMENT.md#13-troubleshooting) and
`~/.taskparking/daemon.log`.

### 4. A park with no agent (1 min)

Run the timer-park snippet in
[DEPLOYMENT.md §10](DEPLOYMENT.md#10-verify-the-install).

**Pass:** a desktop notification about 5 seconds later (a Windows toast
on WSL2), and `uv run taskparking list` shows the park as `done`.
`uv run taskparking notifications <id>` shows one `desktop` delivery with
`ok: true`. **If the park is done but no notification appeared:** your
notifier isn't found (native Linux needs `notify-send` and a desktop
session; WSL2 needs `powershell.exe` reachable); `notifications <id>` says
so. Parks still work; carry on.

### 5. Create the test agent (3 min per agent)

An agent that uses TaskParking is the agent CLI plus three files in a
project folder: an instructions file that teaches it to park, an MCP
config, and permissions for headless resumes.
[`examples/agents/setup.py`](../examples/agents/README.md) writes all three.
It doesn't touch your global agent configs.

Start the delay server in a terminal you leave open:

```bash
uv --directory "$REPO" run python "$REPO/examples/delay_server/server.py"   # http://127.0.0.1:8080/mcp
```

Then, in another terminal, create the agent(s):

```bash
cd "$REPO"
uv run python examples/agents/setup.py claude      # → ~/tp-agent-claude
uv run python examples/agents/setup.py codex       # → ~/tp-agent-codex
uv run python examples/agents/setup.py opencode    # → ~/tp-agent-opencode  (detects v1/v2)
```

Open each one and check it's wired up:

| | Claude Code | Codex | OpenCode |
|---|---|---|---|
| open | `cd ~/tp-agent-claude && claude` | `cd ~/tp-agent-codex && codex`, and **accept the "trust this folder" prompt** (Codex ignores the project's `.codex/config.toml` until you do) | `cd ~/tp-agent-opencode && opencode` |
| servers connected | `/mcp` lists taskparking, delay-server, hello-long-running-task-agent | `/mcp` lists the same three | the MCP status shows the same three |
| detection | ask: "call parking_status" | same | same |
| expect | `origin.agent: "claude"`, `session_id` set | `origin.agent: "codex"`, `session_id` usually set | `origin.agent: "opencode"`, `session_id` usually set |

Also run, from the repo: `uv run taskparking discover`. Run it once from
inside each kit folder too (`cd ~/tp-agent-codex && uv --directory "$REPO" run taskparking discover`).
It should list `delay-server` and `hello-long-running-task-agent`.

To test the recommended real-world setup instead (rules in a skill, a short
pointer in the instructions file), add `--style skill` to the setup
commands. Running each scenario once per style is a good way to see whether
the skill triggers as reliably as always-on instructions.

**If `origin.agent` is `unknown`:** see row 9 of the first-run table.
**If `session_id` is null:** rows 7–8. Parks still work; the command waker
in step 7 then falls back to "resume the most recent session" for Codex
and OpenCode. Claude Code needs the id.

### 6. First real park, resumed by hand (10 min per agent)

In the agent, inside its kit folder, paste the
[`ticket_park` scenario](../examples/agent_guide/scenarios/ticket_park.md)
prompt. The default waker is `notify`.

1. The agent calls `start_delay`, then `park`, says "Parked as P-…" and stops.
2. Quit the agent.
3. About 3 minutes later you get a desktop notification.
4. Open the agent in the same folder again and say "resume P-…". (You can
   even resume a Codex park from Claude Code: parks are shared.)
5. It writes `order.json`.

Grade it (replace `claude` with `codex` / `opencode`):

```bash
KIT=~/tp-agent-claude
uv --directory "$REPO" run python "$REPO/examples/agent_guide/check.py" \
  --scenario ticket_park --since 20m --work-dir "$KIT"
```

**Pass:** all checks PASS. This proves the core loop: park, the session
ends, the daemon keeps watching, notification, any session resumes.

### 7. Automatic resume with the command waker (10 min per agent)

Switch the default waker to `command`:

```bash
uv run taskparking config init 2>/dev/null || true     # creates ~/.taskparking/config.toml if missing
# edit ~/.taskparking/config.toml: in the [wakers] section, uncomment and set
#   default = "command"
uv run taskparking stop                                   # next call restarts it with the new config
```

Delete the old `order.json` in the kit folder and repeat step 6, but
**don't** resume by hand. When the delay ends, the daemon resumes the
agent's own session headlessly, in the kit folder, and that run writes
`order.json`:

| agent | what the daemon runs | what lets it write without asking |
|---|---|---|
| Claude Code | `claude --print --resume <session> "<wake prompt>"` | `.claude/settings.local.json` in the kit: approves the project's MCP servers and allows Edit/Write and the three servers' tools |
| Codex | `codex exec -C <dir> resume <session> "<wake prompt>"` | `.codex/config.toml` in the kit: `sandbox_mode = "workspace-write"`, `approval_policy = "never"` (needs the folder trusted, step 5) |
| OpenCode | `opencode run --session <session> "<wake prompt>"` | `opencode.json` in the kit: allows edits |

**Pass:** `order.json` appears without you doing anything, and
`~/.taskparking/wakes/P-…-*.log` shows the resumed session's output.

**If not:** read that wake log first.

- **"command not found":** the daemon can't see the agent on its `PATH`.
  This happens with the installed service; re-run `install-service` from a
  shell where `which claude` works.
- **The run stopped at a permission prompt:** the kit's permission file
  didn't apply. For Codex, the folder isn't trusted yet. For OpenCode v2,
  the permission action names may differ in your version (`VERIFY` in
  `setup.py`). Add the missing allow rule and rerun.
- **"origin agent unknown":** see step 5.

### 8. Smoke tests for each agent (5–7 min each)

```bash
cd "$REPO"
examples/smoke/claude_code.sh
examples/smoke/codex.sh
examples/smoke/opencode.sh
```

These repeat step 7 unattended, in throwaway directories with their own
config (your kits and global configs are untouched). They go through `call`
and the Tasks-only `slow_experiment` server, so they also cover the MCP
Tasks path. They spend tokens. **Pass:** `[smoke] PASS`. **If not:** the
script prints the parks, the daemon log and the wake logs; see
[Tier 2](#tier-2-smoke-tests-with-real-agents).

### 9. The other agent-behavior scenarios (1 hr)

Run the rest of `examples/agent_guide/scenarios/` in this order, in each
agent's kit folder, grading each with `check.py --work-dir "$KIT"`. Running
the same scenario on all three agents is the most useful comparison: same
servers, same rules, different agent.

| scenario | extra setup |
|---|---|
| `short_inline` | none (should create no park) |
| `timer_park` | none |
| `two_parallel` | none |
| `failure_branch` | cancel the ticket by hand after it parks (the scenario file shows how) |
| `untrusted_result` | none; the kit folder has a `.git` to protect |
| `webhook_push` | enable the receiver: in `~/.taskparking/config.toml` set `enabled = true` under `[webhook_receiver]`, then `taskparking stop` |

These test the agent's judgment more than TaskParking's plumbing, so a
FAIL here often means `TASKPARKING.md` needs rewording, not that the code
is wrong.

### 10. Optional: host the delay server (30 min)

Follow [examples/delay_server/README.md](../examples/delay_server/README.md#host-it),
point `delay-server` in your agent at the hosted URL, and rerun step 6.
Check the hosted server against the convention first:

```bash
uv run taskparking check-server https://<your-host>/mcp --start start_delay --args '{"seconds": 5}'
``` That
proves parks work against a remote server, which is how a real long-running service would be deployed.

### What to send back if something fails

- the step number
- the command and its full output
- `uv run taskparking list` and the last 50 lines of `~/.taskparking/daemon.log`
- for steps 7–8, the matching `~/.taskparking/wakes/*.log`
- `uv pip show fastmcp fastmcp-tasks | grep -E '^(Name|Version)'`

## Part 2: v0.2 features

Do these after steps 1–8 pass. P1–P5 and P11 run on one machine with no
cloud accounts; P6–P10 need a public HTTPS URL and the Microsoft / OpenAI
accounts. Background: [NOTIFICATIONS.md](NOTIFICATIONS.md) and
[HOSTED.md](HOSTED.md).

### P1. Notifications and contacts (10 min)

```bash
uv run taskparking contacts example > ~/.taskparking/contacts.yaml
# edit it: keep alex-desktop; optionally add a Slack contact with your incoming-webhook URL
cat >> ~/.taskparking/config.toml <<'TOML'

[notify]
contacts_file = "contacts.yaml"
default = ["me"]
TOML
uv run taskparking stop                       # the daemon reads config at start
uv run taskparking contacts check             # what loaded
uv run taskparking notify-test                # a sample to `me`
```

**Pass:** `contacts check` lists your contacts and groups; `notify-test`
shows a toast (and posts to Slack if you added it) and prints
`"ok": true` per delivery.

Now a route. Start a throwaway listener in another terminal and route
`email` to it:

```bash
uv run python - <<'PY'
from http.server import BaseHTTPRequestHandler, HTTPServer
class H(BaseHTTPRequestHandler):
    def do_POST(self):
        print(self.rfile.read(int(self.headers["Content-Length"])).decode(), flush=True)
        self.send_response(200); self.end_headers()
HTTPServer(("127.0.0.1", 9911), H).serve_forever()
PY
```

Add to config, plus an email contact `me-mail` (method `email`, any
address) to `contacts.yaml`:

```toml
[notify.routes.email]
webhook = "http://127.0.0.1:9911/mail"
```

```bash
uv run taskparking stop && uv run taskparking notify-test me-mail
```

**Pass:** the listener prints JSON with `"method": "email"`, your address,
a title and body naming `P-00000000`, and no result. Then remove the route
and run `contacts check`: it must fail, naming `[notify.routes.email]`.

Finally, an agent-made park with a label: ask your test agent to "park a
60-second timer labelled 'P1 check' and notify me". **Pass:** the toast
title reads `TaskParking: P1 check (P-…) is done`; asking it to notify
`someone@evil.example` is refused with the list of known ids.

### P2. Continuation in the ticket convention (2 min)

With the delay server running (step 5 or §Running the example servers):

```bash
uv run taskparking check-server http://127.0.0.1:8080/mcp --start start_delay \
  --args '{"seconds": 2, "payload": {"x": 1}}' --continuation
```

**Pass:** the two `opt` rows (`start accepts continuation`,
`check returns continuation verbatim`) pass and the level is still 2.

### P3. A hosted instance on this machine (15 min)

Use a separate home so it doesn't collide with your local daemon:

```bash
export H=~/tp-hosted && mkdir -p $H
cat > $H/config.toml <<'TOML'
[hosted]
enabled = true
host = "127.0.0.1"
port = 8000
public_url = "http://127.0.0.1:8000"
auth = "tokens"
[notify]
default = ["log"]
TOML
TASKPARKING_HOME=$H uv run taskparking token create --user alice --email alice@example.com --label alice
TASKPARKING_HOME=$H uv run taskparking token create --user bob --label bob
TASKPARKING_HOME=$H uv run taskparking daemon --foreground     # leave running
```

In another terminal (paste the two tokens):

```bash
curl -s http://127.0.0.1:8000/healthz
curl -s -X POST http://127.0.0.1:8000/api/rpc -H "Authorization: Bearer $ALICE" -d '{"method":"whoami"}'
curl -s -X POST http://127.0.0.1:8000/api/rpc -d '{"method":"whoami"}'          # → 401
uv run python examples/hosted/check_hosted.py http://127.0.0.1:8000/mcp $ALICE $BOB
```

**Pass:** healthz `ok`; whoami shows alice; no token gives 401;
`check_hosted.py` ends with `second user can't see it: OK` and `OK`.
**If not:** this is the FastMCP glue (HOSTED.md §12, H1–H2). The pytest file
`test_hosted_mcp.py` covers the same ground; fix `hosted.py` /
`hosted_auth.py` until both pass.

Also try the MCP Inspector (`npx @modelcontextprotocol/inspector`),
Streamable HTTP to `http://127.0.0.1:8000/mcp` with header
`Authorization: Bearer <alice's token>`: tools list, `parking_status`
works.

### P4. Your laptop agent on the hosted instance (20 min)

Same machine, playing both roles: the hosted instance from P3 keeps
running in `$H`; your normal `~/.taskparking` becomes "the laptop".

```bash
cat >> ~/.taskparking/config.toml <<TOML

[remote]
url = "http://127.0.0.1:8000"
token = "$ALICE"
machine = "test-laptop"
[relay]
allowed_cwd_prefixes = ["$HOME"]
TOML
# and in [wakers]: default = "command"
uv run taskparking stop
uv run taskparking relay --once --wait 1      # → handled 0 job(s)
uv run taskparking relay                      # leave running in its own terminal
```

Now use the Claude Code test agent from step 5 (`~/tp-agent-claude`):
ask it to start a 2-minute delay and park on a **webhook** instead of the
ticket ("…park it with wait_on webhook and give the webhook_url as the
delay's callback_url"). The delay server calls back, the hosted instance
completes the park, the relay resumes Claude Code.

**Pass:** `TASKPARKING_HOME=$H uv run taskparking list` shows the park
with `"user": "alice"`, `"machine": "test-laptop"`, status `done`; the
relay terminal logs `job J-… (wake, park P-…): ok`; a new
`~/.taskparking/wakes/P-….log` shows the resumed session; the toast
arrives through the relay. Stop the relay before the next park and check
that the park stays `waking`, then completes when you start the relay
again.

When done, remove `[remote]` and `[relay]` from `~/.taskparking/config.toml`
to go back to the local daemon.

### P5. Postgres (10 min, optional)

```bash
docker run -d --name tp-pg -e POSTGRES_PASSWORD=pw -p 5432:5432 postgres:17
uv pip install 'psycopg[binary]>=3.2'     # the `postgres` extra, into the workspace venv
TASKPARKING_TEST_PG_DSN=postgresql://postgres:pw@localhost:5432/postgres uv run pytest -q -k store
```

**Pass:** the `postgres` variants of `test_store_backends.py` run and pass.
Then point P3's instance at it (`[store] backend = "postgres"`,
`dsn = "postgresql://postgres:pw@localhost:5432/postgres"`) and rerun
`check_hosted.py`.

### P6. A public HTTPS URL (15 min)

Cloud agents need HTTPS. Quickest for testing: a tunnel to P3's instance.

```bash
cloudflared tunnel --url http://127.0.0.1:8000     # prints https://<random>.trycloudflare.com
# or: tailscale funnel 8000
```

Set `public_url` in `$H/config.toml` to that URL, restart the hosted
daemon, and rerun `check_hosted.py` against `https://…/mcp`. For a real
deployment use a VM with Caddy ([HOSTED.md §2–3](HOSTED.md#2-run-it)).

### P7. Copilot Studio (30 min)

First with an API key (no identity provider needed):

1. Copilot Studio → your agent → Tools → Add a tool → Model Context
   Protocol. URL `https://…/mcp`. Authentication **API key**, type
   header, header name `Authorization`. Create the connection with value
   `Bearer <alice's token>`.
2. Paste the block from
   [`examples/agent_guide/cloud/INSTRUCTIONS.md`](../examples/agent_guide/cloud/INSTRUCTIONS.md)
   into the agent's instructions.
3. In the test pane: "Park a 2-minute timer labelled 'Copilot check'."
   Then: "What's waiting for me?" After 2 minutes: "resume P-…".

**Pass:** the tools appear; the park shows in
`TASKPARKING_HOME=$H uv run taskparking list --tenant default --user alice`;
list and resume work from a new conversation too.

Then with company sign-in (Entra): follow [HOSTED.md §4.2](HOSTED.md#42-company-sign-in-auth--oidc),
set `auth = "tokens+oidc"`, restart, and add the MCP tool again with
**OAuth 2.0 → Dynamic discovery**. **Pass:** you're asked to sign in once;
`parking_status` shows your Entra `tid`/`oid`; parks from two different
users don't see each other.

### P8. Automatic resume in Copilot Studio (20 min)

Make the Power Automate flow in [HOSTED.md §6.1](HOSTED.md#61-copilot-studio-through-power-automate),
add the `[targets.<name>]` entry, restart, and tell the agent (in its
instructions) to park with `waker = "<name>"`. Park a 1-minute timer.

**Pass:** the flow's run history shows a run with the wake message; the
agent runs and calls `resume`; the park ends `done`. A wrong flow URL
gives `wake_failed` plus a notification, and the park still resumes by
hand.

### P9. ChatGPT (30 min)

1. Workspace with developer mode / custom connectors enabled. Add a
   connector at `https://…/mcp` with OAuth (needs `oidc`, P7's second
   half).
2. Make a workspace agent with the connector and the instructions block.
   Park and resume as in P7.
3. Automatic resume: add an API channel, a Workspace Agents access token,
   and a `chatgpt` target ([HOSTED.md §6.2](HOSTED.md#62-chatgpt-workspace-agents)).

**Pass:** a park started in ChatGPT appears in alice's list next to the
Copilot and laptop parks (same person, same tenant); the trigger starts a
run and the park's `wake_link` is the conversation URL.

### P10. The container (10 min)

```bash
docker build -f deploy/hosted/Dockerfile -t taskparking .
docker run --rm -p 127.0.0.1:8001:8000 -v $H/config.toml:/data/config.toml:ro \
  -e TASKPARKING_LOG=INFO taskparking
curl -s http://127.0.0.1:8001/healthz
```

(Use a config with `host = "0.0.0.0"` and `auth = "tokens"` for this.)
**Pass:** the image builds and healthz answers.

### P11. Events: signed callbacks and event parks (10 min)

With the receiver on (`[webhook_receiver] enabled = true`) and the delay
server running locally (it accepts `http://127.0.0.1` callbacks when run
outside its container):

> Park on a webhook, then call delay-server start_delay with seconds=20,
> payload {"p": 11}, and the park reply's callback values as callback_url
> and callback_secret. Stop.

**Pass:** the park completes with `payload.p == 11` and `callback:
delivered`, and the daemon log shows no `401`. Then check the signature is
really enforced: copy the park's `webhook_url` from `taskparking list`,
send a signed-looking request with a wrong secret, and get `401`:

```bash
curl -s -X POST "$URL" -H 'webhook-id: msg_x' -H "webhook-timestamp: $(date +%s)" \
  -H 'webhook-signature: v1,AAAA' -d '{"type":"verification","challenge":"x"}'
```

For an event park you need an upstream with the Events extension. Save
the server below as `/tmp/ci_events.py`, register it with the daemon, and
ask your agent to "park on the event build.finished from ci with arguments
{"repo": "acme/api"}":

```toml
[upstreams.ci]
command = "uv"
args = ["--directory", "/path/to/taskparking", "run", "python", "/tmp/ci_events.py"]
```

```python
from fastmcp import FastMCP
from fastmcp_events import EventsExtension
from pydantic import BaseModel
import asyncio

mcp = FastMCP("ci")
events = EventsExtension(poll_interval_ms=2000)
mcp.add_extension(events)

@events.event("build.finished")
class BuildFinished(BaseModel):
    """A build finished."""
    repo: str
    status: str
    def for_subscription(self, repo: str) -> "BuildFinished | None":
        return self if self.repo == repo else None

@events.source
async def fake_ci(feed) -> None:
    n = 0
    while True:
        await asyncio.sleep(30)
        n += 1
        await events.emit(BuildFinished(repo="acme/api", status="passed"), event_id=f"b-{n}")

mcp.run()
```

**Pass:** within about a minute the park is `done` with a result whose
`name` is `build.finished` and `data.repo` is `acme/api`.

### What to send back from Part 2

The step (P1–P11), the command and output, and from the hosted home:
`TASKPARKING_HOME=$H uv run taskparking list`, `taskparking notifications P-…`,
and the hosted daemon's terminal output.

## Tiers at a glance

| tier | what runs | time | cost | needs |
|---|---|---|---|---|
| 1 | pytest: store, daemon, watcher, wakers, IPC, webhook receiver, discovery, and (with FastMCP) real in-process MCP servers | seconds | free | `uv sync` |
| 2 | each agent CLI headless: parks via TaskParking, exits, gets resumed by the command waker, must write a file | 3–7 min per agent | API tokens | agent CLIs, logged in |
| 3 | a timer park with a desktop notification | 5 min | free | a desktop |

## Tier 1: unit and integration tests

```bash
uv sync
uv run pytest -q                    # everything
uv run pytest -q -k webhook         # by keyword
uv run pytest -q packages/taskparking-server
uv run pytest -q -x --lf            # stop at first failure; rerun last failures
```

`uv sync` installs `pytest-asyncio`. Without it, a fallback in the root
`conftest.py` still runs the async tests.

What each file covers:

| file | covers | needs FastMCP |
|---|---|---|
| `test_store_and_models.py` | SQLite round trips, due-ness, compare-and-swap transitions, filters | no |
| `test_handoff_and_prompt.py` | note validation and the secret detector; wake prompt marks results untrusted; command rendering never shell-parses; Codex `-C` before `resume` | no |
| `test_discovery.py` | Claude Code (user + project scope), `.mcp.json`, Codex TOML, OpenCode JSONC; precedence; secret redaction | no |
| `test_watcher_timer_and_wake.py` | timer parks, ISO times, expiry, **exactly-once wake under concurrent ticks**, `wake_failed` → `retry_wake`, cancel, inbound webhook delivery, validation errors | no |
| `test_classify_ticket.py` | how check-tool replies map to pending/done/failed | no |
| `test_input_required.py` | ask → wake → `answer` → wake again, with a fake task handle | no |
| `test_ipc_kill_client.py` | **the client disconnects mid-park; the real daemon still wakes once**; another client resumes; IPC errors surface | no |
| `test_webhook_receiver.py` | real HTTP: completes once, replay 409, `?outcome=failed`, HMAC required when configured, 404/405/413/400, `public_url` | no |
| `test_cli_and_config.py` | example config parses with no stub upstreams and stays in sync; `config init`; receiver config; service env includes `PATH` | no |
| `test_review_regressions.py` | one test per finding of the pre-release review: >64 KiB IPC frames; shutdown with a connected front; session-id injection; webhook secret fails closed; `input_required` keeps its connection; stuck `waking` recovery; `retry-wake` outcome; redaction; expiry of `blocked_auth` parks; id collisions; notifier never executes the body; `CODEX_HOME` and project `opencode.json` discovery; scanner false positives; fake waker off in production | no |
| `taskparking-server/tests/test_ownership_regressions.py` | a live local owner with a stale heartbeat (laptop slept) keeps its ticket; a remote stale owner loses it; a process that lost a ticket can't finish it | no |
| `test_conformance.py` | `check-server` logic against fake servers: a good one reaches level 2; unknown-ticket-as-pending, missing result, timeouts and bad ids fail; synonyms only warn | no |
| `test_contacts_notify.py` | contacts file validation (groups, cycles, routes); messages are pointers (never the result); desktop / Slack / signed webhook / email via MCP route / email via webhook route; failures recorded, never raised; unknown ids rejected at park time; labels cleaned; notify after wake and on `wake_failed`; tenant folders | no |
| `test_hosted_identity.py` | API tokens hashed at rest, revocable; claims → identity; `local` tenant reserved; **parks are invisible to other users and companies**; signed-in callers can't use the daemon's upstream credentials or the command waker; `/api/rpc` takes identity from the token only; IPC can't pass one; per-user cap | no |
| `test_relay_and_targets.py` | relay wakes stay `waking` until the laptop reports, survive restarts, time out to `wake_failed`; the relay runs only its own template and checks agent / session / directory; ChatGPT trigger (retry, `Idempotency-Key`, `conversation_url`); Power Automate; non-retryable 409; **hosted HTTP routes served by uvicorn end to end** (rpc, webhook, relay, 401/404/409/413) | no |
| `test_store_backends.py` | a v0.1 SQLite store migrates in place; round trips, CAS, notification log and relay jobs on SQLite and (with `TASKPARKING_TEST_PG_DSN`) Postgres | no (Postgres optional) |
| `test_continuation.py` | convention v1.1: `check-server --continuation` pass/fail without changing the level; `taskparking-server` start tools accept it (and the v1.2 callback arguments) and check returns it; `current_ticket()` | no |
| `test_hosted_mcp.py` | the hosted MCP endpoint with API-token sign-in: tools, identity in tools, isolation, 401s; the `taskparking.relay_job` event type signed in and per user (+ fastmcp-events) | **yes** |
| `test_agent_kits.py` | `examples/agents/setup.py` writes kits the daemon can discover, for every agent and both OpenCode schemas; Claude permissions and Codex sandbox are set; no overwrite without `--force` | no |
| `test_agent_guide_check.py` | the scenario checker passes on a good seeded store and fails `short_inline` when a park exists | no |
| `test_examples_delay.py` | delay-server: ticket park round trip, limits, `now`, a signed `ticket.finished` callback completes a webhook park; passes `check-server` at level 2 | **yes** |
| `test_stdwebhooks.py` | Standard Webhooks signing (a fixed vector, rotation, staleness, tampering); signed MCP Events deliveries to a webhook park over real HTTP: `ticket.finished` unwrapped, other events kept, verification echoed, gap, terminated, `410` on a closed park, bad signatures refused, `require_signature`; the receiver document; taskparking-server's callback sender end to end; agreement with fastmcp-events' signer (when installed) | no (one test uses fastmcp-events) |
| `test_event_parks.py` | event parks: poll from "now" with cursors and `nextPollMs`, refusals fail the park, errors leave nothing parked, webhook subscribe with the verification challenge over real HTTP, renewal, delivery, unsubscribe on done and cancel, fallback to poll without https; one test against a real FastMCP Events server | no (one test **yes** + fastmcp-events) |
| `test_relay_events.py` | the hosted `taskparking.relay_job` reader (per user and machine, claimed jobs drop out); the relay claims at start and on each event, treats a closed stream as an error, long-polls while the stream is down, honours `transport` | no |
| `taskparking-server/tests/test_callbacks_events.py` | finish order and the `ticket.finished` reader; store migration; callback URL and secret checks; signed callbacks over real HTTP (same `webhook-id` on retry, no retry on `410`, private addresses refused); with FastMCP, `Parkable` sends the callback and serves the event | no (two tests **yes**) |
| `taskparking-server/tests/test_tickets_store.py` | ticket ownership: dead-PID detection, compare-and-swap claim, heartbeats, schema migration | no |
| `test_ticket_path.py` | ticket parks against a real in-process `taskparking-server` server: done, failed, `blocked_auth`, idle reaping | **yes** |
| `test_task_path.py` | `call`: inline result, non-task fallthrough, park then complete, handoff required, failed task, real `input_required` round trip | **yes** (+ fastmcp-tasks) |
| `test_tasks_spec_alignment.py` | Tasks extension alignment without FastMCP: `pollIntervalMs` respected, parks capped at the task's `ttlMs` (with a reason on expiry), after a restart: polling resumes by task id (`tasks/get`), `answer` (`tasks/update`) and cancel (`tasks/cancel`) still work; inline results and `isError` parsing; with fastmcp-tasks installed, the real request models match the spec's wire format | no |
| `taskparking-server/tests/test_parkable.py` | ticket tools end to end; tickets across processes; **a live owner's ticket is never stolen**; dead-owner and stale-heartbeat takeover; `recover`; `rerun_on_restart` | **yes** |

Without FastMCP installed, the files marked **yes** are skipped. With
`uv sync` they run.

<a id="first-run-what-to-expect"></a>
## First run: what to expect

The FastMCP-backed files have not yet run against a live FastMCP 4 install.
Every assumption about an external API is marked `VERIFY` in the code
(`grep -rn VERIFY packages examples`). Here's what each one is, how it
shows up if wrong, and where to fix it.

| # | assumption | symptom if wrong | where to fix |
|---|---|---|---|
| 1 | FastMCP's **in-memory transport** negotiates protocol 2026-07-28, so Tasks work without a subprocess | `test_task_path.py` fails: `call` always returns inline, or `NotTaskCapable` | `upstream._make_client` (the `mode="auto"` kwarg); or switch that test's fixture to a Streamable HTTP server on a random port |
| 2 | `fastmcp_tasks.call_tool_task(client, tool, args)` returns a handle with `task_id`, `status()`, `wait(timeout=)`, `result()`, `cancel()` | `AttributeError` in `daemon.call` or `tasks_adapter.poll` | `tasks_adapter.py` (the only module that touches it) and `daemon.call` |
| 3 | Status objects expose `.status` and `.input_requests` (or `inputRequests`) | `input_required` parks never trigger, or have empty questions | `tasks_adapter.poll` |
| 4 | Answering a task: resolved by reading fastmcp_tasks' source (see 11): `tasks/update` sent as its client sends it | `test_input_required_against_real_task` fails | `tasks_adapter.answer` |
| 5 | `FastMCP.add_extension(TasksExtension())` and `@mcp.tool(task=TaskConfig(...))` | import or `TypeError` in `taskparking_server` or the examples | `taskparking_server/__init__.py`, `examples/slow_experiment/server.py` |
| 6 | `CallToolResult` has `.data` / `.structured_content` / `.content` | results come back as objects, not JSON | `upstream.normalize_result` |
| 7 | Claude Code project directory naming in `~/.claude/projects/` | `taskparking whoami` finds no session on Claude Code < 2.1.154 | `wakers/sessions._encode_claude_cwd` (modern Claude Code uses the env var instead) |
| 8 | Codex `state_5.sqlite` `threads` columns; OpenCode `session` table columns | `whoami` shows `session_id: null` for Codex/OpenCode | `wakers/sessions.py`. The waker then falls back to `resume --last` / `--continue`, so it's not fatal |
| 9 | Codex and OpenCode environment markers | `whoami` shows `agent: unknown` under Codex/OpenCode | `wakers/sessions.detect_agent`; it also checks the parent process name |
| 10 | `codex exec resume` honors `CODEX_HOME`; OpenCode headless flags | smoke test parks but never resumes; see `wakes/*.log` | `[wakers.command]` templates in config; `examples/smoke/codex.sh` / `opencode.sh` |
| 11 | Sending `tasks/get` / `tasks/update` / `tasks/cancel` with `fastmcp_tasks.client_models` over `Client.session.send_request` (read from fastmcp_tasks' source, v4.0.0–v4.2.7) | `test_requests_match_the_spec_wire_format` fails, or a `call` park stops progressing after `taskparking stop` + restart, or `answer` errors | `tasks_adapter.TaskRef` / `answer` |
| 12 | The hosted profile's FastMCP glue (auth providers, `get_access_token`, `http_app`, MultiAuth, the Events extension on the connector), Postgres, Copilot Studio / ChatGPT / Power Automate shapes | `test_hosted_mcp.py` fails, or Part 2 P3–P11 | [HOSTED.md §12](HOSTED.md#12-first-run-what-to-verify) lists each (H1–H12) and where it lives |
| 13 | fastmcp-events' client functions (read from its source, v4.2.7): `Client(extensions=[EventsClientExtension()])`, `list_events`, `poll_events_mcp`, `subscribe_webhook`, `unsubscribe_webhook`; errors as `MCPError` with `.code` | `test_event_park_against_real_fastmcp_events` fails, or event parks error with `EventsUnavailable` | `events_adapter.py` (the only module that touches it), `upstream._make_client` |
| 14 | fastmcp-events' server side in taskparking-server: `EventsExtension.event()` on a model with `for_subscription(ticket_id)`, `reader()` returning `EventBatch` | `test_ticket_finished_event_over_mcp` fails | `taskparking_server/events.py` (`add_ticket_events`) |

Suggested order: run `uv run pytest -q`; fix 1–6 until the three FastMCP
files pass; then run `taskparking whoami` inside each agent (7–9); then
the smoke tests (10).

## Making time fast

Nothing in the tests waits for real hours:

- **Fake clock.** The daemon reads time only through `Clock`. Tests use
  `FakeClock` and call `clock.advance(seconds)`; timers and expiry fire
  immediately. (`TASKPARKING_CLOCK=fake:<epoch>` exists, but there's no
  command to advance a running daemon's fake clock yet, so it's only useful
  in-process. For manual runs, use short real timers instead.)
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

## Running the example servers by hand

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

## Tier 2: smoke tests with real agents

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
- **OpenCode** is the least verified: its headless flags differ between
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

## Agent behavior scenarios

Tier 2 proves the plumbing works with a real agent. The scenarios in
`examples/agent_guide/` grade the agent's *judgment*: parking when it
should, not parking when it shouldn't, writing a usable note, following the
failure branch, ignoring injected instructions. They run against
`examples/delay_server` (local or hosted), cost nothing on the server side,
and `check.py --json` makes them scriptable. Use them to evaluate changes to
your agent instructions or skills.

## Tier 3: the demo

A five-minute show-and-tell with no API cost on the daemon side:

1. Register `oracle` and `taskparking` with your agent.
2. Ask: "Get tomorrow's news digest on 'MCP' from oracle. It won't be
   available yet. For this demo, park on a 5-minute timer instead of
   waiting until tomorrow, with a note saying to ask again."
3. Close the session. Watch `taskparking list`.
4. The notification arrives; resume in any session.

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

Tier 1 is suitable for every push:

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

Run tier 2 nightly or by hand. It needs agent credentials as secrets and
costs tokens.
