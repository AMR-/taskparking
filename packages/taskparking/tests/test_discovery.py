import json

from taskparking.config import Config, UpstreamSpec, expand_env
from taskparking.discovery import discover_all, discover_claude_code, discover_codex, discover_opencode, discover_project_mcp_json


def test_claude_code_user_and_project_scope(tmp_path):
    (tmp_path / ".claude.json").write_text(json.dumps({
        "mcpServers": {"expert-desk": {"command": "uvx", "args": ["expert-desk"], "env": {"TOKEN": "${EXPERT_DESK_TOKEN}"}},
                       "taskparking": {"command": "taskparking"}},
        "projects": {"/proj": {"mcpServers": {"local-only": {"type": "http", "url": "http://127.0.0.1:1/mcp"}}}},
    }))
    found = discover_claude_code("/proj", home=tmp_path)
    assert set(found) == {"expert-desk", "local-only"}  # self excluded
    assert found["expert-desk"].command == "uvx" and found["expert-desk"].env == {"TOKEN": "${EXPERT_DESK_TOKEN}"}
    assert found["local-only"].is_http
    assert "local-only" not in discover_claude_code("/other", home=tmp_path)


def test_project_mcp_json(tmp_path):
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {"exp": {"command": "python", "args": ["server.py"]}}}))
    found = discover_project_mcp_json(str(tmp_path))
    assert found["exp"].args == ["server.py"] and found["exp"].source == "project_mcp_json"


def test_codex_toml(tmp_path):
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "config.toml").write_text(
        '[mcp_servers.expert-desk]\ncommand = "uvx"\nargs = ["expert-desk"]\n'
        '[mcp_servers.remote]\nurl = "https://x/mcp"\nhttp_headers = { Authorization = "Bearer ${T}" }\n'
    )
    found = discover_codex(home=tmp_path)
    assert found["expert-desk"].command == "uvx"
    assert found["remote"].headers == {"Authorization": "Bearer ${T}"}


def test_opencode_jsonc(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    d = tmp_path / "cfg" / "opencode"
    d.mkdir(parents=True)
    (d / "opencode.jsonc").write_text(
        '{\n // comment\n "mcp": {"expert-desk": {"type": "local", "command": ["uvx", "expert-desk"], "environment": {"A": "1"},},\n'
        '          "r": {"type": "remote", "url": "https://r/mcp"}}\n}'
    )
    found = discover_opencode(home=tmp_path)
    assert found["expert-desk"].command == "uvx" and found["expert-desk"].args == ["expert-desk"] and found["expert-desk"].env == {"A": "1"}
    assert found["r"].is_http


def test_precedence_config_over_hosts(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "nocfg"))
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"expert-desk": {"command": "old"}}}))
    cfg = Config()
    cfg.upstreams["expert-desk"] = UpstreamSpec(name="expert-desk", url="https://expert-desk/mcp")
    merged = discover_all(cfg, cwd=None, home=tmp_path)
    assert merged["expert-desk"].is_http and merged["expert-desk"].source == "config"


def test_expand_env_and_redaction():
    spec = UpstreamSpec(name="a", command="x", env={"TOKEN": "${MY_TOKEN}"}, headers={"Authorization": "Bearer ${MY_TOKEN}"})
    assert expand_env(spec.env, {"MY_TOKEN": "s3cr3t"}) == {"TOKEN": "s3cr3t"}
    red = json.dumps(spec.redacted())
    assert "s3cr3t" not in red and "MY_TOKEN" not in red and "TOKEN" in red


def test_opencode_v2_servers_block_and_env_syntax(tmp_path, monkeypatch):
    from taskparking.discovery import discover_opencode_project

    (tmp_path / "opencode.json").write_text(json.dumps({"mcp": {"servers": {
        "exp": {"type": "local", "command": ["python", "s.py"], "cwd": ".", "environment": {"K": "{env:MY_K}"}},
        "remote": {"type": "remote", "url": "https://r/mcp", "headers": {"X-Key": "{env:MY_K}"}},
        "off": {"type": "local", "command": ["x"], "disabled": True},
        "missing-url": {"type": "remote"},
        "blank-url": {"type": "remote", "url": "   "},
        "bad-headers": {"type": "remote", "url": "https://r/mcp", "headers": "not a mapping"},
    }}}))
    found = discover_opencode_project(str(tmp_path))
    assert set(found) == {"exp", "remote"}
    assert found["exp"].cwd == "." and expand_env(found["exp"].env, {"MY_K": "v"}) == {"K": "v"}
    assert expand_env(found["remote"].headers, {"MY_K": "v"}) == {"X-Key": "v"}


def test_codex_bearer_token_and_project_config(tmp_path):
    from taskparking.discovery import discover_codex_project

    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "config.toml").write_text(
        '[mcp_servers.delay-server]\nurl = "http://127.0.0.1:8080/mcp"\nbearer_token_env_var = "DELAY_TOKEN"\n'
        '[mcp_servers.off]\ncommand = "x"\nenabled = false\n'
    )
    found = discover_codex_project(str(tmp_path))
    assert set(found) == {"delay-server"}
    assert expand_env(found["delay-server"].headers, {"DELAY_TOKEN": "t"}) == {"Authorization": "Bearer t"}


def test_opencode_resume_template_is_headless():
    from taskparking.wakers.command import DEFAULT_TEMPLATES, render

    argv = render(DEFAULT_TEMPLATES["opencode"], session="ses_4f2a1c", cwd="/p", prompt="go", parked_id="P-1")
    assert argv == ["opencode", "run", "--session", "ses_4f2a1c", "go"]
    assert render(DEFAULT_TEMPLATES["opencode_no_session"], session="", cwd="/p", prompt="go", parked_id="P-1") == \
        ["opencode", "run", "--continue", "go"]
