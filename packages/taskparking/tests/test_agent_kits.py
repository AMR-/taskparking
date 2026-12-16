"""examples/agents/setup.py writes kits the daemon can discover, for every agent and OpenCode schema."""

import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from taskparking.config import Config
from taskparking.discovery import discover_all

ROOT = Path(__file__).resolve().parents[3]
SETUP = ROOT / "examples" / "agents" / "setup.py"
NAMES = {"taskparking", "delay-server", "hello-long-running-task-agent"}


@pytest.mark.parametrize("agent,extra", [("claude", []), ("codex", []), ("opencode", ["--opencode-major", "1"]),
                                         ("opencode", ["--opencode-major", "2"])])
def test_kit_is_discoverable(tmp_path, monkeypatch, agent, extra):
    d = tmp_path / "kit"
    r = subprocess.run([sys.executable, str(SETUP), agent, "--dir", str(d), "--delay-url", "http://127.0.0.1:9/mcp", *extra],
                       capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "noglobal"))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    found = discover_all(Config(), cwd=str(d), home=tmp_path / "nohome")
    # taskparking itself is excluded from upstreams by design
    assert NAMES - {"taskparking"} <= set(found), (agent, sorted(found))
    assert found["delay-server"].url == "http://127.0.0.1:9/mcp"
    assert found["hello-long-running-task-agent"].command == "uv"

    # The front must keep the kit as its cwd so it can discover these project configs.
    if agent == "claude":
        args = json.loads((d / ".mcp.json").read_text())["mcpServers"]["taskparking"]["args"]
    elif agent == "codex":
        args = tomllib.loads((d / ".codex/config.toml").read_text())["mcp_servers"]["taskparking"]["args"]
    else:
        mcp = json.loads((d / "opencode.json").read_text())["mcp"]
        args = mcp.get("servers", mcp)["taskparking"]["command"][1:]
    assert args == ["--project", str(ROOT), "run", "taskparking", "serve"]

    rules = (d / ("CLAUDE.md" if agent == "claude" else "AGENTS.md")).read_text()
    assert "## The rule" in rules and "<!--" not in rules
    assert (d / ".git").exists()


def test_kit_configs_parse_and_claude_permissions(tmp_path):
    subprocess.run([sys.executable, str(SETUP), "claude", "--dir", str(tmp_path / "c")], check=True, capture_output=True)
    subprocess.run([sys.executable, str(SETUP), "codex", "--dir", str(tmp_path / "x")], check=True, capture_output=True)
    s = json.loads((tmp_path / "c" / ".claude" / "settings.local.json").read_text())
    assert set(s["enabledMcpjsonServers"]) == NAMES
    assert "mcp__taskparking__*" in s["permissions"]["allow"]
    t = tomllib.loads((tmp_path / "x" / ".codex" / "config.toml").read_text())
    assert t["sandbox_mode"] == "workspace-write" and set(t["mcp_servers"]) == NAMES


def test_setup_does_not_overwrite_without_force(tmp_path):
    d = tmp_path / "c"
    subprocess.run([sys.executable, str(SETUP), "claude", "--dir", str(d)], check=True, capture_output=True)
    (d / "CLAUDE.md").write_text("mine")
    subprocess.run([sys.executable, str(SETUP), "claude", "--dir", str(d)], check=True, capture_output=True)
    assert (d / "CLAUDE.md").read_text() == "mine"
    subprocess.run([sys.executable, str(SETUP), "claude", "--dir", str(d), "--force"], check=True, capture_output=True)
    assert (d / "CLAUDE.md").read_text() != "mine"


SKILL_PATHS = {"claude": ".claude/skills", "codex": ".agents/skills", "opencode": ".opencode/skills"}


@pytest.mark.parametrize("agent", ["claude", "codex", "opencode"])
def test_kit_skill_style(tmp_path, agent):
    d = tmp_path / "kit"
    subprocess.run([sys.executable, str(SETUP), agent, "--dir", str(d), "--style", "skill", "--opencode-major", "2"],
                   check=True, capture_output=True)
    skill = d / SKILL_PATHS[agent] / "taskparking" / "SKILL.md"
    text = skill.read_text()
    assert text.startswith("---\nname: taskparking\ndescription: ")
    instr = (d / ("CLAUDE.md" if agent == "claude" else "AGENTS.md")).read_text()
    assert "taskparking` skill" in instr and "## The rule" not in instr   # pointer only; rules live in the skill


def test_skill_body_matches_rules():
    import re

    rules = re.sub(r"<!--.*?-->\n*", "", (ROOT / "examples/agent_guide/TASKPARKING.md").read_text(), flags=re.S)
    skill = (ROOT / "examples/agent_guide/skill/taskparking/SKILL.md").read_text()
    body = skill.split("---\n", 2)[2].lstrip("\n")
    assert body == rules, "edit TASKPARKING.md, then regenerate SKILL.md's body from it"
