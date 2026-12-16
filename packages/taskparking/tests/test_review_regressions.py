"""Regressions across daemon, configuration, and platform integrations."""

import asyncio
import subprocess

import pytest

from taskparking import models
from taskparking.config import Config, MissingSecret, UpstreamSpec, WebhookReceiverConfig
from taskparking.daemon import Daemon, clean_origin
from taskparking.ipc import IpcClient
from taskparking.store import Store


# frames above asyncio's 64 KiB default line limit
async def test_ipc_handles_large_results(cfg, clock, registry, handoff, origin, tmp_path):
    cfg.daemon.tick_seconds = 0.05
    d = Daemon(cfg=cfg, store=Store(tmp_path / "p.sqlite"), clock=clock, wakers=registry)
    runner = asyncio.create_task(d.run())
    await asyncio.sleep(0.2)
    c = IpcClient(cfg.socket_path, cfg.port_file)
    big_note = handoff + "\n" + ("x" * 10 + " ") * 30_000          # ~330 KB request
    out = await c.call("park", handoff=big_note, wait_on={"kind": "webhook"}, origin=origin)
    await c.call("deliver_webhook", token=out["webhook_token"], payload={"log": "y" * 500_000})
    r = await c.call("resume", parked_id=out["parked_id"])         # ~500 KB response
    assert len(r["result"]["log"]) == 500_000
    assert len(await c.call("list", limit=10)) == 1
    await c.call("shutdown")
    await c.close()
    await asyncio.wait_for(runner, timeout=5)


# shutdown must not hang while a front holds its connection open
async def test_shutdown_with_connected_front(cfg, clock, registry, tmp_path):
    cfg.daemon.tick_seconds = 0.05
    d = Daemon(cfg=cfg, store=Store(tmp_path / "p.sqlite"), clock=clock, wakers=registry)
    runner = asyncio.create_task(d.run())
    await asyncio.sleep(0.2)
    idle_front = IpcClient(cfg.socket_path, cfg.port_file)
    await idle_front.call("ping")                                   # connected, then idle in readline()
    ctl = IpcClient(cfg.socket_path, cfg.port_file)
    await ctl.call("shutdown")
    await asyncio.wait_for(runner, timeout=5)                       # used to hang forever on 3.12+
    assert not cfg.socket_path.exists()
    await idle_front.close()
    await ctl.close()


# origin fields end up as argv of the resume command
@pytest.mark.parametrize("sid", ["--dangerously-skip-permissions", "-x", "a b", "a;b", "x" * 200, "../etc"])
def test_clean_origin_rejects_bad_session_ids(sid):
    with pytest.raises(ValueError):
        clean_origin({"session_id": sid})


def test_clean_origin_accepts_representative_ids():
    for sid in ("3f6c1a2e-8b4d-4c7a-9e21-5d0b7f9a6c13", "ses_ab12CD", "thread:42.a"):
        assert clean_origin({"session_id": sid})["session_id"] == sid
    with pytest.raises(ValueError):
        clean_origin({"agent": "bash"})
    assert clean_origin({"agent": "Claude"})["agent"] == "claude"


async def test_park_rejects_injected_session_id(make_daemon, handoff):
    d = make_daemon()
    with pytest.raises(ValueError):
        await d.park(handoff, {"kind": "timer", "in_seconds": 1},
                     origin={"agent": "claude", "session_id": "--dangerously-skip-permissions"})


# a configured ${VAR} secret that expands to empty must fail closed
async def test_receiver_refuses_to_start_without_secret(cfg, make_daemon, monkeypatch):
    monkeypatch.delenv("TP_TEST_SECRET", raising=False)
    cfg.webhook_receiver = WebhookReceiverConfig(enabled=True, port=0, secret="${TP_TEST_SECRET}")
    d = make_daemon()
    with pytest.raises(MissingSecret):
        await d.webhooks.start()


# input_required parks keep their upstream connection alive
def test_active_for_upstream_counts_input_required():
    s = Store(":memory:")
    from taskparking.models import Parked

    for st in (models.INPUT_REQUIRED, models.WAKING, models.DONE):
        s.insert(Parked(id=models.new_id(), created_at=0, handoff="n", wait_kind=models.WAIT_TASK,
                        upstream_server="u", upstream_task_id="t", status=st))
    assert s.active_for_upstream("u") == 2


