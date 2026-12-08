from pathlib import Path

from taskparking.cli import main
from taskparking.config import load_config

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
    assert main(["config", "init"]) == 0
    assert (tmp_path / "config.toml").exists()
    assert main(["config", "init"]) == 1  # no overwrite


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
