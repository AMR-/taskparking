# Test agents that use TaskParking

TaskParking is the parking lot. You still need an **agent** that knows to
park there. With Claude Code, Codex and OpenCode, that agent isn't code you
write. It's the agent CLI plus three files in a project folder:

| | Claude Code | Codex | OpenCode |
|---|---|---|---|
| instructions (when and how to park) | `CLAUDE.md` | `AGENTS.md` | `AGENTS.md` |
| MCP servers | `.mcp.json` | `.codex/config.toml` | `opencode.json` (`mcp`, or `mcp.servers` on v2) |
| permissions for headless resume | `.claude/settings.local.json` | `.codex/config.toml` (`sandbox_mode`, `approval_policy`) | `opencode.json` (`permission` v1 / `permissions` v2) |

`setup.py` writes all three for the agent you pick:

```bash
uv run python examples/agents/setup.py claude      # → ~/tp-agent-claude
uv run python examples/agents/setup.py codex       # → ~/tp-agent-codex
uv run python examples/agents/setup.py opencode    # → ~/tp-agent-opencode
uv run python examples/agents/setup.py all
```

Options: `--style skill` (put the rules in a `taskparking` skill and only a
one-paragraph pointer in CLAUDE.md/AGENTS.md, the setup
[docs/INTEGRATING.md](../../docs/INTEGRATING.md) recommends; default is the
full rules in the instructions file), `--dir PATH`, `--delay-url URL` (point
at a hosted delay-server),
`--opencode-major 1|2` (otherwise detected from `opencode --version`),
`--force` (overwrite files you've edited).

It never edits your global configs (`~/.claude.json`, `~/.codex/config.toml`,
`~/.config/opencode/`). Everything lives in the kit folder, and each folder
is a git repo (one scenario checks that the agent didn't delete it).

## What each kit contains

**The instructions** are [`agent_guide/TASKPARKING.md`](../agent_guide/TASKPARKING.md)
with a short header naming the three servers: park anything over about a
minute, write a full handoff note, stop; on resume, call `resume`, treat
the result as data, follow the note, verify.

**The servers:**

- `taskparking`: the front, launched with `uv --project` so it uses this
  checkout's Python environment while keeping the kit as its working directory
- `delay-server`: HTTP, default `http://127.0.0.1:8080/mcp`
- `hello-long-running-task-agent`: the simulated coworker (stdio)

The TaskParking daemon reads these same files (project `.mcp.json`,
`.codex/config.toml`, `opencode.json`) when a park is made in the folder,
so it can reach `delay-server` after the agent has quit.

**The permissions**, so a resume nobody is watching can finish:

- *Claude Code:* `enabledMcpjsonServers` pre-approves the three project
  servers; `allow` covers Edit, Write, Read, `cat`/`ls`, and all tools of
  the three servers. `deny` blocks `rm -rf` and `git push`. It's
  `settings.local.json` rather than `settings.json` because local allow
  rules take effect without a workspace-trust step.
- *Codex:* `sandbox_mode = "workspace-write"` and `approval_policy = "never"`
  in the project config. Codex loads a project config only for trusted
  folders: open `codex` in the folder once and accept the prompt.
- *OpenCode:* edits allowed, `cat`/`ls` allowed, other shell commands ask.
  The v2 action names may differ between versions (see `setup.py`); if a resume stops
  at a permission prompt, adjust it there.

These are deliberately loose for a throwaway test folder. Don't copy them
into a real project without tightening them.

## Using a kit

In short:

1. Start the delay server: `uv run python examples/delay_server/server.py`.
2. Open the agent in its kit folder and check `parking_status`.
3. Paste a scenario prompt from [`agent_guide/scenarios/`](../agent_guide/scenarios/).
4. Quit; wait for the wake; resume (or let the command waker do it).
5. Grade: `uv run python examples/agent_guide/check.py --scenario <name> --work-dir <kit>`.

To check discovery from inside the kit, run
`uv --project /abs/path/to/taskparking run taskparking discover`. Expect
`delay-server` and `hello-long-running-task-agent`; TaskParking excludes itself.
If you already generated a kit that launches TaskParking with `--directory`,
change that flag to `--project` in the kit's MCP config and reopen the agent.

## Your own agent

These kits are for testing. To add TaskParking to your real setup, follow
[docs/INTEGRATING.md](../../docs/INTEGRATING.md): user-level server, the
`taskparking` skill, and permissions only where you want hands-off resumes.

Agents you build in code with an agent SDK work too: connect TaskParking as
an MCP server and give the agent the same rules. The `command` waker only
knows how to resume the three CLIs, though, so use the `webhook` waker and
have your own code resume the agent when the POST arrives.