# a crash between claim and finish must not strand a park in `waking`
async def test_recover_stuck_waking(make_daemon, handoff, origin):
    d = make_daemon()
    out = await d.park(handoff, {"kind": "timer", "in_seconds": 1}, origin=origin)
    d.store.transition(out["parked_id"], models.WAITING, models.WAKING, outcome=models.DONE)
    assert d.watcher.recover_stuck() == 1
    assert d.store.get(out["parked_id"]).status == models.WAKE_FAILED


# retry-wake lands on the intended outcome, not one guessed from result is None
async def test_retry_wake_uses_recorded_outcome(make_daemon, registry, handoff, origin):
    from taskparking.wakers.fake import FakeWaker

    failing = FakeWaker(fail=True)
    registry.register(failing)
    d = make_daemon()
    out = await d.park(handoff, {"kind": "webhook"}, origin=origin)
    await d.deliver_webhook(out["webhook_token"], None)            # success with an empty body
    assert d.store.get(out["parked_id"]).status == models.WAKE_FAILED
    failing.fail = False
    await d.retry_wake(out["parked_id"])
    assert d.store.get(out["parked_id"]).status == models.DONE    # used to become `failed`


# nothing secret-looking in what the model sees
def test_redaction_strips_query_and_token_args():
    spec = UpstreamSpec(name="x", url="https://mcp.example.com/mcp?api_key=SEKRIT#frag")
    assert spec.redacted()["url"] == "https://mcp.example.com/mcp"
    spec = UpstreamSpec(name="y", command="srv", args=["--token", "SEKRIT", "--api-key=SEKRIT2", "--port", "8000",
                                                         "ghp_" + "a" * 36])
    args = spec.redacted()["args"]
    assert "SEKRIT" not in " ".join(args) and "SEKRIT2" not in " ".join(args)
    assert "8000" in args and "ghp_" not in " ".join(args)


# expiry applies to every active status, not just polled ones
async def test_blocked_auth_park_still_expires(make_daemon, clock, fake_waker, handoff, origin):
    d = make_daemon()
    out = await d.park(handoff, {"kind": "webhook"}, origin=origin, expires_in_hours=1)
    d.store.transition(out["parked_id"], models.WAITING, models.BLOCKED_AUTH)
    clock.advance(3601)
    assert await d.tick() == 1
    assert d.store.get(out["parked_id"]).status == models.EXPIRED


# id collisions are retried, not surfaced
def test_insert_retries_on_id_collision():
    from taskparking.models import Parked

    s = Store(":memory:")
    a = Parked(id="P-same", created_at=0, handoff="n", wait_kind=models.WAIT_TIMER)
    b = Parked(id="P-same", created_at=0, handoff="n", wait_kind=models.WAIT_TIMER)
    s.insert(a)
    s.insert(b)
    assert b.id != "P-same" and s.get(b.id) is not None


# untrusted text never becomes script source in the desktop notifier
async def test_notify_passes_body_as_data(monkeypatch):
    from taskparking.wakers import notify

    captured = {}

    class P:
        returncode = 0

        async def wait(self):
            return 0

    async def fake_exec(*cmd, env=None, **kw):
        captured["cmd"], captured["env"] = cmd, env
        return P()

    monkeypatch.setattr(notify.asyncio, "create_subprocess_exec", fake_exec)
    evil = "'); Start-Process calc; #\" & do shell script \"rm -rf ~\""
    for platform, which in (("darwin", {"osascript"}), ("win32", set()), ("linux", {"notify-send"})):
        monkeypatch.setattr(notify.sys, "platform", platform)
        monkeypatch.setattr(notify.shutil, "which", lambda n, w=which: n if n in w else None)
        assert await notify.desktop_notify("title", evil)
        script_parts = [a for a in captured["cmd"] if a != evil]
        assert all(evil not in a for a in script_parts), platform  # body only ever appears as its own argv/env
        if platform == "win32":
            assert captured["env"]["TP_BODY"] == evil


