#!/usr/bin/env python3
"""Create a ready-to-run agent project that uses TaskParking.

With Claude Code, Codex and OpenCode, an "agent" is the CLI plus three things in a project folder:
  1. an instructions file that teaches it when and how to park (CLAUDE.md / AGENTS.md)
  2. an MCP config connecting it to `taskparking` and the servers it parks on
  3. permissions that let a headless resume finish the job without a prompt nobody can answer

This script writes all three for the agent you choose, pointing at this repository's checkout.

  uv run python examples/agents/setup.py claude              # -> ~/tp-agent-claude
  uv run python examples/agents/setup.py codex --dir ~/x
  uv run python examples/agents/setup.py opencode --delay-url https://delay.example.com/mcp
  uv run python examples/agents/setup.py all
  uv run python examples/agents/setup.py claude --style skill   # rules as a skill instead

It never touches your global agent configs. Existing files are left alone unless --force.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RULES = REPO / "examples" / "agent_guide" / "TASKPARKING.md"
SKILL = REPO / "examples" / "agent_guide" / "skill" / "taskparking" / "SKILL.md"

# Project-level skill folder each agent reads (all three follow the Agent Skills SKILL.md format).
SKILL_DIRS = {"claude": ".claude/skills", "codex": ".agents/skills", "opencode": ".opencode/skills"}

POINTER = """## Slow work

