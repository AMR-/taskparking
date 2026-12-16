import json
import re
from pathlib import Path

import pytest

from taskparking.cli import main
from taskparking.config import ConfigError, load_config
from taskparking.identity import _hash

ROOT = Path(__file__).resolve().parents[3]
PKG_EXAMPLE = ROOT / "packages" / "taskparking" / "src" / "taskparking" / "example_config.toml"


def test_example_config_copies_in_sync():
    assert (ROOT / "taskparking.example.toml").read_text() == PKG_EXAMPLE.read_text(), \
        "edit packages/taskparking/src/taskparking/example_config.toml and copy it to the repo root"


def test_example_config_parses_and_uses_defaults(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text(PKG_EXAMPLE.read_text())
    cfg = load_config(p)
    assert cfg.wakers.default == "notify"
    assert cfg.webhook_receiver.enabled is False
    assert cfg.upstreams == {}  # the example must not create stub upstreams


def test_config_init_writes_once(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TASKPARKING_HOME", str(tmp_path))
    monkeypatch.delenv("TASKPARKING_CONFIG", raising=False)
    dest = tmp_path / "config.toml"
    assert main(["config", "init"]) == 0
    assert dest.read_text() == PKG_EXAMPLE.read_text()
    sentinel = b"# User's settings; preserve even this trailing space. \n"
    dest.write_bytes(sentinel)
    assert main(["config", "init"]) == 1  # no overwrite
    assert "not overwriting" in capsys.readouterr().err
    assert dest.read_bytes() == sentinel


def test_webhook_receiver_config_loads(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[webhook_receiver]\nenabled = true\nport = 9999\npublic_url = "https://x"\nsecret = "${S}"\nbogus = 1\n')
    cfg = load_config(p)
    w = cfg.webhook_receiver
    assert (w.enabled, w.port, w.public_url, w.secret) == (True, 9999, "https://x", "${S}")


def test_service_env_includes_path_and_extras(monkeypatch):
    from taskparking.service import service_env

    monkeypatch.setenv("PATH", "/opt/agents/bin:/usr/bin")
    monkeypatch.setenv("EXPERT_DESK_TOKEN", "t")
    monkeypatch.setenv("UNRELATED", "x")
    monkeypatch.setenv("TASKPARKING_SERVICE_ENV", "EXPERT_DESK_TOKEN")
    env = service_env()
    assert env["PATH"] == "/opt/agents/bin:/usr/bin" and env["EXPERT_DESK_TOKEN"] == "t"
    assert "UNRELATED" not in env and env["TASKPARKING_SERVICE_ENV"] == "EXPERT_DESK_TOKEN"


def test_managed_token_commands(cfg, capsys):
    assert main(["admin-token", "create"]) == 0
    result = capsys.readouterr().out
    token = re.search(r"tp_admin_[\w-]+", result)[0]
    assert f"TASKPARKING_ADMIN_TOKEN_HASH={_hash(token)}" in result
    assert main(["token", "create", "--user", "alex", "--label", "test"]) == 0
    result = capsys.readouterr().out
    token_id = re.search(r"T-[0-9a-f]+", result)[0]
    token = re.search(r"tp_[\w-]+", result)[0]
    assert cfg.store_path.is_file() and not cfg.tokens_path.exists()
    assert main(["token", "list"]) == 0
    result = capsys.readouterr().out
    assert json.loads(result)[0]["id"] == token_id and token not in result and _hash(token) not in result
    assert main(["token", "revoke", token_id]) == 0
    capsys.readouterr()
    assert main(["token", "list"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["revoked_at"] is not None


@pytest.mark.parametrize(("config", "key"), [
    ('notify = "no"', "[notify]"),
    ('[notify]\ndefault = "me"', "[notify].default"),
    ('[notify]\ndefault = ["me", 1]', "[notify].default[1]"),
    ('[notify]\non = "done"', "[notify].on"),
    ('[notify]\non = ["done", 1]', "[notify].on[1]"),
    ('[notify]\non = ["unsupported-event"]', "[notify].on[0]"),
    ('[notify]\ncontacts_file = false', "[notify].contacts_file"),
    ('[notify]\nwebhook_secret = 2', "[notify].webhook_secret"),
    ('[notify]\nroutes = []', "[notify].routes"),
    ('[notify.routes]\nmail = []', "[notify.routes.mail]"),
    ('[notify.routes.mail]\nother = true', "[notify.routes.mail]"),
    ('[notify.routes.mail]\nmcp = {server = "mail", tool = "send"}\nwebhook = "https://example.test/"',
     "[notify.routes.mail]"),
    ('[notify.routes.mail]\nwebhook = 1', "[notify.routes.mail].webhook"),
    ('[notify.routes.mail]\nwebhook = "not-a-url"', "[notify.routes.mail].webhook"),
    ('[notify.routes.mail]\nwebhook = "https://example.test/"\nsecret = []', "[notify.routes.mail].secret"),
    ('[notify.routes.mail]\nmcp = "send"', "[notify.routes.mail].mcp"),
    ('[notify.routes.mail]\nmcp = {tool = "send"}', "[notify.routes.mail].mcp.server"),
    ('[notify.routes.mail]\nmcp = {server = "mail", tool = 1}', "[notify.routes.mail].mcp.tool"),
    ('[notify.routes.mail]\nmcp = {server = "mail", tool = "send", args = []}', "[notify.routes.mail].mcp.args"),
    ('upstreams = []', "[upstreams]"),
    ('[upstreams]\nbad = "runner"', "[upstreams.bad]"),
    ('[upstreams.bad]\ncommand = "runner"\nargs = "one arg"', "[upstreams.bad].args"),
    ('[upstreams.bad]\ncommand = "runner"\nspawn = "sometimes"', "[upstreams.bad].spawn"),
])
def test_invalid_config_values_report_exact_key(tmp_path, config, key):
    p = tmp_path / "config.toml"
    p.write_text(config)
    with pytest.raises(ConfigError) as err:
        load_config(p)
    assert str(err.value).startswith(f"{key} ")
    assert "unsupported-event" not in str(err.value)


def test_typed_notify_config_preserves_valid_values(tmp_path):
    p = tmp_path / "config.toml"
    p.write_text(
        '[notify]\ncontacts_file = "people.yaml"\ndefault = []\non = ["DONE", "cancelled"]\n'
        'webhook_secret = "${NOTIFY_SECRET}"\n'
        '[notify.routes.mail]\nmcp = {server = "mail", tool = "send", args = {}}\n'
        '[notify.routes.sms]\nwebhook = "${SMS_URL}"\n'
        '[upstreams.worker]\ncommand = "runner"\nargs = ["one arg", ""]\nspawn = "never"\n'
    )
    cfg = load_config(p)
    assert cfg.notify.contacts_file == "people.yaml"
    assert cfg.notify.default == []
    assert cfg.notify.on == ["done", "cancelled"]
    assert cfg.notify.webhook_secret == "${NOTIFY_SECRET}"
    assert cfg.notify.routes == {
        "mail": {"mcp": {"server": "mail", "tool": "send", "args": {}}},
        "sms": {"webhook": "${SMS_URL}"},
    }
    assert cfg.upstreams["worker"].args == ["one arg", ""]
    assert cfg.upstreams["worker"].spawn == "never"


def test_cli_reports_keyed_notify_config_error(tmp_path, monkeypatch, capsys):
    p = tmp_path / "config.toml"
    p.write_text('[notify]\ndefault = "synthetic-contact"\n')
    monkeypatch.setenv("TASKPARKING_CONFIG", str(p))
    assert main(["contacts", "check"]) == 1
    result = capsys.readouterr()
    assert result.out == ""
    assert result.err == "error: [notify].default must be an array of strings\n"


@pytest.mark.parametrize(("argv", "key", "message"), [
    (["answer", "P-test", '{"synthetic-data":'], "responses", "invalid JSON"),
    (["answer", "P-test", "[]"], "responses", "expected a JSON object"),
    (["webhook-deliver", "synthetic-token", '{"synthetic-data":}'], "payload", "invalid JSON"),
    (["webhook-deliver", "synthetic-token", "NaN"], "payload", "JSON numbers must be finite"),
    (["webhook-deliver", "synthetic-token", '{"x": 1e309}'], "payload", "JSON numbers must be finite"),
    (["check-server", "synthetic-target", "--start", "start", "--args", '{"synthetic-data":'],
     "--args", "invalid JSON"),
    (["check-server", "synthetic-target", "--start", "start", "--args", "null"],
     "--args", "expected a JSON object"),
])
def test_cli_rejects_bad_json_before_dispatch(monkeypatch, capsys, argv, key, message):
    from taskparking import cli, conformance

    def unexpected(*args, **kwargs):
        pytest.fail("malformed arguments must not be dispatched")

    monkeypatch.setattr(cli, "_rpc", unexpected)
    monkeypatch.setattr(conformance, "check_server", unexpected)
    assert main(argv) == 2
    result = capsys.readouterr()
    assert result.out == ""
    assert result.err.startswith(f"error: {key}: {message}")
    assert "synthetic-" not in result.err and "Traceback" not in result.err


@pytest.mark.parametrize(("argv", "method", "params"), [
    (["answer", "P-test", '{"input": {"value": "ok"}}'],
     "answer", {"parked_id": "P-test", "responses": {"input": {"value": "ok"}}}),
    (["webhook-deliver", "test-token", '[1, "ok"]', "--failed"],
     "deliver_webhook", {"token": "test-token", "payload": [1, "ok"], "failed": True}),
    (["webhook-deliver", "test-token"],
     "deliver_webhook", {"token": "test-token", "payload": None, "failed": False}),
])
def test_cli_dispatches_valid_json(monkeypatch, capsys, argv, method, params):
    from taskparking import cli

    async def record(method, **params):
        return {"method": method, "params": params}

    monkeypatch.setattr(cli, "_rpc", record)
    assert main(argv) == 0
    assert json.loads(capsys.readouterr().out) == {"method": method, "params": params}


def test_check_server_dispatches_json_object(monkeypatch, capsys):
    from taskparking import conformance

    class Report:
        passed = True

        def as_dict(self):
            return {"passed": self.passed}

    async def check_server(target, start_tool, start_args, **_):
        assert (target, start_tool, start_args) == ("example", "start", {"timeout": 1.5})
        return Report()

    monkeypatch.setattr(conformance, "check_server", check_server)
    assert main(["check-server", "example", "--start", "start", "--args", '{"timeout": 1.5}', "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"passed": True}
