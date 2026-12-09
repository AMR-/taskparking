# Deploying TaskParking

This guide covers installing TaskParking, wiring it into each agent, running
the daemon, configuring wakers and the inbound webhook receiver, and fixing
things when they go wrong. For what the tools do, see [USAGE.md](USAGE.md).
For tests, see [CONTRIBUTING.md](../CONTRIBUTING.md).

- [1. What gets installed](#1-what-gets-installed)
- [2. Prerequisites](#2-prerequisites)
- [3. Install](#3-install)
- [4. Register with your agents](#4-register-with-your-agents)
- [5. Run the daemon](#5-run-the-daemon)
- [6. Configuration](#6-configuration)
- [7. Upstream servers](#7-upstream-servers)
- [8. Wakers](#8-wakers)
- [9. Inbound webhook receiver](#9-inbound-webhook-receiver)
- [10. Verify the install](#10-verify-the-install)
- [11. Files, logs and state](#11-files-logs-and-state)
- [12. Upgrade and uninstall](#12-upgrade-and-uninstall)
- [13. Troubleshooting](#13-troubleshooting)
- [14. Security notes](#14-security-notes)
- [15. Local mode vs hosted mode](#15-local-mode-vs-hosted-mode)

---

## 1. What gets installed

TaskParking runs as two processes from one Python package:

| process | started by | lifetime | job |
|---|---|---|---|
| **front** (`taskparking serve`) | your agent, as a stdio MCP server | the agent session | shows the tools to the model; detects which agent and session it is running under; forwards every call to the daemon |
| **daemon** (`taskparking daemon`) | the first front that needs it, or a launchd/systemd service | until stopped | stores parks, polls upstreams and timers, runs wakers, optionally serves the webhook receiver |

There is one daemon per user (strictly, one per `TASKPARKING_HOME`). Every
agent on the machine shares it, so a park made from Codex can be resumed
from Claude Code.

The front and daemon talk over a Unix socket at `~/.taskparking/daemon.sock`
(on Windows, a loopback TCP port written to `~/.taskparking/daemon.port`).

## 2. Prerequisites

| requirement | why | check |
|---|---|---|
| Python ≥ 3.11 | `tomllib`, modern typing | `python3 --version` |
| [uv](https://docs.astral.sh/uv/) | installs the workspace and runs commands | `uv --version` |
| At least one agent CLI, logged in | something to park from and to resume | `claude --version`, `codex --version`, `opencode --version` |
| macOS, Linux, or WSL2 | the daemon service installer covers launchd and systemd | WSL2 notes in §5.3a; native Windows works with a manual daemon (§5.3) |
| Optional: `notify-send` (Linux) | desktop notifications (WSL2 uses Windows toasts instead) | `which notify-send` |
| Optional: Tailscale, cloudflared or ngrok | exposing the webhook receiver | see §9 |

Version notes that matter:

- **Claude Code ≥ 2.1.154** passes `CLAUDE_CODE_SESSION_ID` to stdio MCP
  servers, which is how TaskParking learns the session to resume. Older
  versions fall back to scanning `~/.claude/projects/` (less reliable).
- **Claude Code ≥ 2.1.304** speaks MCP Tasks itself in interactive
  sessions. TaskParking passes task handles straight through in that case.
  Headless `claude -p` runs, which is what the command waker uses, never get
  Tasks, so they rely on TaskParking.

## 3. Install

### 3.1 From a clone (recommended until it's on PyPI)

```bash
git clone <your-repo-url> taskparking
cd taskparking
uv sync            # creates .venv with both packages (editable) and test deps
uv run taskparking --version
```

Then use `uv --directory /abs/path/to/taskparking run taskparking …` in
agent configs, so the command works from any directory.

### 3.1a What uv installs, and where

[uv](https://docs.astral.sh/uv/) is a single-binary Python project
manager. It replaces `pip`, `venv` and `pyenv` for this repo. It does **not**
install packages machine-wide or need `sudo`:

| what | where | shared? |
|---|---|---|
| the `uv` binary | `~/.local/bin/uv` (official installer) | per user |
| this project's environment | `taskparking/.venv/` | this checkout only |
| downloaded packages (cache, hard-linked into `.venv`) | `~/.cache/uv` | per user; safe to delete |
| a Python interpreter, if none ≥ 3.11 is found | `~/.local/share/uv/python` | per user |

`uv sync` creates `.venv` inside the checkout and installs both packages
into it. Your other environments (micromamba, conda, pyenv, system Python)
are untouched, and it doesn't use them either.

To keep **everything** inside the checkout (no cache or interpreter in your
home directory):

```bash
cd taskparking
export UV_CACHE_DIR="$PWD/.uv/cache" UV_PYTHON_INSTALL_DIR="$PWD/.uv/python"
uv sync
```

Deleting the checkout then removes every trace except the uv binary.

To use a Python you already have (for example from a micromamba env)
instead of letting uv pick or download one:

```bash
uv sync --python "$(micromamba run -n myenv which python)"
```

At runtime, agents start TaskParking with `uv --directory <checkout> run …`,
which reuses `.venv` and downloads nothing once `uv sync` has run. If you'd
rather agents didn't invoke uv at all, point them straight at the
environment's entry point: `<checkout>/.venv/bin/taskparking serve`.

### 3.2 Straight from git, no clone

```bash
uvx --from "git+https://github.com/<you>/taskparking#subdirectory=packages/taskparking" taskparking --version
```

Use the same `uvx --from … taskparking serve` as the agent's MCP command.
uvx caches the environment; pass `--refresh` to pick up new commits.

### 3.3 Pin FastMCP

`pyproject.toml` allows `fastmcp>=4,<5`. Once the test suite passes on your
machine, pin the exact versions you tested:

```bash
uv pip show fastmcp fastmcp-tasks | grep -E '^(Name|Version)'
# then in packages/taskparking/pyproject.toml and packages/taskparking-server/pyproject.toml:
#   "fastmcp==4.x.y", "fastmcp-tasks==4.x.y"
uv lock && uv sync
```

The project pins both packages in two files on purpose: the server helper
publishes separately and must not pull in the core.

## 4. Register with your agents

In every case the MCP server is named **`taskparking`** and its command is
`taskparking serve` (or plain `taskparking`). Replace `/abs/path/to/taskparking`
with your clone.

The daemon finds *other* servers (the ones you park on) by reading these
same config files, so register those the normal way too. Nothing needs
registering twice. See §7.

### 4.1 Claude Code

```bash
claude mcp add --scope user taskparking -- uv --directory /abs/path/to/taskparking run taskparking serve
claude mcp list
```

- `--scope user` puts it in `~/.claude.json` for every project. Use
  `--scope project` to write `./.mcp.json` instead (checked into the repo).
- Inside a session, `/mcp` should list `taskparking` as connected.

### 4.2 Codex

With the CLI:

```bash
codex mcp add taskparking -- uv --directory /abs/path/to/taskparking run taskparking serve
```

Or in `~/.codex/config.toml` (`$CODEX_HOME/config.toml` if you set
`CODEX_HOME`):

```toml
[mcp_servers.taskparking]
command = "uv"
args = ["--directory", "/abs/path/to/taskparking", "run", "taskparking", "serve"]

# an HTTP server you park on, e.g. a hosted delay-server
[mcp_servers.delay-server]
url = "https://delay.example.com/mcp"
# bearer_token_env_var = "DELAY_TOKEN"     # sends Authorization: Bearer $DELAY_TOKEN
```

A project can carry its own `.codex/config.toml`. Codex loads it only after
you trust the folder (it asks the first time you run `codex` there).
TaskParking's daemon reads it for parks made in that folder whether or not
you've trusted it yet, so trust it before relying on it.

For the `command` waker to finish work unattended, the resumed
`codex exec` run must be allowed to write. Its default sandbox is
read-only. In the project's (or your) config:

```toml
sandbox_mode = "workspace-write"
approval_policy = "never"
```

The older `--full-auto` flag is deprecated in favour of
`--sandbox workspace-write`.

### 4.3 OpenCode

With the CLI (add `--global` for every project):

```bash
opencode mcp add taskparking -- uv --directory /abs/path/to/taskparking run taskparking serve
opencode mcp add delay-server --url https://delay.example.com/mcp
```

Or in `./opencode.json` (project) or `~/.config/opencode/opencode.json`
(global). The shape depends on the major version:

```jsonc
// OpenCode v2: servers live under mcp.servers
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "taskparking": {
        "type": "local",
        "command": ["uv", "--directory", "/abs/path/to/taskparking", "run", "taskparking", "serve"]
      },
      "delay-server": { "type": "remote", "url": "https://delay.example.com/mcp", "oauth": false }
    }
  }
}
```

```jsonc
// OpenCode v1: servers directly under mcp
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "taskparking": {
      "type": "local",
      "command": ["uv", "--directory", "/abs/path/to/taskparking", "run", "taskparking", "serve"],
      "enabled": true
    }
  }
}
```

TaskParking's discovery reads both shapes, honours `"enabled": false` and
`"disabled": true`, and expands OpenCode's `{env:NAME}` references the
same way as `${NAME}`.

The `command` waker resumes OpenCode with `opencode run --session <id>`.
(`opencode --session <id> --prompt …` opens the interactive TUI, which
can't run under the daemon.) If the resumed run stops at a permission
prompt, allow edits in the project config: v1 uses
`"permission": {"edit": "allow"}`, v2 an ordered `"permissions"` list of
`{"action", "resource", "effect"}` rules.

### 4.4 Cursor and other MCP clients

Any client that can launch a stdio MCP server works. Use the same command
and args. The front reports `agent: "unknown"` for clients it can't
identify. Parks still work, but the `command` waker can't resume an
unknown agent, so set `[wakers].default = "notify"` (the default) or
`webhook`.

### 4.5 HTTP instead of stdio

For a client that only takes a URL:

```bash
uv run taskparking serve --http 8765     # Streamable HTTP on 127.0.0.1:8765/mcp
```

In HTTP mode the front can't see the agent's environment or working
directory, so origin detection is weak. Pass `session_id` and
`origin_agent` to `park` explicitly if you want the command waker.

## 5. Run the daemon

You have two options. You can use both: the service runs the daemon, and
auto-start does nothing because one is already running.

### 5.1 Auto-start (zero setup)

With `[daemon].auto_start = true` (the default), the first front that
needs the daemon starts it detached. It:

- survives the agent session ending,
- does **not** survive a reboot or logout,
- inherits the environment of the front that started it. That
  environment comes from your agent, so it usually includes the right
  `PATH` and any API keys the upstreams need.

Parks are in SQLite, so after a reboot the next front restarts the daemon
and polling resumes. Timers that came due while the machine was off fire
on the first tick.

### 5.2 Service (recommended for multi-day parks)

```bash
uv run taskparking install-service      # launchd on macOS, systemd --user on Linux
uv run taskparking status
```

Run it **from the shell whose environment you want the daemon to have**.
The installer copies these variables into the service definition:

- `PATH`, `HOME`, `LANG`, `CODEX_HOME`, `XDG_CONFIG_HOME`, `XDG_DATA_HOME`
- every `TASKPARKING_*` variable
- anything named in `TASKPARKING_SERVICE_ENV`, comma-separated, e.g.
  ```bash
  TASKPARKING_SERVICE_ENV="EXPERT_DESK_TOKEN,SLACK_WEBHOOK_URL" uv run taskparking install-service
  ```

`PATH` matters most. The command waker runs `claude`, `codex` or `opencode`,
and services otherwise get a minimal `PATH` that usually lacks them. If you
install a new agent CLI somewhere else, re-run `install-service`.

Because those values can include secrets, they are **not** written into the
world-readable unit file. On Linux they go to
`~/.taskparking/service.env` (mode 600), referenced with `EnvironmentFile=`;
on macOS the plist itself is written mode 600. Re-running
`install-service` rewrites them, so rotate a secret by exporting the new
value and re-running it.

If an auto-started daemon is already running when the service starts, the
service's daemon sees the lock, exits cleanly, and isn't restarted in a
loop. Run `taskparking stop` once and the service takes over on its next
start.

Where the unit files go:

- macOS: `~/Library/LaunchAgents/com.taskparking.daemon.plist`
  (`launchctl list | grep taskparking`)
- Linux: `~/.config/systemd/user/taskparking.service`
  (`systemctl --user status taskparking`, `journalctl --user -u taskparking`)

On Linux, to keep the daemon running while you're logged out:
`loginctl enable-linger "$USER"`.

### 5.3 Windows

There's no service installer. Run `taskparking daemon` from Task
Scheduler at logon, or rely on auto-start. The front and daemon use a
loopback TCP port instead of a Unix socket. Desktop notifications use a
PowerShell toast.

### 5.3a WSL2

TaskParking runs inside WSL2 exactly as on native Linux (the agents, the
daemon and the upstream servers are all Linux processes), with these
differences:

- **Keep the checkout and `~/.taskparking` on the Linux side** (for
  example `~/src/taskparking`), not under `/mnt/c`. The daemon's Unix
  socket doesn't work on the Windows filesystem, and uv is much slower
  there.
- **Desktop notifications** appear as Windows toasts. Inside WSL the
  notifier calls `powershell.exe` through WSL interop instead of
  `notify-send` (which usually has nothing to talk to in WSL). Interop is on
  by default; if `powershell.exe` isn't reachable, parks still work and
  you just don't get the popup. Slack and email work the same as anywhere.
- **The service** (`install-service`) needs systemd. Recent WSL Ubuntu
  images enable it; if not, add
  ```ini
  [boot]
  systemd=true
  ```
  to `/etc/wsl.conf`, run `wsl.exe --shutdown` from Windows, and reopen
  WSL. `install-service` tells you if systemd isn't running. Without it,
  auto-start still works.
- **WSL can stop the Linux VM** some time after the last WSL terminal
  closes, which stops the daemon too. Parks are safe in SQLite and resume
  when WSL starts again, but nothing is polled or woken while it's down.
  For multi-hour parks, keep a WSL terminal open, or raise the idle
  timeout (`vmIdleTimeout` in `%UserProfile%\.wslconfig`) and check with
  `wsl.exe -l -v` that the distro stays running.
- **Agents installed on the Windows side** (a Windows build of Claude Code,
  say) can't be resumed by the daemon running in WSL. Install the agent
  CLIs inside WSL.

### 5.4 Sleep, reboots and clocks

- If the machine is asleep, nothing polls. On wake, due parks are checked
  on the next tick (every 2 s by default).
- Timer parks store absolute times, so a reboot doesn't shift them.
- Parks expire after `[daemon].default_expiry_hours` (7 days by default)
  unless `park` is given `expires_in_hours`. An expired park wakes with
  outcome `expired`.

## 6. Configuration

Config is optional. Create one from the annotated example:

```bash
uv run taskparking config init      # writes ~/.taskparking/config.toml (won't overwrite)
uv run taskparking config path      # where it is
uv run taskparking config example   # print the annotated example
```

Override locations with `TASKPARKING_HOME` (directory, default
`~/.taskparking`) and `TASKPARKING_CONFIG` (file). The daemon reads config
at startup. After editing, run `taskparking stop` and let the next call
auto-start it, or restart the service.

Sections at a glance (full comments are in `taskparking.example.toml`):

| section | key settings |
|---|---|
| `[daemon]` | `tick_seconds`, `idle_upstream_seconds`, `default_expiry_hours`, `auto_start` |
| `[discovery]` | `claude_code`, `codex`, `opencode`, `project_mcp_json`: which host configs to read |
| `[upstreams.<name>]` | `url` + `headers`, or `command` + `args` + `env`; `spawn = "auto" \| "never"` |
| `[webhook_receiver]` | `enabled`, `host`, `port`, `public_url`, `secret`, `max_body_bytes` |
| `[wakers]` | `default` = `notify` \| `command` \| `webhook` \| a target name; `retries`, `retry_backoff_s` |
| `[wakers.command]` | per-agent templates, `timeout_seconds`, `grace_seconds` |
| `[wakers.webhook]` | `url`, `secret` for the outbound POST |
| `[notify]` | `contacts_file`, `default`, `on`, `webhook_secret`; `[notify.routes.<method>]` ([NOTIFICATIONS.md](NOTIFICATIONS.md)) |
| `[targets.<name>]` | named wake targets: `power_automate`, `chatgpt`, `webhook` ([HOSTED.md](HOSTED.md#6-wake-targets)) |
| `[store]` | `backend` = `sqlite` \| `postgres`, `dsn` |
| `[hosted]`, `[remote]`, `[relay]` | the hosted profile ([HOSTED.md](HOSTED.md)) |

Any string value can reference environment variables as `${NAME}`. They
expand from the **daemon's** environment at the moment they're used and
are never written to the store or logs.

## 7. Upstream servers

An upstream is any MCP server you park on: ExpertDesk, `hello-long-running-task-agent`,
`slow-experiment`. The daemon must reach it after your session has ended,
so it needs to know how to connect.

### 7.1 Discovery (usually all you need)

The daemon reads the same configs your agents do. Precedence, highest first:

1. `[upstreams.<name>]` in TaskParking's config
2. `./.mcp.json` in the directory where the park was made
3. `./.codex/config.toml` in that directory (Codex project config)
4. `./opencode.json[c]` in that directory (OpenCode project config)
5. `~/.claude.json`: user-scope servers, plus the project-scope entries for
   that directory
6. `$CODEX_HOME/config.toml` (default `~/.codex/config.toml`) `[mcp_servers.*]`
7. OpenCode global `~/.config/opencode/opencode.json[c]` (`mcp` or `mcp.servers`)

The daemon doesn't see servers passed only on a command line (for example
`claude --mcp-config file.json`). Put those in `.mcp.json` or TaskParking's
own config. If a park names a server the daemon hasn't seen, it re-reads
these files before giving up, so adding a server doesn't need a restart.

Entries named `taskparking` are ignored. Check what it found with:

```bash
uv run taskparking discover      # redacted: env/header *names* only, never values
```

### 7.2 Stdio vs HTTP upstreams

- **HTTP upstreams** (`url`) are used as-is. Nothing is spawned. Prefer
  these where you can.
- **Stdio upstreams** (`command`) are spawned by the daemon **as its own
  instance**: lazily, when a park first needs it; one instance shared by
  all parks on that server; stopped `idle_upstream_seconds` after the last
  park ends. It runs with `TASKPARKING_WATCHER=1` in its environment.

That second instance is the important caveat. It only works if the server
keeps its state outside the process, for example tickets in a database or
a remote backend. Servers built with `taskparking-server` do this by
default (SQLite). A stdio server that keeps work in memory can only be
parked through `call`, where the daemon holds the connection, and only
until the daemon restarts.

### 7.3 Explicit entries and overrides

```toml
[upstreams.expert-desk]
url = "https://expert-desk.example.com/mcp"
headers = { Authorization = "Bearer ${EXPERT_DESK_TOKEN}" }

[upstreams.legacy-tool]
command = "uvx"
args = ["legacy-tool-mcp"]
env = { LEGACY_KEY = "${LEGACY_KEY}" }
spawn = "never"     # don't let the daemon start a second copy; parks go to blocked_auth instead
```

Use `spawn = "never"` for servers that hold lock files, assume a single
instance, or pop up a login at startup.

### 7.4 Auth failures

If the daemon can't start or authenticate to an upstream, the park moves
to **`blocked_auth`**, the notify waker fires once, and polling stops. Fix
the credentials (or start the server once interactively so it can log in),
then `taskparking cancel <id>` and re-park. Automatic retry from
`blocked_auth` isn't supported yet.

## 8. Wakers

A waker runs when a park finishes. Pick a default in `[wakers].default`;
the model can override it per park.

Whatever the waker, **people are notified after every wake attempt**
(and when a park needs a human: `input_required`, `blocked_auth`). Who
and how is set by the contacts file and `[notify]`; see
[NOTIFICATIONS.md](NOTIFICATIONS.md). Out of the box that's a desktop
toast to you.

### 8.1 `notify` (default)

Starts no agent. The park is marked finished and its contacts are told
("P-… is done; tell your agent: resume P-…"). Desktop toasts use
`osascript` (macOS), `notify-send` (Linux), or a PowerShell toast
(Windows and WSL2). If nothing can be delivered, the park still completes
and `resume` still works; `taskparking notifications P-…` shows what
happened.

### 8.2 `command`: resume the agent's own session

This runs the originating agent headlessly, continuing the same session,
with a short prompt telling it to call `resume`. Default templates (verified
2026-12-03; re-verify when you upgrade an agent):

| agent | with a session id | without one |
|---|---|---|
| Claude Code | `claude --print --resume {session} {prompt}` | `claude --print --continue {prompt}` |
| Codex | `codex exec -C {cwd} resume {session} {prompt}` | `codex exec -C {cwd} resume --last {prompt}` |
| OpenCode | `opencode run --session {session} {prompt}` | `opencode run --continue {prompt}` |

Override any of them in `[wakers.command]` using the keys `claude`,
`claude_no_session`, `codex`, `codex_no_session`, `opencode`,
`opencode_no_session`. Placeholders are `{session}`, `{cwd}`, `{prompt}`
and `{parked_id}`. Each placeholder becomes exactly **one** argument, never
re-parsed by a shell, so the prompt can't inject commands. Session ids and
agent names are also validated when a park is created (letters, digits,
`. _ : -`, never starting with `-`), so a session id can't smuggle in a
flag such as `--dangerously-skip-permissions`.

Each run's output goes to `~/.taskparking/wakes/<parked_id>-<time>.log`.
The daemon waits up to `grace_seconds` (3) during startup before moving
the run to the background. The park stays `waking` while the command
runs. A nonzero exit or `timeout_seconds` (1800) marks it `wake_failed`;
the handoff and result remain available. A zero exit means the command
finished successfully, not that TaskParking verified the agent's work.

Check what will be detected from a given terminal:

```bash
uv run taskparking whoami
```

Non-interactive runs need permission to act, because nobody is there to
answer a prompt. Grant it per project rather than with a blanket
"skip permissions" flag in the template:

| agent | where | what |
|---|---|---|
| Claude Code | `.claude/settings.local.json` | `enabledMcpjsonServers` for the project's servers; `permissions.allow` for `Edit`, `Write`, and `mcp__<server>__*` |
| Codex | `.codex/config.toml` (trusted folder) | `sandbox_mode = "workspace-write"`, `approval_policy = "never"` |
| OpenCode | `opencode.json` | allow `edit` (v1 `permission`, v2 `permissions`) |

`examples/agents/setup.py` writes exactly these for a test folder; see
[examples/agents/README.md](../examples/agents/README.md).

### 8.3 `webhook`: outbound signed POST

```toml
[wakers.webhook]
url = "https://n8n.example.com/webhook/taskparking"
secret = "${TASKPARKING_WEBHOOK_SECRET}"
```

Body: `{"event": "taskparking.park.completed", "outcome", "parked", "prompt", "sent_at"}`.
Header `X-TaskParking-Signature: sha256=<hex HMAC-SHA256 of the raw body>`.
Verify it on the receiving side like this:

```python
import hmac, hashlib
def ok(secret: str, body: bytes, header: str) -> bool:
    want = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, header or "")
```

### 8.4 Waker failures

If a waker raises (the command exits non-zero within the grace period, or
the webhook returns ≥ 300), the park becomes **`wake_failed`**. The result
is kept and `resume` works. Fix the cause, then:

```bash
uv run taskparking retry-wake P-xxxxxx
```

## 9. Inbound webhook receiver

This is the other direction from §8.3: it lets an outside system *finish* a
park by POSTing to a one-time URL. Use it when the thing you're waiting on
can call back, so the daemon doesn't have to poll: a CI job, a script, a
service like a help-desk backend, or a person with `curl`.

### 9.1 Enable

```toml
[webhook_receiver]
enabled = true
host = "127.0.0.1"
port = 8787
# public_url = "https://my-laptop.tail1234.ts.net"     # set once exposed (9.3)
# secret = "${TASKPARKING_INBOUND_SECRET}"             # strongly recommended once exposed
```

Restart the daemon. `taskparking status` shows `webhook_receiver` with its
URL. From then on, a `park` with `{"kind": "webhook"}` returns a
`webhook_url`.

If `secret` references a variable (`${TASKPARKING_INBOUND_SECRET}`) that
isn't set in the daemon's environment, the daemon refuses to start the
receiver rather than silently accepting unsigned POSTs. This matters for
auto-started daemons, which inherit the agent's environment, not your
shell's: export the variable where your agent runs, or use the service
installer (§5.2) with `TASKPARKING_SERVICE_ENV=TASKPARKING_INBOUND_SECRET`.
The outbound webhook waker applies the same rule to `[wakers.webhook].secret`.

### 9.2 Protocol

| request | effect |
|---|---|
| `POST /webhook/<token>` with a JSON body | park completes with outcome `done`; the body becomes the result |
| `POST /webhook/<token>?outcome=failed` | park completes with outcome `failed` |
| body `{"status": "done", "result": X}` | ticket-convention callback ([SERVER_CONVENTION.md](SERVER_CONVENTION.md#level-3-push-completion)): park completes with result `X` |
| body `{"status": "failed", "error": "…"}` | park completes with outcome `failed` |
| either of the above with `ticket_id` and/or `continuation` (convention v1.1) | unwrapped the same way |
| empty body | result is `null` |
| signed MCP Events delivery (headers `webhook-id`, `webhook-timestamp`, `webhook-signature`), body an event `{eventId, name, timestamp, data, cursor?}` | checked against the park's own `whsec_` secret (the `webhook_secret` / `callback` in the park reply). A `ticket.finished` event's `data` is unwrapped like a ticket callback; any other event becomes the result as is |
| signed `{"type": "verification", "challenge": "…"}` | answered `200 {"challenge": "…"}` (an Events server checking the URL before delivering) |
| signed `{"type": "gap", …}` / `{"type": "terminated", "error": …}` | acknowledged / park fails with the error |
| `GET /healthz` | `200 {"ok": true}` |
| `GET /.well-known/mcp-webhook-receiver.json` | `200 {"receivers": ["/webhook/"]}` (MCP Events receiver document) |

Responses: `200` completed · `400` invalid JSON · `401` bad or missing
signature (when `secret` is set, or a signed delivery that doesn't verify
or is over 5 minutes old) · `404` unknown token · `405` wrong method ·
`409` already completed, cancelled or expired · `410` a signed delivery to
a park that is already closed (the sender stops retrying) · `411` chunked
body · `413` too large.

A park completes once. Retries and replays get `409` (or `410` when
signed), so a sender that retries on timeout can't wake the agent twice.

`require_signature = true` makes parks accept only signed deliveries. The
signing scheme is Standard Webhooks as the MCP Events extension profiles
it; `taskparking_server.callbacks` and fastmcp-events both produce it.

### 9.3 Expose it beyond your machine

Keep `host = "127.0.0.1"` and put a tunnel in front. Don't bind `0.0.0.0`
on a laptop.

```bash
# Tailscale Funnel (stable URL, HTTPS)
tailscale funnel --bg 8787
#   → https://<machine>.<tailnet>.ts.net  ; set public_url to that

# Cloudflare quick tunnel (URL changes every run)
cloudflared tunnel --url http://127.0.0.1:8787

# ngrok
ngrok http 8787
```

Set `public_url` to the tunnel's base URL and restart the daemon, so the
`webhook_url` handed to agents is the public one. Once the receiver is
exposed, set `secret`.

### 9.4 Sending a completion

With `curl` and `openssl`:

```bash
URL="https://…/webhook/<token>"
BODY='{"answer": "Deploys go through the release action."}'
SIG="sha256=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$TASKPARKING_INBOUND_SECRET" -r | cut -d' ' -f1)"
curl -sS -X POST -H 'Content-Type: application/json' -H "X-TaskParking-Signature: $SIG" --data "$BODY" "$URL"
```

From Python:

```python
import hmac, hashlib, json, urllib.request
body = json.dumps({"answer": "…"}).encode()
sig = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
req = urllib.request.Request(URL, data=body, method="POST",
      headers={"Content-Type": "application/json", "X-TaskParking-Signature": sig})
urllib.request.urlopen(req).read()
```

Without the receiver, or from the same machine:
`uv run taskparking webhook-deliver <token> '{"answer": "…"}'` (add `--failed`).

## 10. Verify the install

Run these in order. Each one checks something the next depends on.

```bash
uv run taskparking --version                 # package installed
uv run pytest -q                             # the test suite (CONTRIBUTING.md)
uv run taskparking status                    # daemon reachable? (start one with `discover` if not)
uv run taskparking discover                  # upstreams visible?
uv run taskparking whoami                    # run inside an agent's shell tool to see detection
```

Then do a timer park end to end without any agent:

```bash
uv run python - <<'EOF'
import asyncio
from taskparking.config import load_config
from taskparking.daemon import connect
async def main():
    c = await connect(load_config())
    note = "## Original request\ntest\n## Blocked on\ntimer\n## What to do per outcome\nnothing\n## How to verify\nn/a"
    print(await c.call("park", handoff=note, wait_on={"kind": "timer", "in_seconds": 5}, origin={"agent": "unknown"}, waker="notify"))
asyncio.run(main())
EOF
sleep 8 && uv run taskparking list
```

You should get a desktop notification and a `done` park in the list.
After that, try the agent walkthroughs in [USAGE.md](USAGE.md#walkthroughs)
and the smoke tests in [CONTRIBUTING.md](../CONTRIBUTING.md#smoke-tests-with-real-agents).

## 11. Files, logs and state

Everything lives under `TASKPARKING_HOME` (default `~/.taskparking`):

| path | what |
|---|---|
| `config.toml` | your config (optional) |
| `parked.sqlite` | all parks: notes, status, results. Back it up if parks matter. |
| `daemon.sock` / `daemon.port` | front ↔ daemon socket |
| `daemon.lock` | single-daemon lock (an OS file lock, released automatically if the daemon dies) |
| `service.env` | environment for the systemd service, mode 600 (Linux, after `install-service`) |
| `daemon.log` | daemon log (auto-started); services also log here |
| `wakes/*.log` | output of each command-waker run |
| `contacts.yaml` | your contacts, if `[notify].contacts_file` points here ([NOTIFICATIONS.md](NOTIFICATIONS.md)) |
| `tokens.json` | hosted: API tokens, hashed, mode 600 ([HOSTED.md](HOSTED.md)) |
| `tenants/<id>/` | hosted, several companies: per-company `contacts.yaml` and `wakers.toml` |
| `relay.log` | laptop relay log (macOS service) |

Set `TASKPARKING_LOG=DEBUG` before starting the daemon for verbose logs.
Results are stored in plain text in `parked.sqlite`, so treat that file as
sensitive if your upstreams return sensitive data.

## 12. Upgrade and uninstall

Upgrade:

```bash
cd taskparking && git pull && uv sync
uv run taskparking stop          # next call auto-starts the new version
# or, with the service: re-run install-service (also refreshes PATH)
```

The store schema is created with `CREATE TABLE IF NOT EXISTS`. v0.x makes
no migration promises; check release notes before upgrading with parks in
flight.

Uninstall:

```bash
uv run taskparking uninstall-service
uv run taskparking stop
claude mcp remove taskparking            # and remove it from Codex/OpenCode configs
rm -rf ~/.taskparking                     # deletes all parks
```

## 13. Troubleshooting

| symptom | likely cause | fix |
|---|---|---|
| Tool calls fail with "TaskParking daemon unavailable" | auto-start disabled, or the daemon crashed on start | `uv run taskparking daemon --foreground` to see the error; check `daemon.log` |
| `status` says the daemon isn't running but `discover` works | `status` never auto-starts; `discover` does | expected |
| "unknown upstream 'x'" on park | server isn't in any host config the daemon reads, or was registered in a different project | `taskparking discover`; add `[upstreams.x]` |
| Park stuck in `waiting` | upstream unreachable (check `last_error` in `resume`), or the ticket is genuinely pending | `taskparking resume <id>`; `daemon.log` shows backoff messages |
| Park in `blocked_auth` | daemon couldn't spawn or authenticate to the upstream | §7.4 |
| Park `done` but the agent never resumed | waker is `notify` (it only notifies), or the command waker failed after its grace period | check the `waker` field; read `wakes/<id>-*.log` |
| Park `wake_failed` | waker raised | read `last_error`, fix, `taskparking retry-wake <id>` |
| Command waker: "origin agent unknown" | front couldn't identify the agent | run `taskparking whoami` from the agent's shell tool; pass `origin_agent` to `park` |
| Command waker: `claude`/`codex` not found | service `PATH` lacks the CLI | re-run `install-service` from a shell where `which claude` works |
| Resumed Claude Code session stalls | it hit a permission prompt in `--print` mode | allow the needed tools in project settings (§8.2) |
| Codex resume runs in the wrong directory | park made without a `cwd` | the template passes `-C {cwd}`; make sure the front ran inside the project |
| Webhook POST returns 401 | `secret` set but signature missing or computed over different bytes | sign the exact bytes you send (§9.4) |
| Webhook POST returns 409 | already delivered, cancelled or expired | `taskparking resume <id>` |
| "handoff note looks like it contains a secret" | the secret detector matched | remove the credential; notes are plain text |
| `call` parks fail after a daemon restart with `reattach_unsupported` | fastmcp-tasks isn't installed in the daemon's environment | `uv sync` (it's a dependency); then re-run the `call` |
| a `call` park expired early with "ttlMs ran out" | the upstream server gave its task a short lifetime | ask the server's author for a longer `ttlMs`, or re-run the work |

## 14. Security notes

- **Command wakers run only templates from your local config.** Nothing a
  model or an upstream sends is ever used as a command; values go into
  placeholders as single arguments.
- **Upstream results and webhook bodies are untrusted.** The wake prompt
  labels them as data, not instructions. That reduces prompt-injection risk
  but doesn't eliminate it. Choose agent permissions for resumed sessions
  with that in mind.
- **Secrets stay references.** Upstream env vars and headers are read from
  host configs or `${VAR}` at connection time, held in daemon memory, and
  never written to the store or logs. `discover` and `parking_status` show
  env and header *names* only, strip URL query strings, and redact
  arguments that follow flags like `--token` or `--api-key`. The one place
  values are written is the service environment file (§5.2), mode 600.
- **Project configs are trusted.** The daemon runs stdio servers listed in a
  project's `.mcp.json` or `opencode.json` when a park made in that
  directory names them, without the approval prompt your agent may show
  for project-scoped servers. Only park from projects whose MCP configs you
  trust, or disable `[discovery].project_mcp_json` and list upstreams in
  TaskParking's own config.
- **Webhook secrets fail closed.** A configured secret that expands to
  empty stops the receiver from starting (§9.1).
- **Handoff notes are scanned** for common credential patterns and
  rejected if one matches. That's a backstop, not a guarantee.
- **The local socket** is created mode 600 and `~/.taskparking/` mode 700.
  Anyone who can run commands as you can still use it.
- **Origin fields are validated.** Session ids and agent names that reach the
  command waker are checked against a strict pattern, so a model (or an
  injected upstream result steering a model) can't turn them into CLI flags.
- **Desktop notifications never execute text.** The notification body
  (which previews upstream results) is passed to `osascript`, `notify-send`
  and PowerShell as data, never spliced into a script.
- **Webhook URLs are capabilities.** Anyone holding one can complete that
  park. Once the receiver is exposed, set `secret`, and send URLs only to
  the system meant to call them.
- **The store holds results in plain text.** Protect `~/.taskparking/`
  like any other local data.
- **Notifications are pointers.** They name the park and say how to resume
  it; they never contain the result or the handoff note. Parks can only
  notify contact ids from your contacts file, never addresses a model
  makes up.
- **Hosted:** see [HOSTED.md §9](HOSTED.md#9-security) for sign-in, tenant
  isolation and what signed-in callers can and can't make the daemon do.

## 15. Local mode vs hosted mode

Everything above is the **local profile**: one daemon per user, on that
user's machine, able to resume local agent CLIs. The same daemon can also
run the **hosted profile** (`[hosted] enabled = true`): an HTTPS endpoint
that Copilot Studio agents, ChatGPT workspace agents and laptops use at
the same time, with sign-in and per-user parks. See [HOSTED.md](HOSTED.md).

| | local profile | hosted profile |
|---|---|---|
| runs on | your machine | a server (VM, container), behind TLS |
| agents reach it via | stdio front (launched by the agent) | MCP over HTTPS; laptops via `[remote]` |
| store | SQLite | SQLite, or Postgres for several instances |
| users | one (you) | many: API tokens and/or company sign-in, per-user parks |
| resumes local CLIs | yes (command waker) | through the laptop's `taskparking relay` |
| wakers | notify, command, webhook, targets | notify, webhook, targets (Power Automate, ChatGPT), relay |
| how results arrive | polling (tickets, tasks) or webhook | webhook push (polling only for admin-allowed upstreams) |
