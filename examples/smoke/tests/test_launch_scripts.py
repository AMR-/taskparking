import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
FAKE_AGENT = """#!/usr/bin/env python3
import json
import os
import sys
import tomllib
from pathlib import Path

if sys.argv[1:] == ["--version"]:
    print(os.environ["FAKE_VERSION"])
    raise SystemExit(0)
agent = Path(sys.argv[0]).name
if agent == "claude":
    config = json.loads(Path(sys.argv[sys.argv.index("--mcp-config") + 1]).read_text())
    server = config["mcpServers"]["taskparking"]
elif agent == "codex":
    config = tomllib.loads((Path(os.environ["CODEX_HOME"]) / "config.toml").read_text())
    server = config["mcp_servers"]["taskparking"]
else:
    config = json.loads(Path("opencode.json").read_text())
    server = config["mcp"].get("servers", config["mcp"])["taskparking"]
path = Path(os.environ["TASKPARKING_CONFIG"])
Path(os.environ["CAPTURE"]).write_text(json.dumps({
    "tp_config": str(path),
    "tp_home": os.environ["TASKPARKING_HOME"],
    "tp": tomllib.loads(path.read_text()),
    "front_args": server["command"][1:] if agent == "opencode" else server["args"],
    "front_env": server["environment"] if agent == "opencode" else server["env"],
    "agent_args": sys.argv[1:],
    "inherited_session": os.environ.get("CLAUDE_CODE_SESSION_ID"),
}))
raise SystemExit(7)
"""


@pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="requires POSIX bash")
@pytest.mark.parametrize(("agent", "version"), [("claude", ""), ("codex", ""), ("opencode", "1.5.0"), ("opencode", "2.0.0")])
def test_smoke_config_overrides_inherited_config_and_preserves_args(tmp_path, agent, version):
    repo = tmp_path / "checkout with spaces"
    repo.symlink_to(ROOT, target_is_directory=True)
    inherited = tmp_path / "real.toml"
    inherited.write_text("unchanged", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    home = tmp_path / "test home"
    home.mkdir()
    capture = tmp_path / "capture.json"
    for path, body in ((bin_dir / agent, FAKE_AGENT), (bin_dir / "uv", "#!/bin/sh\nexit 0\n")):
        path.write_text(body, encoding="utf-8")
        path.chmod(0o700)

    script = "claude_code.sh" if agent == "claude" else f"{agent}.sh"
    result = subprocess.run(
        ["bash", str(repo / "examples" / "smoke" / script)], cwd=tmp_path, check=False,
        capture_output=True, text=True, timeout=15,
        env=dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", TASKPARKING_CONFIG=str(inherited),
                 TMPDIR=str(tmp_path), HOME=str(home), CODEX_HOME=str(home / ".codex"),
                 CAPTURE=str(capture), FAKE_VERSION=version, CLAUDE_CODE_SESSION_ID="other-session"),
    )
    assert result.returncode == 7, (result.stdout, result.stderr)
    info = json.loads(capture.read_text(encoding="utf-8"))
    assert inherited.read_text(encoding="utf-8") == "unchanged"
    assert Path(info["tp_config"]) == Path(info["tp_home"]) / "config.toml"
    assert info["front_env"]["TASKPARKING_CONFIG"] == info["tp_config"]
    assert info["front_env"]["TASKPARKING_HOME"] == info["tp_home"]
    assert info["inherited_session"] is None
    for other in {"claude", "codex", "opencode"} - {agent}:
        assert info["tp"]["wakers"]["command"][other] == "false"
    prefix = ["--project", str(repo), "run", "--frozen", "--no-sync"]
    assert info["front_args"] == [*prefix, "taskparking", "serve"]
    assert info["tp"]["upstreams"]["slow-experiment"]["args"] == [
        *prefix, "python", str(repo / "examples/slow_experiment/server.py"),
    ]
    assert info["tp"]["discovery"] == dict.fromkeys(("claude_code", "codex", "opencode", "project_mcp_json"), False)
    if agent == "claude":
        args = info["agent_args"]
        assert args[args.index("--tools") + 1] == ""
        assert args[args.index("--permission-mode") + 1] == "dontAsk"
        assert "--restricted" in info["tp"]["wakers"]["command"]["claude"]
    if version.startswith("2."):
        assert info["agent_args"][:2] == ["--standalone", "run"]
