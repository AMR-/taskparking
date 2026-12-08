# TaskParking

Park MCP agent work that is waiting on something slow — a coworker's
answer, an experiment, a forecast that isn't out yet, a CI run — and get
resumed when the result arrives, even after the agent's session has ended.

Works with any MCP client: Claude Code, Codex, OpenCode, Cursor, and
others, including hosts that don't support the MCP Tasks extension and
headless runs (`claude -p`) that never get Tasks. Run it on your own
machine, or host it so cloud agents (Copilot Studio, ChatGPT workspace
agents) and laptops share one instance with sign-in.

MIT licensed. Python ≥ 3.11. Built on FastMCP 4, fastmcp-tasks and
fastmcp-events.

| Guide | Read it when you want to… |
|---|---|
| [docs/INTEGRATING.md](docs/INTEGRATING.md) | add TaskParking to your own Claude Code / Codex / OpenCode setup: the server, the `taskparking` skill (or instructions), wake options, team sharing |
| [docs/SERVER_CONVENTION.md](docs/SERVER_CONVENTION.md) | make your own MCP server parkable: the ticket format (start / check / cancel, optional signed callback, MCP Tasks and the `ticket.finished` event), and `taskparking check-server` to verify it |
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | install it, wire it into your agents, run the daemon as a service, configure wakers and the webhook receiver, troubleshoot |
| [docs/NOTIFICATIONS.md](docs/NOTIFICATIONS.md) | decide who hears about parks and how: the contacts file, desktop / Slack / webhook, and email or Teams through a route |
| [docs/MCP_SPEC.md](docs/MCP_SPEC.md) | how TaskParking relates to the official MCP spec (Tasks, Events): what it shares, what it adds, where it differs |
| [docs/HOSTED.md](docs/HOSTED.md) | host it for cloud agents and teams: sign-in (API tokens, Entra ID / OIDC), Copilot Studio and ChatGPT connectors, automatic resume, laptop relay, Postgres |
| [docs/USAGE.md](docs/USAGE.md) | understand parks and handoffs, see every tool, walk through each scenario, or make your own MCP server TaskParking-compatible |
| [docs/TESTING.md](docs/TESTING.md) | test it for the first time: start at [Your first test run](docs/TESTING.md#your-first-test-run-start-here), a ten-step ordered checklist. Also covers the suite, smoke tests and agent scenarios |

> **Status: v0.2, first run pending.** Everything that doesn't need
> FastMCP is tested, including the hosted HTTP routes served by uvicorn:
> 187 tests pass without FastMCP installed. The FastMCP-backed
> tests (including the hosted MCP endpoint and its sign-in), Postgres, the
> smoke scripts and the Copilot Studio / ChatGPT integrations have not yet
> run against live installs. Every place an external API shape was assumed
> is marked `VERIFY`; [docs/TESTING.md](docs/TESTING.md#first-run-what-to-expect)
> and [docs/HOSTED.md §12](docs/HOSTED.md#12-first-run-what-to-verify) list
> them.

## The problem

MCP tool calls usually time out around 60 seconds. The MCP Tasks extension
lets a server answer with a task handle that the client polls, but most
clients don't speak it yet, and no client reliably wakes a session that has
already stopped when remote work finishes. So an agent that asks a question
that takes a day to answer has two bad options: block until it times out,
or lose the thread.

## What TaskParking does

```
 your agent (Claude Code, Codex, OpenCode, …)
    │
    │  park(handoff, wait_on)  ──▶  taskparking front      (stdio MCP server; exits with the session)
    │                                     │ local socket
    ▼                                     ▼
 session ends                       taskparking daemon      (one per user; outlives sessions)
                                      ├─ store       ~/.taskparking/parked.sqlite
                                      ├─ watcher     polls tickets / MCP tasks / timers
                                      ├─ receiver    optional HTTP endpoint for webhook parks
                                      ├─ upstreams   found in your agents' own MCP configs
                                      ├─ wakers      notify · command (resume the session) · webhook · targets
                                      └─ notifier    tells your contacts after every wake attempt
```

Hosted, the same daemon also serves HTTPS: an MCP connector for Copilot
Studio, ChatGPT and other cloud agents (with sign-in), and an endpoint for
laptops, whose `taskparking relay` resumes local sessions. See
[docs/HOSTED.md](docs/HOSTED.md).

1. The agent hits something slow and calls `park` with a **handoff note**
   (what was asked, what's done, where the work lives, what to do per
   outcome, how to verify) and **what to wait on**.
2. The agent stops. Its session can end.
3. The daemon watches. When the result arrives it runs a **waker**: a
   command that resumes the agent's own session headlessly, a new run of a
   cloud agent (Power Automate → Copilot Studio, ChatGPT workspace agent),
   a signed webhook, or nothing (`notify`). Either way, the people in the
   park's **contacts** are told (desktop, Slack, a webhook, or email/Teams
   through a route you configure).
4. The resumed agent (or a different agent, or a person) calls `resume`,
   reads the note and the result, and finishes the work.

Things you can wait on:

| `wait_on.kind` | waits for | typical use |
|---|---|---|
| `ticket` | a check tool on another MCP server to report `done` | services like a human-answered help desk built with `taskparking-server` |
| `task` (via `call`) | an MCP Tasks handle on a Tasks-only server | third-party servers that speak Tasks |
| `timer` | a time | "the forecast for Friday isn't available until Wednesday" |
| `webhook` | an HTTP POST to a one-time URL (plain JSON, or a signed MCP Events delivery) | CI jobs, scripts, a person with `curl`, ticket servers that call back |
| `event` | the first matching event from a server with the MCP Events extension | "wake me when the build for acme/api finishes" |

## Two kinds of example

- **Servers that can be parked on** (`examples/hello_long_running_task_agent`,
  `examples/delay_server`): built with `taskparking-server`; for people
  writing MCP servers.
- **Agents that park** (`examples/agents`, `examples/agent_guide`):
  `examples/agents/setup.py` creates a ready-to-run test agent for Claude
  Code, Codex or OpenCode (instructions, MCP config and permissions in one
  folder). `examples/agent_guide` holds the rules those agents follow
  ([`TASKPARKING.md`](examples/agent_guide/TASKPARKING.md), a drop-in for
  CLAUDE.md / AGENTS.md), seven scenarios against `delay-server`, and a
  checker that grades the agent's behaviour.

`delay-server` is meant to be hosted (there's a Dockerfile and Fly/Render
configs) so agents anywhere can be tested against a predictable slow thing
with no tokens spent on the server side.

## Two packages in one repo

- **`taskparking`** (`packages/taskparking`) is what you install to park
  and resume work. It contains the front, the daemon and the CLI.
- **`taskparking-server`** (`packages/taskparking-server`) is one way for
  people who *build* MCP servers to follow the
  [ticket convention](docs/SERVER_CONVENTION.md); you can also implement
  the convention directly and check it with `taskparking check-server`. From one async function it gives your server an
  MCP Tasks tool plus durable ticket tools (`start_<name>`, `check_ticket`,
  `cancel_ticket`), so every host can use it, with or without TaskParking.
  It never depends on the core.

## Quick start (about five minutes)

Prerequisites: Python ≥ 3.11, [uv](https://docs.astral.sh/uv/) (it keeps
everything in a `.venv/` inside the checkout; nothing machine-wide), and at
least one agent CLI. Native Linux, macOS and WSL2 are supported. Full details in [DEPLOYMENT.md](docs/DEPLOYMENT.md).

```bash
git clone <your-repo-url> taskparking && cd taskparking
uv sync                                   # installs both packages + test deps
uv run pytest -q                          # should pass; see TESTING.md if not

# Register with Claude Code (user scope, so every project sees it)
claude mcp add --scope user taskparking -- uv --directory "$PWD" run taskparking serve

# Register the reference "slow coworker" server so there's something to park on
claude mcp add --scope user hello-long-running-task-agent -- uv --directory "$PWD" run python "$PWD/examples/hello_long_running_task_agent/server.py"

# Check the daemon and what it can see (the first command auto-starts it)
uv run taskparking discover
uv run taskparking status
```

Then, in Claude Code, ask:

> Use hello-long-running-task-agent to ask how deploys work. It will take a while, so
> start it with start_ask_expert and park it with TaskParking.

You should see a `P-…` park appear in `uv run taskparking list`, a desktop
notification about two minutes later, and then you can say "resume P-…" in
any session. The full walkthrough, including the other three agents and
the automatic headless resume, is in [USAGE.md](docs/USAGE.md#walkthroughs).

## Repository layout

```
packages/taskparking/          core: front, daemon, watcher, store, discovery, wakers, CLI
  src/taskparking/             (see docs/USAGE.md#architecture for a module map)
  tests/                       tier-1 tests (pytest, seconds, fake clock)
packages/taskparking-server/   helper library for MCP server authors (no dependency on core)
examples/
  slow_experiment/             Tasks-only server; deterministic results; input_required + failure variants
  hello_long_running_task_agent/             reference TaskParking-compatible server (tickets); AUTH_REQUIRED=1 variant
  oracle/                      plain server whose answers aren't available until a date (timer parks)
  two_hop/PROMPT.md            orchestrator prompt used by the smoke tests
  smoke/                       real-agent smoke tests for Claude Code, Codex, OpenCode
  delay_server/                hostable "sleep as a service" MCP server for testing agents (Dockerfile, fly, render)
  agent_guide/                 rules for agents that USE TaskParking (TASKPARKING.md + skills), cloud instructions block, scenarios, checker
  agents/                      setup.py: one-command test agents for Claude Code, Codex, OpenCode
  hosted/check_hosted.py       exercise a hosted instance the way a cloud agent would
deploy/hosted/                 Dockerfile, starting config, Caddyfile for a hosted instance
docs/                          INTEGRATING · DEPLOYMENT · NOTIFICATIONS · HOSTED · USAGE · SERVER_CONVENTION · TESTING
taskparking.example.toml       annotated config (same as `taskparking config example`)
contacts.example.yaml          annotated contacts file (same as `taskparking contacts example`)
```

## What's not in v0.2

- **Proxy re-export.** Tasks-only servers are reached through the generic
  `call(server, tool, args)` tool rather than under their own tool names.
- **Live-session wakes.** Pushing the wake into a Claude Code session that
  is still open (Channels) or an OpenCode session (MCP Events). Today the
  command waker resumes the session headlessly instead.
- **Sending email itself.** Email, Teams and SMS go through a route you
  configure (an MCP tool or a webhook such as a Power Automate flow).
- **Relays polling laptop-only services.** A hosted instance's laptop
  relay handles wakes and toasts; slow services only a laptop can reach
  stay with the local TaskParking.
- **An admin UI** for hosted tenants (settings are files per company), and
  a SQLite → Postgres migration tool.

## Credits

Session discovery and resume-command templates are adapted from
[megamen32/agent-resume](https://github.com/megamen32/agent-resume) (MIT).
