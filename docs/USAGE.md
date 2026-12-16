# Using TaskParking

Reference for parks, handoff notes, MCP tools, and CLI commands. Start with
the [installation guide](DEPLOYMENT.md) or [connect your agent](INTEGRATING.md).
See [notifications](NOTIFICATIONS.md) for delivery settings and
[hosting](HOSTED.md) for shared installations.

- [1. Concepts](#1-concepts)
- [2. Tools the model sees](#2-tools-the-model-sees)
- [3. What to wait on](#3-what-to-wait-on)
- [4. Park statuses](#4-park-statuses)
- [5. Writing a good handoff note](#5-writing-a-good-handoff-note)
- [6. Walkthroughs](#walkthroughs)
- [7. Resuming: the ways back in](#7-resuming-the-ways-back-in)
- [8. CLI reference](#8-cli-reference)
- [9. For MCP server authors: taskparking-server](#9-for-mcp-server-authors-taskparking-server)
- [10. Operational notes](#10-operational-notes)

## 1. Concepts

**Park.** A record saying "this work is waiting on X; when X happens, wake
someone up with this note." It has an ID like `P-7f3a2c9e` and persists in
the daemon's store after the session that created it exits.

**Handoff note.** Free text the agent writes when it parks, following a
template. It lets an authorized caller resume from the same session, a
different agent, or the CLI (`taskparking resume`).

**Wait.** What the park is waiting on: a ticket on another MCP server, an
MCP task, a time, an incoming webhook, or an upstream event.

**Waker.** What happens when the wait finishes: a notification, a command
that resumes the agent's session, or a request to a configured wake target.

**Origin.** Which agent and session created the park, and in which
directory. The front detects this automatically. The `command` waker uses
it to resume the right session.

**Upstream.** Another MCP server the daemon talks to on your behalf, found
in your agents' own MCP configs.

The mental model for the agent: *if it's slow, write down where you are,
say what you're waiting for, and stop.*

## 2. Tools the model sees

The front also sends the model **server instructions** explaining when to
wait vs park, the `wait_on` shapes, and the handoff template. Most models
pick up the pattern from those alone.

### `park(handoff, wait_on, waker?, expires_in_hours?, session_id?, origin_agent?, label?, notify?)`

Creates a park and returns:

```json
{"parked_id": "P-7f3a2c9e", "status": "waiting", "wait_kind": "ticket",
 "warnings": [], "next": "Stop here. You will be woken via 'notify' when it completes; then call resume(\"P-7f3a2c9e\")."}
```

- `handoff` is required. Rejected if empty or if it looks like it contains
  a secret. Warnings for missing sections or more than about 400 words.
- `wait_on` is one of the shapes in [§3](#3-what-to-wait-on).
- `waker` is `notify` (default), `command`, `webhook`, or the name of a
  configured target (`[targets.<name>]`). The default comes from
  `[wakers].default`.
- `label`: a few words shown in notifications and lists ("Q3 forecast").
  Cleaned to one line of plain text, at most 80 characters.
- `notify`: contact or group ids from your contacts file; default
  `[notify].default`. Unknown ids are rejected
  ([NOTIFICATIONS.md](NOTIFICATIONS.md)).
- `expires_in_hours` defaults to 168 (7 days); `0` also means the default.
- `session_id` must look like an id (letters, digits, `. _ : -`, not
  starting with `-`); anything else is rejected, because it ends up as an
  argument to the resume command.
- `session_id` / `origin_agent` override auto-detection (check it with
  `parking_status`). These overrides are only accepted by the local MCP
  front; the hosted MCP connector doesn't take either argument.

For `webhook` waits the reply also has `webhook_token` and, when the
receiver is enabled, `webhook_url`.

### `call(server, tool, args?, handoff?, waker?, inline_wait_s=20)`

Submits one upstream tool call with MCP Tasks declared on the agent's behalf.
An inline result returns `{"result": …, "parked": false}`. If the server
returns a task handle, `inline_wait_s` controls how long TaskParking waits
for it before parking. Supply a `handoff` if the task might take longer.
TaskParking checks the supplied note, wake settings, and hosted park quota
before submitting, and checks quota again when inserting the park.

If the task has already started but could not be parked (for example, no
handoff was supplied or the quota filled while waiting), `call` returns
`"parked": false` with a `wait_on` object for the existing task. Correct the
problem and pass that object unchanged to `park` with a handoff. Do not
repeat `call`: that would start another upstream run. If the connection
fails before a response arrives, TaskParking does not resubmit automatically;
check with the upstream before retrying.

### `wait(parked_id, max_seconds=30)`

Blocks up to `max_seconds` (capped at 45, to stay under client timeouts).
Returns the park as soon as it's no longer `waiting`, otherwise
`{"still_waiting": true, …}`. Use it for things expected within a minute
or two. For longer waits, park and stop instead of looping on `wait`.

### `resume(parked_id)`

Returns the full park: `handoff`, `status`, `result`, `origin`,
`last_error`, timestamps, plus a `hint` when the status needs action
(`input_required`, `wake_failed`, still waiting). This is the first call a
resumed agent makes.

### `answer(parked_id, responses)`

For parks in `input_required`: an upstream MCP task stopped to ask
something. `resume` shows the questions under `result.input_requests`,
keyed by name. Answer each key:

```json
{"seed_ok": {"proceed": true}}
```

A bare content object means "accept with this content". To decline or
cancel, pass `{"seed_ok": {"action": "decline"}}`. The park returns to
`waiting`; stop, and you'll be woken again when the task finishes.

### `park_note(parked_id, handoff)`

Replaces the handoff note, for example to add what you learned after
parking.

### `list_parked(status?, server?, limit=50)`

Recent parks, newest first. The local MCP front accepts `status` and
`server` filters and defaults to 50. The hosted connector returns only
the signed-in user's parks, accepts `status` but not `server`, and
defaults to 20.

### `cancel_parked(parked_id)`

Cancels an active park (`waiting`, `blocked_auth`, `input_required`). For
MCP task parks it also cancels the upstream task where possible. A wake
already in progress isn't stopped. Cancelling a ticket park doesn't cancel
the upstream ticket; use the upstream's own `cancel_ticket` if available.

### `parking_status()`

The local front reports daemon health, the detected `origin`, and
discovered `upstreams` by name, transport and source. Use `upstreams` to find
the server name for a ticket wait. The hosted connector instead reports
the signed-in identity, available wakers, contacts and notification routes,
and which upstreams the operator allows (`ticket_upstreams`).

### Prompt: `resume`

An MCP prompt taking `parked_id`. Hosts that show prompts as slash
commands let a person type the equivalent of `/resume P-7f3a2c9e`.

## 3. What to wait on

### Ticket: another server's check tool

```json
{"kind": "ticket", "server": "hello-long-running-task-agent", "tool": "check_ticket",
 "args": {"ticket_id": "T-1a2b3c4d"}, "poll_interval_s": 30}
```

The daemon calls `server.tool(args)` every `poll_interval_s` (default 5,
minimum 1) and reads the reply:

| reply | means |
|---|---|
| `{"status": "pending" \| "working" \| "running" \| "queued" \| …}` | keep polling |
| `{"status": "done" \| "completed" \| …, "result": X}` | done; the park's result is `X` |
| `{"status": "failed" \| "error" \| "no_answer" \| …}` | failed; the result is the whole reply |
| any other value | treated as a finished result |

Transient errors (connection drops, timeouts) back off exponentially, up to
5 minutes between tries, and a dead connection is reopened on the next try.
If the check tool itself returns an error (for example an unknown ticket
id), that's permanent: the park ends `failed`. Auth or spawn errors go to
`blocked_auth`.

### Task: an MCP Tasks handle

You don't build this by hand. `call` creates it when a Tasks-capable tool
doesn't finish inline. The daemon respects the upstream's minimum poll
interval (`pollIntervalMs`) and caps the wait at the task's lifetime (`ttlMs`).

### Timer

Use one of these forms. Replace absolute times with the time you want to wake.

```jsonc
{"kind": "timer", "in_seconds": 3600}
{"kind": "timer", "at": "2030-01-01T00:00:00"}   // local time
{"kind": "timer", "at": "2030-01-01T00:00:00Z"}  // UTC
{"kind": "timer", "wake_at": 1893456000}         // Unix seconds
```

When it fires, the result is `{"kind": "timer", "wake_at": …, "fired_at": …}`.
The resumed agent then does whatever the note says, typically asking the
same server again.

### Webhook

```json
{"kind": "webhook"}
```

Returns `webhook_token`, plus `webhook_url`, `webhook_secret` and
`callback` if the receiver is enabled. A successful POST stores the result
and claims the wake; check `resume` for the wake's eventual status. To
report failure, send a JSON body such as `{"status":"failed","error":"CI failed"}`.
Only unsigned, token-only POSTs can select failure with `?outcome=failed`.
See [DEPLOYMENT.md §9](DEPLOYMENT.md#9-inbound-webhook-receiver).

`callback` is `{"callback_url": …, "callback_secret": …}`, ready to pass to
a start tool that takes them ([convention level 3](SERVER_CONVENTION.md#level-3-push-completion)).
That server then sends a `ticket.finished` event in the MCP Events webhook
format, signed with the park's own `whsec_` secret; the receiver checks the
signature, unwraps the ticket result, and answers the Events verification
challenge. A signed delivery to a park that is already closed gets `410`,
which tells the sender to stop retrying.

### Event: the first matching event from an Events server

```json
{"kind": "event", "server": "ci", "name": "build.finished", "arguments": {"repo": "acme/api"}}
{"kind": "event", "server": "ci", "name": "build.finished", "arguments": {"repo": "acme/api"}, "delivery": "poll"}
```

For upstream servers that offer the MCP Events extension. The park
completes on the first event of type `name` that the server sends for
these `arguments` (the server's event types decide what the arguments
filter), with that event as the result:
`{"eventId", "name", "timestamp", "data"}` (plus a cursor if supplied).
The occurrence stays wrapped for both polling and signed webhook delivery,
even for `ticket.finished`. A plain webhook park instead unwraps a ticket
completion callback.

- `delivery`: `auto` (default), `poll` or `webhook`. `auto` uses webhook
  delivery when the server offers it and this TaskParking has a public
  https receiver (`[hosted].public_url` or `[webhook_receiver].public_url`),
  otherwise polling. Webhook subscriptions are renewed before they lapse
  and ended when the park finishes, is cancelled or expires.
- Waiting starts when you park ("from now"). If the thing may already have
  happened, check with a tool first.
- Errors when parking (no such event type, the server refused the
  arguments, no https receiver for `delivery: webhook`) are returned at
  once and nothing is parked. A refusal later (access revoked) fails the
  park.
- Hosted callers can only use servers in `[hosted].ticket_upstreams`.

## 4. Park statuses

```
waiting ──▶ waking ──▶ done
   │           │  └──▶ failed / expired
   │           └─────▶ wake_failed ──(retry-wake)──▶ done
   │           └─────▶ wake_uncertain
   │           └─────▶ input_required ──(answer)──▶ answering ──▶ waiting
   │                                                   └───────▶ answer_uncertain
   ├──▶ blocked_auth
   └──▶ cancelled
```

| status | meaning | what to do |
|---|---|---|
| `waiting` | being watched | nothing; or `wait` briefly |
| `waking` | completed; waker running | momentary |
| `done` | finished successfully; waker ran | `resume` and continue |
| `failed` | the upstream reported failure, or the task failed | `resume`; follow the note's failure branch |
| `expired` | nothing happened before `expires_at` | `resume`; decide whether to re-park |
| `input_required` | an upstream task asked a question | `resume`, then `answer` |
| `answering` | an answer is being sent upstream | wait for the outcome |
| `answer_uncertain` | the upstream may already have received the answer | check the task upstream or cancel the park; don't resend the answer |
| `blocked_auth` | daemon couldn't reach or authenticate to the upstream | fix credentials; cancel and re-park (still expires on schedule) |
| `wake_failed` | finished, but the waker errored | `resume` works; `taskparking retry-wake <id>` |
| `wake_uncertain` | the wake was interrupted and may have been delivered | inspect the destination or `resume` manually; no automatic retry |
| `cancelled` | cancelled | nothing |

Each wake attempt has one claimant. External delivery can still be
ambiguous, and retrying an external request can duplicate it. TaskParking
records notification attempts separately; `taskparking notifications <id>`
shows their status. A park whose wake goes through a laptop relay (hosted)
stays `waking` until the relay reports back or the job times out.

## 5. Writing a good handoff note

The template (the front gives it to the model in its instructions):

```markdown
## Original request
## Done so far
## Where the work lives
## Blocked on
## What to do per outcome
- success:
- failure / no answer:
## How to verify
```

Write for a reader with **no** context: a fresh session, a different
agent, or a colleague. Keep it under about 400 words. Never include
credentials.

A good note:

```markdown
## Original request
Add the staging deploy step to CI (Alex, issue #214).

## Done so far
Added `.github/workflows/deploy-staging.yml` with build + upload. Not yet
wired to an approval gate because I don't know who approves staging.

## Where the work lives
Repo ~/code/shop, branch `ci/staging-deploy`, file .github/workflows/deploy-staging.yml.

## Blocked on
ExpertDesk ticket T-1a2b3c4d: "Who approves staging deploys and what's the
GitHub environment name?"

## What to do per outcome
- success: add `environment: <name>` to the deploy job and list the
  approver in the PR description; open the PR against main.
- failure / no answer: open a draft PR, list the environment name and any
  setup still needed, and mention @platform-team in the description.

## How to verify
`act -j deploy-staging --dryrun` passes; the PR shows the environment gate.
```

A bad note says "Waiting on ExpertDesk. Continue when done." A fresh agent
can't act on that.

<a id="walkthroughs"></a>
## 6. Walkthroughs

The agent kit registers TaskParking, the delay server and the slow-coworker
example, and configures parking rules and headless resume:

```bash
uv run python examples/agents/setup.py claude     # or codex / opencode / all
uv run python examples/delay_server/server.py     # leave running
```

Then open the agent in `~/tp-agent-<agent>`. Register `slow-experiment` and
`oracle` separately for the walkthroughs that use them. To add any of the
servers to your everyday setup, use the usual registration commands, e.g.
for Claude Code:

```bash
REPO=/abs/path/to/taskparking
claude mcp add --scope user hello-long-running-task-agent -- uv --directory $REPO run python $REPO/examples/hello_long_running_task_agent/server.py
claude mcp add --scope user slow-experiment -- uv --directory $REPO run python $REPO/examples/slow_experiment/server.py
claude mcp add --scope user oracle          -- uv --directory $REPO run python $REPO/examples/oracle/server.py
claude mcp add --scope user --transport http delay-server http://127.0.0.1:8080/mcp
```

See [MCP configuration](DEPLOYMENT.md#4-register-with-your-agents) for
Codex, OpenCode, and other clients.

### A. Ask a slow coworker, get notified (ticket + notify)

1. In a Claude Code session in any project:
   > Ask hello-long-running-task-agent how deploys work. Use start_ask_expert, then park
   > the ticket with TaskParking. Write a proper handoff note.
2. The model calls `hello-long-running-task-agent.start_ask_expert` and gets
   `{"ticket_id": "T-…", "status": "pending", …}`. It then calls
   `taskparking.park` with
   `wait_on={"kind":"ticket","server":"hello-long-running-task-agent","tool":"check_ticket","args":{"ticket_id":"T-…"}}`
   and stops, saying "Parked as P-…".
3. In a terminal: `uv run taskparking list` shows it `waiting`. You can
   close Claude Code now.
4. About two minutes later (the example's default delay), a desktop
   notification: "TaskParking: P-… done".
5. Open any session and say "resume P-…". The model calls `resume`, reads
   the note and the answer, and finishes.

What made this work after you closed the session:

- The daemon started its own instance of `hello-long-running-task-agent` (found in
  `~/.claude.json`), and its `check_ticket` read the ticket from the shared
  SQLite file at `~/.hello-long-running-task-agent/tickets.sqlite`.
- While Claude Code's instance was alive, the daemon's instance saw the
  ticket was owned by a live process and left it alone.
- When you closed Claude Code, that instance died mid-"question". The
  daemon's instance noticed the owner's PID was gone, claimed the ticket,
  and ran the example's `recover` hook, which finishes it at the time the
  coworker would have answered. A real help-desk server would re-check the Slack
  thread at that point. See [§9](#9-for-mcp-server-authors-taskparking-server).

### B. Same, but resumed automatically (command waker)

Repeat A, adding to the prompt: "use waker=command". Or set
`[wakers].default = "command"` in config. When the answer arrives the
daemon runs `claude --print --resume <session> "<wake prompt>"` in the
original directory. The resumed session calls `resume` and carries on,
with no notification or human step. Its output is in
`~/.taskparking/wakes/P-…-*.log`.

For Codex the command is `codex exec -C <dir> resume <session> "<prompt>"`;
for OpenCode it's `opencode run --session <id> "<prompt>"`. Each agent also
needs permission to write without asking; the agent kits in
`examples/agents/` set that up, and
[DEPLOYMENT.md §8.2](DEPLOYMENT.md#82-command-resume-the-agents-own-session)
explains it.

Check detection first: ask the agent to run `taskparking whoami` with its
shell tool, or call `parking_status`.

### C. A long experiment on a Tasks-only server (`call`)

> Run experiment "alpha" for 90 seconds on slow-experiment through
> taskparking.call, with a handoff saying to write the result to
> ./alpha.result.json. Park if it doesn't finish.

`call` waits 20 s inline, the task is still running, so it parks. The
daemon holds the task handle and polls `tasks/get`. When it completes, the
waker fires. The [smoke tests](../CONTRIBUTING.md#smoke-tests-with-real-agents)
run this scenario unattended. To use an existing agent setup, follow the
[manual MCP Tasks smoke test](../CONTRIBUTING.md#manual-mcp-tasks-smoke-test).

On Claude Code ≥ 2.1.304 in an interactive session you could also call
`slow-experiment.run_experiment` directly and let Claude Code poll the
task itself. `call` is for hosts without Tasks support, and for when you
want the handoff and wake to survive closing the session.

### D. A task that asks a question (`input_required`)

Same as C, but with `run_experiment_with_question`. Halfway through, the
task asks "proceed with seed=42?". The park goes to `input_required` and
the waker fires. The resumed agent calls `resume`, sees
`result.input_requests.seed_ok`, calls
`answer(P-…, {"seed_ok": {"proceed": true}})`, and stops. It's woken again
when the experiment finishes.

From a terminal: `uv run taskparking answer P-… '{"seed_ok": {"proceed": true}}'`.

### E. Something that isn't available yet (timer)

> Get the synthetic daily forecast for Lisbon on <a date 5 days out> from oracle.

`oracle.weather_at` answers
`{"status": "not_available_yet", "available_from": "<date-2>", "hint": "park with wait_on={'kind':'timer','at':'…T06:00:00'} …"}`.
The model parks on that timer with a note saying "ask oracle again for
Lisbon on <date>". On that morning the waker fires and the resumed agent
asks again. For a quick manual test, use a short timer instead.

### F. Waiting on a CI job (webhook)

With the receiver enabled ([DEPLOYMENT.md §9](DEPLOYMENT.md#9-inbound-webhook-receiver)):

> Park on a webhook while CI runs; put the webhook_url in the workflow
> dispatch inputs.

The model parks with `{"kind": "webhook"}` and gets a `webhook_url`. Your
workflow ends with:

```yaml
- name: Tell TaskParking
  if: always()
  env:
    TP_URL: ${{ inputs.webhook_url }}
    TP_SECRET: ${{ secrets.TASKPARKING_INBOUND_SECRET }}
    JOB_STATUS: ${{ job.status }}
    RUN_URL: ${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}
  run: |
    BODY=$(jq -n --arg status "$JOB_STATUS" --arg url "$RUN_URL" \
      'if $status == "success" then {status:"done", result:{run:$url}}
       else {status:"failed", error:("CI status: " + $status + " (" + $url + ")")} end')
    SIG="sha256=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$TP_SECRET" -r | cut -d' ' -f1)"
    curl --fail-with-body --silent --show-error --proto '=https' \
      -H 'Content-Type: application/json' -H "X-TaskParking-Signature: $SIG" \
      --data "$BODY" -- "$TP_URL"
```

Manual equivalent: `uv run taskparking webhook-deliver <token> '{"status":"success"}'`.

### G. Grading your agent's behavior (delay-server + agent guide)

The delay server waits for a requested interval. Follow the
[agent scenario guide](../examples/agent_guide/README.md) to record the
start time, project directory and park IDs before running the checker.
It checks matching park records and fresh artifacts; use the transcript
for steps the store cannot prove, such as which tool the agent called.

## 7. Resuming: the ways back in

| who | how |
|---|---|
| the same session, automatically | `command` waker |
| any agent session | say "resume P-…", or use the `resume` prompt; the model calls `resume` |
| a different agent | same: parks are shared across every agent using this daemon |
| a person | `uv run taskparking resume P-…` prints the note and result as JSON |
| a script or automation | `webhook` waker posts the completed park to your URL |
| a cloud agent, automatically | a wake target: Power Automate → Copilot Studio, or a ChatGPT workspace agent trigger ([HOSTED.md §6](HOSTED.md#6-wake-targets)) |
| a cloud agent, by hand | in any chat with the connector: "what's waiting for me?" or "resume P-…" |

A resumed session must have the TaskParking MCP server configured, since
its first step is the `resume` tool. The smoke tests show how to make sure
of that for headless runs.

## 8. CLI reference

```
taskparking                         serve the MCP front on stdio (what agents launch)
taskparking serve [--http PORT]     serve the front (stdio, or Streamable HTTP)
taskparking daemon [--foreground]   run the daemon (--foreground: log to stderr instead of daemon.log)
taskparking install-service         launchd / systemd --user unit
taskparking uninstall-service
taskparking status                  daemon health (never auto-starts)
taskparking stop                    ask the daemon to exit
taskparking discover                upstreams the daemon can reach (redacted; auto-starts)
taskparking whoami                  agent/session detection for the current shell
taskparking list [--status S] [--server NAME]
taskparking resume ID               note + status + result
taskparking cancel ID
taskparking answer ID JSON          answer an input_required park
taskparking retry-wake ID           re-fire the waker of a wake_failed park
taskparking webhook-deliver TOKEN [JSON] [--failed]
taskparking config path|example|init
taskparking notifications ID        every notification attempt for a park
taskparking notify-test [ID...]     send a sample notification (default: [notify].default)
taskparking contacts check|example  validate / print the contacts file
taskparking check-server TARGET --start TOOL [--args JSON] [--continuation]
taskparking token create|list|revoke    hosted: API tokens
taskparking admin-token create         hosted: generate Admin API credentials
taskparking relay [--once]          laptop side of a hosted instance
taskparking install-service --relay     run the relay as a service
taskparking list --tenant T --user U    hosted admin view
```

## 9. For MCP server authors: taskparking-server

To make a server parkable you implement a small wire format, the
[TaskParking ticket convention](SERVER_CONVENTION.md): a start tool that
returns a ticket, a check tool that reports `pending` / `done` / `failed`.
You can implement it directly on whatever storage your server already has
(often a day's work), and verify it with `taskparking check-server`.

`taskparking-server` is one implementation of the convention, convenient
when the slow work runs **inside your server process** (it adds durable
SQLite tickets, crash recovery and MCP Tasks). From one decorator:

```python
from fastmcp import FastMCP
from taskparking_server import Parkable, require_noninteractive

mcp = FastMCP("ExpertDesk")
parkable = Parkable(mcp, store_path="~/.expert-desk/tickets.sqlite")

@parkable.tool(poll_interval_s=30)
async def ask_expert(question: str, team: str | None = None) -> dict:
    """Route `question` to the right coworker and return their answer."""
    require_noninteractive("Slack login")   # only matters if login is needed
    ...
    return {"answer": text, "answered_by": email}

if __name__ == "__main__":
    mcp.run()
```

That registers:

| tool | for | returns |
|---|---|---|
| `ask_expert` | hosts that speak MCP Tasks (Claude Code CLI) | the result, as an MCP task |
| `start_ask_expert` | TaskParking's ticket path, and hosts with neither | `{"ticket_id", "status": "pending", "check_tool": "check_ticket", "poll_interval_s", "hint"}` |
| `check_ticket(ticket_id)` | polling | `{"status": "pending" \| "done" \| "failed", "result"?, "error"?}` |
| `cancel_ticket(ticket_id)` | cancelling | `{"cancelled": bool}` |

`check_ticket` and `cancel_ticket` are shared by every `@parkable.tool`
on the server.

### `Parkable(mcp, store_path=None, tasks=True, recover=None, rerun_on_restart=False, heartbeat_s=10, stale_after_s=60, events=True, callbacks=CallbackPolicy())`

- `store_path`: SQLite file for tickets. Default
  `~/.<server-name>/tickets.sqlite`; `":memory:"` for tests only.
- `tasks`: also register the Tasks-extension tool. Needs `fastmcp-tasks`;
  without it you get plain tools and a log warning.
- `recover`: `async def recover(ticket, parkable)`, called when
  `check_ticket` finds an **orphaned** ticket (see below) and this process
  has claimed it. Reattach to wherever the work lives (e.g. re-check the
  Slack thread). Either call
  `parkable.store.finish(ticket.id, status="done", result=…)` directly, or
  hand a coroutine to `parkable.run_in_background(ticket, coro)`, which
  heartbeats while it runs and finishes the ticket with its return value.
- `rerun_on_restart`: if there's no `recover`, re-run the original
  function for orphaned tickets. Default off: they're marked failed with
  an explanation.
- `heartbeat_s` / `stale_after_s`: see ownership below.
- `events`: publish the `ticket.finished` event type (MCP Events, needs
  `fastmcp-events`). `True` adds a default `EventsExtension` (poll and
  push); pass your own `EventsExtension(webhooks=WebhookDelivery(...))` to
  offer webhook delivery too (it needs sign-in on the server); `False`
  for none.
- `callbacks`: start tools take `callback_url` / `callback_secret` and POST
  the `ticket.finished` event there when the ticket finishes (see below).
  The default `CallbackPolicy()` allows only https and public addresses;
  `LOCAL_DEV` allows `http://127.0.0.1` for local testing. `None` turns the
  arguments off.

### Ticket ownership: why two instances don't fight

At least two processes serve the same ticket store: the instance your
agent launched, and the instance TaskParking's daemon launched to poll.
So each ticket records an **owner** (`host:pid:nonce`), and the owner
refreshes `heartbeat_at` every `heartbeat_s` while it works.

A process treats a pending ticket as **orphaned**, and may claim it, only
if it isn't the owner and either:

- the owner is on the same host and its PID no longer exists, or
- the owner's heartbeat is older than `stale_after_s` (covers other hosts).

Claiming is compare-and-swap on the owner column, so only one survivor
wins. A ticket that a live process is still working on is never touched.

### The compatibility rules

1. **A ticket must be resolvable by a fresh process.** TaskParking's
   daemon runs its own instance of your server, so `check_ticket` must
   find tickets another process created, and must not break tickets a live
   process still owns. The SQLite store with ownership does this; if you
   replace it, keep both properties. If your work can outlive the process
   that started it (it lives in Slack, a queue, a remote job), give
   `Parkable` a `recover` hook so an orphaned ticket can still finish.
2. **Honor `TASKPARKING_WATCHER=1`.** When it's set, the caller is the
   daemon and no human is watching. Call `require_noninteractive("what")`
   before anything that would open a browser or prompt. It raises
   `NonInteractiveError`, and the park goes to `blocked_auth` instead of
   hanging.
3. **Return the ticket convention** from your check tool if you write your
   own: `{"status": "pending" | "done" | "failed", "result": …}`.

### Push instead of poll

Every `start_<name>` tool takes optional `callback_url` and
`callback_secret`. When the ticket finishes (by its run, a cancel, a
recover hook, or a takeover), `Parkable` POSTs the `ticket.finished` event
there, signed with the secret, with the retry and address rules of
[convention level 3](SERVER_CONVENTION.md#level-3-push-completion). Tell
agents (in your tool description) to park with `{"kind": "webhook"}` and
pass the reply's `callback` values. If your tool already has parameters
with those names, `Parkable` leaves them alone and you send the callback
yourself with `send_ticket_callback` (see `examples/delay_server/server.py`).

A server with its own storage can use the same pieces without `Parkable`:

```python
from taskparking_server import send_ticket_callback, add_ticket_events, CallbackPolicy

# when a ticket finishes:
await send_ticket_callback(url, secret, check_response, finished_at, CallbackPolicy())

# the ticket.finished event type, read from your database:
class MyFinished:                      # implements taskparking_server.FinishedTickets
    def finished_head(self) -> str: ...                         # current position
    def finished_after(self, ticket_id, cursor, limit): ...     # [FinishedTicket(seq, check_response, finished_at)]
add_ticket_events(events_extension, MyFinished())
```

### Continuation (convention v1.1)

Every `start_<name>` tool that `Parkable` registers accepts an optional
`continuation` (≤ 16 KB of text) and `check_ticket` returns it verbatim.
It's for callers without TaskParking, which have nowhere else to keep
their place. See [SERVER_CONVENTION.md](SERVER_CONVENTION.md#continuation-v11-optional).

<a id="11-current-limits"></a>
<a id="11-operational-notes"></a>
## 10. Operational notes

- **Tasks and restarts.** Reach Tasks-enabled upstreams through `call`, or
  invoke the upstream directly if your client handles the wait. `call` can
  park after a wait error as well as a timeout, so check the park's status
  if the connection dropped. The daemon can reattach to stored task IDs;
  the upstream must still have the task.
- **Upstream polling.** The daemon limits concurrent upstream checks;
  timers and relay sweeps don't wait for pending network checks. Local
  discovery is scoped to the origin project. A park records its resolved
  upstream binding and won't silently switch servers if that definition
  changes. Hosted callers use operator-defined, allowlisted upstreams only.
  For `blocked_auth`, fix credentials, cancel, and re-park.
- **Wakes and relays.** The command waker resumes headlessly, without
  posting to the interactive window. A [laptop relay](HOSTED.md#7-laptops-remote-front-and-relay)
  delivers wakes and toasts. If only the laptop can reach the upstream, use
  a local daemon or arrange for the upstream to send a webhook.
- **Events and callbacks.** Use webhooks for event types that don't support
  replay, since polling can miss deliveries. A `Parkable` callback pending
  during a server restart isn't retried after restart. The ticket check tool
  remains the source of truth.