# discovery reads what the docs and smoke scripts use
def test_discovery_codex_home_and_project_opencode(tmp_path, monkeypatch):
    from taskparking.discovery import discover_all, discover_codex

    ch = tmp_path / "isolated-codex"
    ch.mkdir()
    (ch / "config.toml").write_text('[mcp_servers.slow-experiment]\ncommand = "python"\nargs = ["s.py"]\n')
    monkeypatch.setenv("CODEX_HOME", str(ch))
    assert "slow-experiment" in discover_codex()

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "opencode.json").write_text('{"mcp": {"exp": {"type": "local", "command": ["python", "s.py"]},'
                                        ' "off": {"type": "local", "command": ["x"], "enabled": false}}}')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "nocfg"))
    cfg = Config()
    cfg.discovery.claude_code = False
    found = discover_all(cfg, cwd=str(proj), home=tmp_path)
    assert found["exp"].source == "opencode_project" and "off" not in found


# handoff scanner: catch real secrets, allow our own vocabulary
def test_handoff_scanner_false_positives():
    from taskparking.handoff import HandoffError, validate

    ok = ("## Original request\nx\n## Blocked on\nwebhook_token: Xk9_2mZpQ7rT4vB8wE1nY6 from park P-1\n"
          "secret: see 1Password vault 'infra'\n## What to do per outcome\nx\n## How to verify\nx")
    validate(ok)  # must not raise
    with pytest.raises(HandoffError):
        validate("## Original request\napi_key = Zx9qL2mN8pR4tV6wY1aB3c\n")


def test_fake_waker_not_registered_in_production(monkeypatch):
    from taskparking.wakers import make_registry

    monkeypatch.delenv("TASKPARKING_ENABLE_FAKE_WAKER", raising=False)
    assert "fake" not in make_registry(Config()).names()
    monkeypatch.setenv("TASKPARKING_ENABLE_FAKE_WAKER", "1")
    assert "fake" in make_registry(Config()).names()


# WSL2: Windows toast through interop, body passed as data via WSLENV
def test_wsl_notifier_uses_windows_toast(monkeypatch, tmp_path):
    from taskparking.wakers import notify

    monkeypatch.setattr(notify.sys, "platform", "linux")
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu-24.04")
    monkeypatch.setenv("WSLENV", "FOO/p")
    monkeypatch.setattr(notify.shutil, "which", lambda n: "/mnt/c/WINDOWS/powershell.exe" if n == "powershell.exe" else
                        ("/usr/bin/notify-send" if n == "notify-send" else None))
    evil = "'); Start-Process calc; #"
    cmd, env = notify._notify_command("t", evil)
    assert cmd[0].endswith("powershell.exe") and all(evil not in a for a in cmd)
    assert env["TP_BODY"] == evil and env["WSLENV"] == "FOO/p:TP_TITLE/u:TP_BODY/u"


def test_native_linux_uses_notify_send(monkeypatch):
    from taskparking.wakers import notify

    monkeypatch.setattr(notify.sys, "platform", "linux")
    monkeypatch.setattr(notify, "is_wsl", lambda: False)
    monkeypatch.setattr(notify.shutil, "which", lambda n: "/usr/bin/notify-send" if n == "notify-send" else None)
    cmd, env = notify._notify_command("t", "b")
    assert cmd == ["notify-send", "--", "t", "b"] and env is None


def test_install_service_without_systemd_explains(monkeypatch, cfg):
    from taskparking import service

    monkeypatch.setattr(service.sys, "platform", "linux")
    monkeypatch.setattr(service, "systemd_user_available", lambda: False)
    monkeypatch.setattr(service, "_in_wsl", lambda: True)
    with pytest.raises(RuntimeError, match="wsl.conf"):
        service.install(cfg)


@pytest.mark.parametrize(("platform", "command"), [("linux", "systemctl"), ("darwin", "launchctl")])
def test_install_service_reports_activation_failure(monkeypatch, cfg, tmp_path, platform, command):
    from taskparking import service

    commands = []

    def run(argv, *, capture_output=False, text=False, check=False):
        commands.append(argv)
        if check:
            raise subprocess.CalledProcessError(1, argv, stderr="permission denied by service manager")
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(service.sys, "platform", platform)
    monkeypatch.setattr(service, "systemd_user_available", lambda: True)
    monkeypatch.setattr(service.subprocess, "run", run)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(service.Path, "home", lambda: tmp_path)
    with pytest.raises(RuntimeError, match=rf"wrote .*{command}.*permission denied by service manager"):
        service.install(cfg)
    if platform == "linux":
        assert commands == [["systemctl", "--user", "daemon-reload"]]
    else:
        assert [args[1] for args in commands] == ["unload", "load"]
