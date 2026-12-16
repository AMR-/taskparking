import json

import pytest

from taskparking.config import Config, UpstreamSpec, expand_env
from taskparking.discovery import (
    discover_all,
    discover_claude_code,
    discover_codex,
    discover_opencode,
    discover_opencode_project,
    discover_project_mcp_json,
)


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
    assert spec.redacted() == {"name": "a", "kind": "stdio", "source": "config"}


@pytest.mark.parametrize("with_comments", [False, True])
def test_json_and_jsonc_preserve_string_content(tmp_path, with_comments):
    args = [r'Escaped \"quotes\" // not a comment', r"backslashes \\",
            "/* not a comment */", ", ]", ",}", "//server/share", ""]
    url = "https://example.test/mcp/*path*/?value=//text,]#fragment}"
    if with_comments:
        command = ", ".join(json.dumps(arg) for arg in ["runner", *args])
        text = f"""{{
          "mcp": {{
            "local": {{
              "command": [{command}, /* trailing array comma */], // after a property
            }},
            "remote": {{"url": {json.dumps(url)},}}, /* trailing object comma */
          }},
        }} // no terminating newline"""
    else:
        text = json.dumps({"mcp": {"local": {"command": ["runner", *args]}, "remote": {"url": url}}})
    (tmp_path / "opencode.jsonc").write_text(text, encoding="utf-8")
    found = discover_opencode_project(str(tmp_path))
    assert found["local"].args == args
    assert found["remote"].url == url


@pytest.mark.parametrize("text", [
    b"[]",
    b"1",
    b"null",
    b'{"mcpServers": 4}',
    b'{"mcpServers": {"ok": {"command": "runner"}}, "bad": 1/* separator */2}',
    b'{"mcpServers": {"ok": {"command": "runner"}}, "bad": [/* separator */,]}',
    b'{"mcpServers": {"ok": {"command": "runner"}}} /* not closed',
    b'{"mcpServers": {"ok": {"command": "\xff"}}}',
])
def test_discovery_ignores_malformed_documents(tmp_path, text):
    (tmp_path / ".mcp.json").write_bytes(text)
    assert discover_project_mcp_json(str(tmp_path)) == {}


@pytest.mark.parametrize("project_fields", [
    ["not a project table"], {"/proj": "not a project"}, {"/proj": {"mcpServers": True}},
])
def test_bad_claude_project_does_not_hide_user_servers(tmp_path, project_fields):
    (tmp_path / ".claude.json").write_text(json.dumps({
        "projects": project_fields,
        "mcpServers": {"good": {"command": "runner"}},
    }))
    assert set(discover_claude_code("/proj", home=tmp_path)) == {"good"}


def test_claude_skips_each_malformed_server(tmp_path):
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "scalar": "runner",
        "command": {"command": ["runner"]},
        "args": {"command": "runner", "args": "one arg"},
        "arg-item": {"command": "runner", "args": [1]},
        "env": {"command": "runner", "env": {"COUNT": 1}},
        "cwd": {"command": "runner", "cwd": []},
        "url": {"url": 5},
        "relative-url": {"url": "/mcp"},
        "bad-port": {"url": "https://example.test:wrong/mcp"},
        "headers": {"url": "https://example.test", "headers": {"X-Count": 1}},
        "good-local": {"command": "runner", "args": ["one arg"]},
        "good-remote": {"url": "${MCP_URL}", "headers": {"X": "${KEY}"}},
    }}))
    found = discover_project_mcp_json(str(tmp_path))
    assert set(found) == {"good-local", "good-remote"}
    assert found["good-local"].args == ["one arg"]
    assert found["good-remote"].url == "${MCP_URL}"


@pytest.mark.parametrize("text", [b"mcp_servers = 3", b'mcp_servers = "\xff"'])
def test_codex_ignores_malformed_file_or_block(tmp_path, text):
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "config.toml").write_bytes(text)
    assert discover_codex(home=tmp_path) == {}


def test_codex_skips_each_malformed_server(tmp_path):
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "config.toml").write_text(
        'mcp_servers.scalar = 1\n'
        '[mcp_servers.bad_headers]\nurl = "https://example.test"\nhttp_headers = false\n'
        '[mcp_servers.bad_token]\nurl = "https://example.test"\nbearer_token_env_var = ["NAME"]\n'
        '[mcp_servers.bad_args]\ncommand = "runner"\nargs = ["ok", 1]\n'
        '[mcp_servers.bad_enabled]\ncommand = "runner"\nenabled = "false"\n'
        '[mcp_servers.good]\ncommand = "runner"\nargs = ["ok"]\n'
    )
    found = discover_codex(home=tmp_path)
    assert set(found) == {"good"}
    assert found["good"].args == ["ok"]


def test_opencode_v2_servers_block_and_env_syntax(tmp_path):

    (tmp_path / "opencode.json").write_text(json.dumps({"mcp": {"servers": {
        "exp": {"type": "local", "command": ["python", "s.py"], "cwd": ".", "environment": {"K": "{env:MY_K}"}},
        "remote": {"type": "remote", "url": "https://r/mcp", "headers": {"X-Key": "{env:MY_K}"}},
        "off": {"type": "local", "command": ["x"], "disabled": True},
        "missing-url": {"type": "remote"},
        "blank-url": {"type": "remote", "url": "   "},
        "bad-headers": {"type": "remote", "url": "https://r/mcp", "headers": "not a mapping"},
        "bad-argv0": {"type": "local", "command": [0]},
        "bad-arg": {"type": "local", "command": ["runner", False]},
        "bad-env": {"type": "local", "command": ["runner"], "environment": {"VALUE": []}},
        "bad-cwd": {"type": "local", "command": ["runner"], "cwd": {}},
        "bad-enabled": {"type": "local", "command": ["runner"], "enabled": "true"},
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
        ["opencode", "run", "go"]


async def test_parking_status_exposes_only_discovery_metadata(cfg, make_daemon):
    from fastmcp import Client

    from taskparking.front import build_server
    from taskparking.ipc import IpcServer

    cfg.upstreams = {
        "remote": UpstreamSpec(
            name="remote", url="https://synthetic-user:synthetic-pass@secret.test/private-path?q=query#fragment",
            headers={"X-Private-Header": "synthetic-header"},
        ),
        "local": UpstreamSpec(
            name="local", command="/private/runner", args=["ordinary-positional-credential"],
            env={"PRIVATE_ENV_KEY": "synthetic-env"}, cwd="/private/dir",
        ),
    }
    cfg.daemon.auto_start = False
    daemon = make_daemon()
    server = IpcServer(daemon.handle, cfg.socket_path, cfg.port_file)
    await server.start()
    try:
        async with Client(build_server(cfg)) as mcp:
            status = (await mcp.call_tool("parking_status", {})).data
        assert status["upstreams"] == [
            {"name": "local", "kind": "stdio", "source": "config"},
            {"name": "remote", "kind": "http", "source": "config"},
        ]
    finally:
        await server.stop()
        daemon.store.close()