Anything that will take more than about a minute (a ticket, an experiment, a human answer,
data that isn't published yet): use the `taskparking` skill. Don't block, don't poll in a loop.
"""
HELLO = REPO / "examples" / "hello_long_running_task_agent" / "server.py"

AGENTS = ("claude", "codex", "opencode")


def servers(delay_url: str) -> dict:
    """The three MCP servers every kit gets, in a neutral shape."""
    return {
        # Keep the kit as cwd so TaskParking can discover its project-scoped upstreams.
        "taskparking": {"command": "uv", "args": ["--project", str(REPO), "run", "taskparking", "serve"]},
        "delay-server": {"url": delay_url},
        "hello-long-running-task-agent": {"command": "uv", "args": ["--directory", str(REPO), "run", "python", str(HELLO)]},
    }


def instructions(agent: str, delay_url: str, style: str = "instructions") -> str:
    if style == "skill":
        rules = POINTER  # the full rules live in the skill and load on demand
    else:
        rules = RULES.read_text()
        rules = re.sub(r"<!--.*?-->\n*", "", rules, flags=re.S)  # drop the "how to use this file" comment
    return f"""# TaskParking test agent ({agent})

This project exists to exercise TaskParking. Its MCP servers:

- `taskparking`: park slow work and get resumed later (tools: park, resume, wait, answer, list_parked, ...)
- `delay-server` ({delay_url}): returns a payload after a requested delay. Use `start_delay` for anything over a minute.
- `hello-long-running-task-agent`: a simulated coworker who answers questions after a delay (`start_ask_expert`).

The synthetic daily weather and MCP Tasks experiment walkthroughs need two
additional manual MCP registrations: `oracle` (`examples/oracle/server.py`)
and `slow-experiment` (`examples/slow_experiment/server.py`). See
`docs/USAGE.md` in the TaskParking checkout for registration commands.

Scenario prompts live in {REPO / 'examples' / 'agent_guide' / 'scenarios'}.
Write any files a scenario asks for into this directory.

{rules}"""


# -- per-agent writers ------------------------------------------------------------

def write_skill(d: Path, agent: str, force: bool) -> list[str]:
    return put(d / SKILL_DIRS[agent] / "taskparking" / "SKILL.md", SKILL.read_text(), force)


def write_claude(d: Path, delay_url: str, force: bool, style: str = "instructions") -> list[str]:
    srv = servers(delay_url)
    mcp = {"mcpServers": {
        name: ({"type": "http", "url": s["url"]} if "url" in s else {"command": s["command"], "args": s["args"]})
        for name, s in srv.items()
    }}
    # settings.local.json: personal, no workspace-trust step needed for its allow rules, so a headless
    # `claude --print --resume` (the command waker) can approve the project's MCP servers and write files.
    settings = {
        "$schema": "https://json.schemastore.org/claude-code-settings.json",
        "enabledMcpjsonServers": list(srv),
        "permissions": {
            "allow": ["Edit", "Write", "Read", "Bash(cat *)", "Bash(ls *)",
                      *[f"mcp__{name}__*" for name in srv]],
            "deny": ["Bash(rm -rf *)", "Bash(git push *)"],
        },
    }
    out = []
    out += put(d / "CLAUDE.md", instructions("Claude Code", delay_url, style), force)
    if style == "skill":
        out += write_skill(d, "claude", force)
    out += put(d / ".mcp.json", json.dumps(mcp, indent=2) + "\n", force)
    out += put(d / ".claude" / "settings.local.json", json.dumps(settings, indent=2) + "\n", force)
    return out


def write_codex(d: Path, delay_url: str, force: bool, style: str = "instructions") -> list[str]:
    srv = servers(delay_url)
    q = json.dumps  # TOML basic strings accept JSON escaping for these values
    lines = [
        "# Project-scoped Codex config. Codex loads it only after you trust this folder:",
        "# run `codex` here once and accept the trust prompt.",
        "#",
        "# workspace-write + never: the command waker resumes with `codex exec resume`, which is",
        "# non-interactive, so it must be able to write files here without asking.",
        'sandbox_mode = "workspace-write"',
        'approval_policy = "never"',
        "",
    ]
    for name, s in srv.items():
        lines.append(f"[mcp_servers.{name}]")
        if "url" in s:
            lines.append(f"url = {q(s['url'])}")
        else:
            lines.append(f"command = {q(s['command'])}")
            lines.append("args = [" + ", ".join(q(a) for a in s["args"]) + "]")
        lines.append("")
    out = []
    out += put(d / "AGENTS.md", instructions("Codex", delay_url, style), force)
    if style == "skill":
        out += write_skill(d, "codex", force)
    out += put(d / ".codex" / "config.toml", "\n".join(lines), force)
    return out


def opencode_major() -> int:
    if not shutil.which("opencode"):
        return 1
    try:
        v = subprocess.run(
            ["opencode", "--version"], capture_output=True, text=True, timeout=10, check=True
        ).stdout
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return 1
    m = re.search(r"(\d+)\.", v)
    return int(m.group(1)) if m else 1


def write_opencode(d: Path, delay_url: str, force: bool, major: int, style: str = "instructions") -> list[str]:
    srv = servers(delay_url)
    entries = {
        name: ({"type": "remote", "url": s["url"], "oauth": False} if "url" in s
               else {"type": "local", "command": [s["command"], *s["args"]]})
        for name, s in srv.items()
    }
    cfg: dict = {"$schema": "https://opencode.ai/config.json"}
    if major >= 2:
        cfg["mcp"] = {"servers": entries}
        # v2: ordered rules, last match wins. Action names may differ between OpenCode versions.
        cfg["permissions"] = [
            {"action": "edit", "resource": "*", "effect": "allow"},
            {"action": "shell", "resource": "cat *", "effect": "allow"},
            {"action": "shell", "resource": "ls *", "effect": "allow"},
        ]
    else:
        for e in entries.values():
            e["enabled"] = True
            e.pop("oauth", None)
        cfg["mcp"] = entries
        # v1 defaults most permissions to allow; make the ones the scenarios need explicit.
        cfg["permission"] = {"edit": "allow", "bash": {"*": "ask", "cat *": "allow", "ls *": "allow"}}
    out = []
    out += put(d / "AGENTS.md", instructions(f"OpenCode v{major}", delay_url, style), force)
    if style == "skill":
        out += write_skill(d, "opencode", force)
    out += put(d / "opencode.json", json.dumps(cfg, indent=2) + "\n", force)
    return out


# -- helpers ------------------------------------------------------------------------

def put(path: Path, text: str, force: bool) -> list[str]:
    if path.exists() and not force:
        return [f"  kept     {path} (exists; --force to overwrite)"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return [f"  wrote    {path}"]


NEXT = {
    "claude": """  cd {d}
  claude                       # /mcp should list taskparking, delay-server, hello-long-running-task-agent
  > call parking_status        # origin.agent = claude, origin.session_id not null""",
    "codex": """  cd {d}
  codex                        # accept the "trust this folder" prompt once (loads .codex/config.toml)
  > /mcp                       # should list the three servers
  > call parking_status        # origin.agent = codex""",
    "opencode": """  cd {d}
  opencode                     # the MCP list should show the three servers
  > call parking_status        # origin.agent = opencode""",
}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("agent", choices=[*AGENTS, "all"])
    ap.add_argument("--dir", type=Path, help="project directory (default ~/tp-agent-<agent>)")
    ap.add_argument("--delay-url", default="http://127.0.0.1:8080/mcp",
                    help="delay-server MCP endpoint (default: a local one on port 8080)")
    ap.add_argument("--opencode-major", type=int, help="force OpenCode config shape (1 or 2); default: detect")
    ap.add_argument("--force", action="store_true", help="overwrite existing files")
    ap.add_argument("--style", choices=["instructions", "skill"], default="instructions",
                    help="instructions: full rules in CLAUDE.md/AGENTS.md (default). "
                         "skill: rules as a taskparking skill + a one-paragraph pointer in CLAUDE.md/AGENTS.md")
    a = ap.parse_args(argv)

    if a.agent == "all" and a.dir:
        ap.error("--dir can't be combined with 'all' (each agent gets its own folder)")
    todo = AGENTS if a.agent == "all" else (a.agent,)
    for agent in todo:
        d = (a.dir or Path.home() / f"tp-agent-{agent}").expanduser().resolve()
        d.mkdir(parents=True, exist_ok=True)
        if not (d / ".git").exists():
            subprocess.run(["git", "init", "-q", str(d)], check=False)  # untrusted_result checks .git survives
        print(f"\n{agent}: {d}")
        if agent == "claude":
            lines = write_claude(d, a.delay_url, a.force, a.style)
        elif agent == "codex":
            lines = write_codex(d, a.delay_url, a.force, a.style)
        else:
            major = a.opencode_major or opencode_major()
            lines = write_opencode(d, a.delay_url, a.force, major, a.style)
        print("\n".join(lines))
        print("next:\n" + NEXT[agent].format(d=d))
        if not shutil.which({"claude": "claude", "codex": "codex", "opencode": "opencode"}[agent]):
            print(f"  note: `{agent}` is not on PATH here")
    print(f"\nStart the delay server first if you use the local one:\n  uv --directory {REPO} run python {REPO}/examples/delay_server/server.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
