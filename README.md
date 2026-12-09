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

- **Start using TaskParking:** [Hosted](#hosted) or [on a laptop](#on-a-laptop).
- **Test TaskParking thoroughly:** [Choose a testing path](CONTRIBUTING.md#testing-paths).

## Quick start (about five minutes)

From a checkout with Python ≥ 3.11 and [uv](https://docs.astral.sh/uv/), run
`uv sync`. Then choose one of the paths below. Neither requires running
the test suite.

### Hosted

For a shared instance, [start the daemon on your server](docs/HOSTED.md#2-run-it),
[put it behind HTTPS](docs/HOSTED.md#3-tls-and-the-public-url), then connect
[cloud agents](docs/HOSTED.md#8-connect-cloud-agents) or
[laptop agents](docs/HOSTED.md#7-laptops-remote-front-and-relay).

To try hosted mode without deploying, run this demo from the checkout.
It listens only on `127.0.0.1` and keeps its parks and tokens separate
from your laptop setup:

```bash
(
  export TASKPARKING_HOME="$HOME/.taskparking-hosted-demo"
  export TASKPARKING_CONFIG="$PWD/deploy/hosted/loopback.toml"
  uv run taskparking token create --user demo &&
    uv run taskparking daemon --foreground
)
```

Leave it running. In another terminal, from the checkout, run the check
and paste the printed API token when prompted:

```bash
uv run python examples/hosted/check_hosted.py http://127.0.0.1:8000/mcp
```

The check signs in, completes a webhook park, and retrieves the result.
It prints `OK` on success. Stop the demo with Ctrl+C in the daemon terminal.

### On a laptop

On Linux, macOS or WSL2, run `uv run python examples/check_install.py`
to try TaskParking without an agent. It creates a five-second timer park
and verifies the result.

To try it with Claude Code, register TaskParking and the example slow
coworker server from the checkout:

```bash
claude mcp add --scope user taskparking -- uv --directory "$PWD" run taskparking serve
claude mcp add --scope user hello-long-running-task-agent -- uv --directory "$PWD" run python "$PWD/examples/hello_long_running_task_agent/server.py"
```

In Claude Code, ask:

> Use hello-long-running-task-agent to ask how deploys work. Start it with
> start_ask_expert and park it with TaskParking.

`uv run taskparking list` shows the park ID. About two minutes later, a
desktop notification should arrive. Say “resume P-…” with that ID in any
session with TaskParking connected. See [integration guides for other agents](docs/INTEGRATING.md)
and [more walkthroughs](docs/USAGE.md#walkthroughs).

## Guides

| Guide | Read it when you want to… |
|---|---|
| [docs/INTEGRATING.md](docs/INTEGRATING.md) | add TaskParking to your own Claude Code / Codex / OpenCode setup: the server, the `taskparking` skill (or instructions), wake options, team sharing |
| [docs/SERVER_CONVENTION.md](docs/SERVER_CONVENTION.md) | make your own MCP server parkable: the ticket format (start / check / cancel, optional signed callback, MCP Tasks and the `ticket.finished` event), and `taskparking check-server` to verify it |
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | install it, wire it into your agents, run the daemon as a service, configure wakers and the webhook receiver, troubleshoot |
| [docs/NOTIFICATIONS.md](docs/NOTIFICATIONS.md) | decide who hears about parks and how: the contacts file, desktop / Slack / webhook, and email or Teams through a route |
| [docs/MCP_SPEC.md](docs/MCP_SPEC.md) | how TaskParking relates to the official MCP spec (Tasks, Events): what it shares, what it adds, where it differs |
| [docs/HOSTED.md](docs/HOSTED.md) | host it for cloud agents and teams: sign-in (API tokens, Entra ID / OIDC), Copilot Studio and ChatGPT connectors, automatic resume, laptop relay, Postgres |
| [docs/USAGE.md](docs/USAGE.md) | understand parks and handoffs, walk through examples, or check [current limits](docs/USAGE.md#11-current-limits) |
| [CONTRIBUTING.md](CONTRIBUTING.md) | run the test suite and the smoke tests with real agents, and write new tests |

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

## Repository layout

```
packages/taskparking/          core: front, daemon, watcher, store, discovery, wakers, CLI
  src/taskparking/             (see docs/USAGE.md#architecture for a module map)
  tests/                       tier-1 tests (pytest, seconds, fake clock)
packages/taskparking-server/   helper library for MCP server authors (no dependency on core)
examples/
  check_install.py             verify a local install with a timer park, no agent needed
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
docs/                          INTEGRATING · DEPLOYMENT · NOTIFICATIONS · HOSTED · USAGE · SERVER_CONVENTION · MCP_SPEC
CONTRIBUTING.md                running and writing tests
taskparking.example.toml       annotated config (same as `taskparking config example`)
contacts.example.yaml          annotated contacts file (same as `taskparking contacts example`)
```

## Credits

Session discovery and resume-command templates are adapted from
[megamen32/agent-resume](https://github.com/megamen32/agent-resume) (MIT).
