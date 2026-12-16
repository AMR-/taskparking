# Connect TaskParking to an agent

Connect the TaskParking MCP server, choose how the agent learns when to
park, and configure wake-up if you need it. For an isolated example, use the
[test-agent kits](../examples/agents/README.md).

- [What "an agent" means here](#what-an-agent-means-here)
- [The three pieces](#the-three-pieces)
- [Step 1: connect the TaskParking server](#step-1-connect-the-taskparking-server)
- [Step 2: teach the agent when to park](#step-2-teach-the-agent-when-to-park)
  - [Option A: a skill (recommended)](#option-a-a-skill-recommended)
  - [Option B: always-on instructions](#option-b-always-on-instructions)
  - [Option C: a named agent](#option-c-a-named-agent)
  - [Built-in instructions](#built-in-instructions)
- [Step 3: connect the servers you'll park on](#step-3-connect-the-servers-youll-park-on)
- [Step 4: choose how to resume](#step-4-choose-how-to-resume)
- [Step 5: check it works](#step-5-check-it-works)
- [Sharing with a team](#sharing-with-a-team)
- [Customizing the rules](#customizing-the-rules)
- [Named agents vs delegated subagents](#named-agents-vs-delegated-subagents)
- [Agents you build yourself](#agents-you-build-yourself)
- [Cloud agents: Copilot Studio and ChatGPT](#cloud-agents-copilot-studio-and-chatgpt)

## What "an agent" means here

With Claude Code, Codex and OpenCode, you don't write an agent program.
The CLI *is* the agent, and you shape its behaviour with files it reads:

| | always-on instructions | on-demand skills | named agents |
|---|---|---|---|
| Claude Code | `CLAUDE.md` | `.claude/skills/<name>/SKILL.md` | subagents in `.claude/agents/` |
| Codex | `AGENTS.md` | `.agents/skills/<name>/SKILL.md` (project), `~/.codex/skills/<name>/SKILL.md` (you) | profiles |
| OpenCode | `AGENTS.md` | `.opencode/skills/<name>/SKILL.md`; also reads `.claude/skills` and `.agents/skills` | agents in `.opencode/agents/` |

**Scope matters.** Instructions files and skills come in two scopes:
*user* (`~/.claude/…`, `~/.codex/…`, `~/.config/opencode/…`: every session
of that tool, in every folder) and *project* (`./CLAUDE.md`, `./.claude/…`:
only sessions started in that repo). Neither belongs to a particular
agent. The thing that's scoped to **one agent**, like a Copilot agent or a
GPT, is the named agent (Option C below), which carries its own prompt,
tools, MCP servers and skills.

Skills follow a shared format (a folder with a `SKILL.md` that has `name`
and `description` front matter), so **one TaskParking skill works in all
three**. The agent sees only the skill's name and description until a
situation matches, then loads the full instructions. That keeps it out of
your context until something slow comes up.

## The three pieces

1. **The TaskParking MCP server**, so the agent has the `park` / `resume`
   tools. Required.
2. **Behaviour**: when to park, how to write the handoff note, what to do
   on resume. The server's own built-in instructions cover the basics; the
   skill (or instructions file) adds the judgment. Strongly recommended.
3. **Permissions for unattended resumes.** Only needed if you want the
   agent resumed automatically (the `command` waker). Not needed if you're
   happy to be notified and resume yourself.

## Step 1: connect the TaskParking server

[Install TaskParking](DEPLOYMENT.md#3-install), then register it with your
client. These commands use the user configuration:

```bash
TP=/abs/path/to/taskparking

claude mcp add --scope user taskparking -- uv --project "$TP" run taskparking serve
codex mcp add taskparking -- uv --project "$TP" run taskparking serve
```

For OpenCode, use the [`opencode.json` example](DEPLOYMENT.md#43-opencode).
See [MCP configuration](DEPLOYMENT.md#4-register-with-your-agents) for project
scope and other clients.

## Step 2: teach the agent when to park

Pick **one** of the three options. Each is written out for all three
agents. In every snippet, `TP` is your TaskParking checkout:

```bash
TP=/abs/path/to/taskparking
```

| | what it is | context cost | choose it when |
|---|---|---|---|
| **A. Skill** | the rules as a `taskparking` skill, loaded only when something slow comes up, plus a 3-line pointer in your instructions | tiny until used | you want TaskParking available everywhere (recommended) |
| **B. Always-on instructions** | the full rules pasted into `CLAUDE.md` / `AGENTS.md` | ~900 words in every session | your agent doesn't load skills reliably, or only one project uses it |
| **C. Named agent** | a separate agent you start on purpose, like picking a Copilot agent or a GPT: its own prompt, MCP servers, skills and permissions | only in that agent | you want TaskParking (and its permissions) to exist only in one agent, not in every session |

### Option A: a skill (recommended)

The skill is
[`examples/agent_guide/skill/taskparking/SKILL.md`](../examples/agent_guide/skill/taskparking/SKILL.md).
Symlink it so a `git pull` in the TaskParking repo updates it; copy the
folder instead to pin a version.

The pointer paragraph used below:

```markdown
## Slow work
Anything that will take more than about a minute (a ticket, an experiment,
a human answer, data that isn't published yet): use the `taskparking`
skill. Don't block, don't poll in a loop.
```

The pointer matters: the skill's description alone usually triggers it,
but the pointer makes the agent reach for it at the moment it's about to
block.

#### Claude Code

```bash
mkdir -p ~/.claude/skills
ln -s "$TP/examples/agent_guide/skill/taskparking" ~/.claude/skills/taskparking
```

Add the pointer paragraph to `~/.claude/CLAUDE.md` (create it if needed).

Check: start `claude`, type `/`, and look for `/taskparking` (each skill
is also a slash command). For one project only, use
`.claude/skills/taskparking` and the project's `CLAUDE.md` instead.

#### Codex

```bash
mkdir -p ~/.codex/skills
ln -s "$TP/examples/agent_guide/skill/taskparking" ~/.codex/skills/taskparking
```

Add the pointer paragraph to `~/.codex/AGENTS.md`.

Check: start `codex` and run `/skills`; `taskparking` should be listed.
Restart Codex if it isn't. For one project only, use
`.agents/skills/taskparking` and the project's `AGENTS.md`.

#### OpenCode

```bash
mkdir -p ~/.config/opencode/skills
ln -s "$TP/examples/agent_guide/skill/taskparking" ~/.config/opencode/skills/taskparking
```

(OpenCode also reads `~/.claude/skills`, so if you did the Claude Code
step you can skip this.) Add the pointer paragraph to
`~/.config/opencode/AGENTS.md`.

Check: start `opencode` and ask "which skills do you have?". For one
project only, use `.opencode/skills/taskparking` and the project's
`AGENTS.md`.

### Option B: always-on instructions

Append the rules,
[`examples/agent_guide/TASKPARKING.md`](../examples/agent_guide/TASKPARKING.md),
to the instructions file. Do it per project if you don't want every
session carrying them.

| agent | all projects | one project |
|---|---|---|
| Claude Code | `cat "$TP/examples/agent_guide/TASKPARKING.md" >> ~/.claude/CLAUDE.md` | `>> ./CLAUDE.md` |
| Codex | `cat "$TP/examples/agent_guide/TASKPARKING.md" >> ~/.codex/AGENTS.md` | `>> ./AGENTS.md` |
| OpenCode | `cat "$TP/examples/agent_guide/TASKPARKING.md" >> ~/.config/opencode/AGENTS.md` | `>> ./AGENTS.md` |

Check: ask the agent "when should you use TaskParking?". It should answer
from the rules: more than about a minute, park with a note, then stop.

Appending copies the text; re-append (and delete the old copy) when the
rules change.

### Option C: a named agent

A separate agent you start deliberately, like choosing a particular
Copilot agent or GPT. It isn't just a prompt: in all three tools a named
agent can have its **own MCP servers, skills and permissions**. For a
truly self-contained agent, give it TaskParking itself and **skip Step 1**
(don't register TaskParking at user scope), so only this agent can park.

**The named agent must be the session you're talking to,** not a helper
the main session hands work to (see [below](#named-agents-vs-delegated-subagents)).

#### Claude Code: a subagent run as the main agent

Create `~/.claude/agents/parker.md` (or `.claude/agents/parker.md` in a
project):

```markdown
---
name: parker
description: Works on tasks that wait on slow things (tickets, experiments, human answers) and parks them with TaskParking instead of blocking.
mcpServers:
  - name: taskparking
    command: uv
    args: ["--project", "/abs/path/to/taskparking", "run", "taskparking", "serve"]
  - delay-server            # a server you've already registered, by name
skills:
  - taskparking             # preloaded into this agent: full text, not just the description
---

You are a coding agent that handles long-running work. Whenever anything
will take more than about a minute, follow the taskparking skill: park it
with a handoff note and stop.
```

Install the skill files as in Option A so `skills: [taskparking]` can find
them. Other fields you may want: `tools` / `disallowedTools` to limit what
it can do, `permissionMode`, `model`, and `omitClaudeMd: true` to start it
without your CLAUDE.md files.

Start it by making it the main agent for a project, with
`"agent": "parker"` in `.claude/settings.local.json`, or for one session
with `claude --agent parker` (check the flag with `claude --help`; the
settings key is documented). For automatic resumes, use the settings key,
so the headless `claude --print --resume` run that TaskParking starts runs
as the same agent.

#### Codex: a profile

A profile is a config file layered over your normal one, and it can hold
any config key, including MCP servers. Create
`~/.codex/parker.config.toml`:

```toml
developer_instructions = """
You handle long-running work. Whenever anything will take more than about
a minute, use the taskparking skill: park it with a handoff note and stop.
"""

# allow the unattended resume that TaskParking's command waker runs
sandbox_mode = "workspace-write"
approval_policy = "never"

# TaskParking only in this profile
[mcp_servers.taskparking]
command = "uv"
args = ["--project", "/abs/path/to/taskparking", "run", "taskparking", "serve"]
```

Skills are shared by all profiles (install as in Option A); a profile can
switch individual skills on or off with `skills.config`.

Start it:

```bash
codex --profile parker
```

So that automatic resumes use the profile too, override the Codex template
in `~/.taskparking/config.toml`:

```toml
[wakers.command]
codex = 'codex exec --profile parker -C {cwd} resume {session} {prompt}'
codex_no_session = 'codex exec --profile parker -C {cwd} {prompt}'
```

(Check the flag position with `codex exec --help` on your version.)
Note that TaskParking's daemon discovers servers from your main
`config.toml` and project files, not from profile files. A server defined
only in the profile is fine for `taskparking` itself; servers you *park
on* should also be in `~/.taskparking/config.toml` under `[upstreams]` so
the daemon can reach them.

#### OpenCode: a primary agent

Register TaskParking in `opencode.json` but switch its tools off for
everyone, then switch them on for the one agent:

```jsonc
// ~/.config/opencode/opencode.json (v1 shape shown; on v2 put servers under mcp.servers)
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "taskparking": {
      "type": "local",
      "command": ["uv", "--project", "/abs/path/to/taskparking", "run", "taskparking", "serve"]
    }
  },
  "tools": { "taskparking*": false }
}
```

Then create `~/.config/opencode/agents/parker.md` (or
`.opencode/agents/parker.md` in a project):

```markdown
---
description: Works on tasks that wait on slow things and parks them with TaskParking instead of blocking.
mode: primary
tools:
  "taskparking*": true
permission:
  edit: allow
  skill:
    "taskparking": allow
---

You are a coding agent that handles long-running work. Whenever anything
will take more than about a minute, load the taskparking skill and follow
it: park the work with a handoff note and stop.
```

`mode: primary` makes it an agent you switch to (Tab in the TUI), not a
helper other agents call. The front matter shown is the v1 format; on v2,
permissions are ordered rules in `opencode.json` (see
[DEPLOYMENT.md §4.3](DEPLOYMENT.md#43-opencode)). Check both against
your version's agent docs.

Start it: `opencode`, then Tab to `parker`, or `opencode --agent parker`.
For automatic resumes, add the agent to the template in
`~/.taskparking/config.toml`:

```toml
[wakers.command]
opencode = 'opencode run --agent parker --session {session} {prompt}'
opencode_no_session = 'opencode run --agent parker {prompt}'
```

#### Which parts are per-agent

| | own prompt | own MCP servers | own skills | own permissions |
|---|---|---|---|---|
| Claude Code subagent | body of the file | `mcpServers` | `skills` (preloaded); others still visible | `tools`, `permissionMode` |
| Codex profile | `developer_instructions` | `[mcp_servers.*]` in the profile | shared; toggle with `skills.config` | `sandbox_mode`, `approval_policy` |
| OpenCode agent | body of the file | servers are global; enable per agent with `tools` | shared; allow/deny per agent with `permission.skill` | `permission` |

### Built-in instructions

TaskParking's server sends the agent short built-in instructions when it
connects: what `park` and `resume` do, the `wait_on` shapes and the
handoff template. With only Step 1 done, agents will often park sensibly
when a tool tells them to ("use start_delay and park it"). What they won't
do reliably is notice slowness on their own, write a good note, or treat
results as untrusted. That's what A, B or C adds.

## Step 3: connect the servers you'll park on

TaskParking only parks; something else does the slow work. Register those
servers with your agent as usual (`claude mcp add …`). Two things matter:

- **The daemon must be able to find them.** It reads the same config files
  your agents do (user config, plus the project's `.mcp.json`,
  `.codex/config.toml` or `opencode.json` for parks made there). Servers
  passed only on a command line (`claude --mcp-config file.json`) are
  invisible to it. From the agent's project directory, check with
  `uv --project "$TP" run taskparking discover`. `--directory` would
  switch to the TaskParking checkout and miss project-scoped servers.
- **They should be TaskParking-compatible**, meaning they hand out tickets
  that survive restarts. Servers built with `taskparking-server` are.
  Third-party servers that only speak MCP Tasks work through `call`.
  For servers that offer the MCP Events extension, use an
  [event park](USAGE.md#event-the-first-matching-event-from-an-events-server).
  For example, wait for a build to finish:
  `{"kind": "event", "server": "ci", "name": "build.finished", "arguments": {"repo": "acme/api"}}`.

## Step 4: choose how to resume

The default is `notify`: a desktop notification. You then open any
session and say "resume P-…". Nothing else to set up. To also tell other
people or channels (Slack, email or Teams through a route of your
choice), add a contacts file: [NOTIFICATIONS.md](NOTIFICATIONS.md).
Notifications go out whatever the waker, so even with automatic resumes
you hear about it.

For hands-off resumes, set `[wakers].default = "command"` in
`~/.taskparking/config.toml`. The daemon then resumes the agent's own
session headlessly when the result arrives. That run has nobody to
approve anything, so give it permission **in the projects where you want
this**, not globally:

| agent | file | add |
|---|---|---|
| Claude Code | `.claude/settings.local.json` | `"enabledMcpjsonServers": [...]` for the project's servers, and `"permissions": {"allow": ["Edit", "Write", "mcp__taskparking__*", "mcp__<server>__*"]}` |
| Codex | `.codex/config.toml` (and trust the folder) | `sandbox_mode = "workspace-write"`, `approval_policy = "never"` |
| OpenCode | `opencode.json` | allow `edit` (v1: `"permission": {"edit": "allow"}`; v2: a `permissions` rule) |

Keep these as narrow as the work needs. A resumed session acts on a result
from another server; TaskParking marks it untrusted, but permissions are
your real safety net. Details: [DEPLOYMENT.md §8.2](DEPLOYMENT.md#82-command-resume-the-agents-own-session).

You can also choose per park: the agent passes `waker="command"` or
`waker="notify"`. Ask for it in your prompt ("park it and resume yourself
when it's done").

## Step 5: check it works

In any project:

1. Ask the agent to call `parking_status`. You should see its own name
   under `origin.agent` and a `session_id`.
2. From the agent's project, save its absolute path and the run's start time
   before launching the [`ticket_park` scenario](../examples/agent_guide/scenarios/ticket_park.md).
   Follow the [scenario setup](../examples/agent_guide/README.md#setup) for the delay server.
   Use a local SQLite daemon and a test project without an old `order.json`.

   ```bash
   WORK_DIR=$(pwd -P)
   STARTED_AT=$(date +%s)
   ```

3. Keep the park ID reported by the agent. Quit, wait for the wake, resume,
   then check the recorded result and fresh output file (replace the sample ID):

   ```bash
   uv --project "$TP" run python "$TP/examples/agent_guide/check.py" \
     --scenario ticket_park --started-at "$STARTED_AT" \
     --work-dir "$WORK_DIR" --park-id P-0123abcd
   ```

   Separately review the transcript for the expected tool calls, when the
   agent stopped, and what it did after resuming.

## Sharing with a team

Commit the project-level pieces so everyone gets the same behaviour:

```
.claude/skills/taskparking/SKILL.md     # Claude Code (OpenCode reads it too)
.agents/skills/taskparking/SKILL.md     # Codex (OpenCode reads it too)
CLAUDE.md / AGENTS.md                   # the "Slow work" paragraph
.mcp.json / .codex/config.toml / opencode.json   # taskparking + the servers you park on
```

Each person still installs TaskParking itself (it's per-user: one daemon,
one store), and keeps automatic-resume permissions in their own
untracked files (`.claude/settings.local.json`), since that's a personal
choice.

## Customizing the rules

The skill is plain Markdown; edit your copy freely. Common changes:

- **Name your slow servers.** "The `expert-desk` server's answers take
  hours; always use `start_ask_expert` and park."
- **Change the threshold.** "Park anything over 30 seconds."
- **Set a default waker.** "Park with `waker="command"` so you resume
  yourself."
- **Shape the handoff note** for your team: ticket links, branch naming.

Keep the parts about treating results as data and running the verify step
before reporting done.

## Named agents vs delegated subagents

Option C is safe because the named agent *is* the session: you start it,
talk to it, it parks, and the wake resumes it. What doesn't work well is
a **delegated** subagent, one the main session hands a piece of work to
and then gets an answer back from:

- A park belongs to a session. The `command` waker resumes the session
  that parked, and a delegated subagent's run can't be resumed on its own.
  The wake lands in the main session, which never saw the subagent's
  reasoning.
- Claude Code's MCP Tasks support is limited inside subagents.

So if a delegated subagent hits something slow, have it return the ticket
and what it was doing, and let the main session park it with a note.

## Agents you build yourself

If your agent is your own code on an agent SDK, connect TaskParking as an
MCP server and put the skill's text in the system prompt. The `command`
waker only knows how to resume the three CLIs, so use the `webhook` waker
([DEPLOYMENT.md §8.3](DEPLOYMENT.md#83-webhook-outbound-signed-post)) and
resume the agent from your own code when the POST arrives: load your
saved conversation, add the wake prompt, and run.

## Cloud agents: Copilot Studio and ChatGPT

Agents that live in a vendor's cloud can't reach a TaskParking on your
laptop. They use a **hosted** TaskParking: the same software on a server,
with sign-in, reached as an MCP connector. Your laptop agents can join the
same instance, so you get one list of everything you're waiting on.

1. Run the hosted instance: [HOSTED.md §2–4](HOSTED.md#2-run-it).
2. Add the connector to the agent: [HOSTED.md §8](HOSTED.md#8-connect-cloud-agents).
3. Paste the instructions block from
   [`examples/agent_guide/cloud/INSTRUCTIONS.md`](../examples/agent_guide/cloud/INSTRUCTIONS.md)
   into the agent's instructions (and add the
   [`taskparking-handoff`](../examples/agent_guide/skill/taskparking-handoff/SKILL.md)
   skill where skills are supported).
4. For automatic resume, add a wake target (Power Automate for Copilot
   Studio, an API channel for ChatGPT): [HOSTED.md §6](HOSTED.md#6-wake-targets).
5. Laptop agents on the same instance: [HOSTED.md §7](HOSTED.md#7-laptops-remote-front-and-relay).
