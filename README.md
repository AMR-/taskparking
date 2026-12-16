# TaskParking

TaskParking lets an MCP agent stop while it waits on a CI job, a long-running
tool, or a human reply. The agent records what to do next, and a background
daemon waits for the result. When the result arrives, TaskParking can notify
you, resume an agent session, or send a webhook.

Run it on your laptop or as a shared HTTPS service with sign-in and per-user
parks. TaskParking works with MCP clients even when they don't support the
MCP Tasks extension.

## Quick start

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/AMR-/taskparking.git
cd taskparking
uv sync --frozen
```

### On a laptop

Verify the install without an agent:

```bash
uv run python examples/check_install.py --no-notify
```

The check starts the daemon if needed, parks a five-second timer, and prints
`PASS` when the result is available. To try it from Claude Code, run these
commands from the checkout:

```bash
claude mcp add --scope user taskparking -- uv --project "$PWD" run taskparking serve
claude mcp add --scope user hello-long-running-task-agent -- uv --directory "$PWD" run python "$PWD/examples/hello_long_running_task_agent/server.py"
```

From Claude Code, ask:

> Use hello-long-running-task-agent to ask how deploys work. Start it with
> `start_ask_expert`, park the returned ticket with TaskParking, and tell me the park ID.

By default, TaskParking attempts a desktop notification when the ticket is
ready. A desktop notifier must be available.
Ask the agent to `resume` the park ID to retrieve the result. For other MCP
clients, skills, or unattended resumes, see [Agent setup](docs/INTEGRATING.md).

### Hosted

Try the hosted MCP endpoint on loopback before deploying:

```bash
(
  export TASKPARKING_HOME="$HOME/.taskparking-hosted-demo"
  export TASKPARKING_CONFIG="$PWD/deploy/hosted/loopback.toml"
  uv run taskparking token create --user demo &&
    uv run taskparking daemon --foreground
)
```

Leave the daemon running. In another terminal in the checkout, run the
check and paste the printed API token when prompted:

```bash
uv run python examples/hosted/check_hosted.py http://127.0.0.1:8000/mcp
```

The check signs in, creates a park, completes it over HTTP, and prints `OK`
after retrieving the result. Stop the demo with Ctrl+C. For a shared service,
follow the [hosting guide](docs/HOSTED.md) for HTTPS, authentication, and
connecting cloud or laptop agents.

## Guides

- [Use TaskParking](docs/USAGE.md) — wait types, walkthroughs, and CLI reference.
- [Connect an agent](docs/INTEGRATING.md) — MCP setup, skills, and permissions.
- [Operate TaskParking](docs/DEPLOYMENT.md) — local services, wakes, and troubleshooting.
- [Host TaskParking](docs/HOSTED.md) — HTTPS, sign-in, and user provisioning.
- [Test TaskParking](CONTRIBUTING.md#testing-paths) — automated checks and real-agent tests.

Building an MCP server? Use [taskparking-server](packages/taskparking-server/)
or implement the [ticket convention](docs/SERVER_CONVENTION.md) directly.
TaskParking is [MIT licensed](LICENSE).

## Credits

Session discovery and resume-command templates are adapted from
[megamen32/agent-resume](https://github.com/megamen32/agent-resume) (MIT).
