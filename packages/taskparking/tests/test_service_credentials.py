import os
import plistlib
import stat
import subprocess
from pathlib import Path

import pytest

from taskparking import service


pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX user service installer")


def test_systemd_rotation_uses_separate_private_environment_files(cfg, tmp_path, monkeypatch):
    root = tmp_path / 'systemd home %h * [test]? "\\"'
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root))
    monkeypatch.setattr(service.sys, "platform", "linux")
    monkeypatch.setattr(service.sys, "executable", '/runtime path/%n/$HOME/p"y\\thon')
    monkeypatch.setattr(service, "systemd_user_available", lambda: True)
    monkeypatch.setenv("TASKPARKING_SERVICE_ENV", "SERVICE_CREDENTIAL")
    env_value = '  space "quotes" \'single\' \\ $HOME %h `literal`\nTOKEN=not-an-assignment\r\t  '
    monkeypatch.setenv("SERVICE_CREDENTIAL", env_value)
    commands = []

    def run(argv, **kwargs):
        commands.append(argv[2:])
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(service.subprocess, "run", run)
    daemon = service.install(cfg)
    daemon_env = daemon.with_name("taskparking.service.env")
    daemon_before = daemon_env.read_bytes()
    expected = b'SERVICE_CREDENTIAL="  space \\"quotes\\" \'single\' \\\\ $HOME %h `literal`\nTOKEN=not-an-assignment\r\t  "\n'
    assert expected in daemon_before
    assert b"SERVICE_CREDENTIAL" not in daemon.read_bytes()
    assert (
        'ExecStart=:"/bin/sh" "-c" "exec \\"$@\\"" "taskparking" '
        '"/runtime path/%%n/$HOME/p\\"y\\\\thon" "-m" "taskparking" "daemon" "--foreground"'
        in daemon.read_text()
    )
    expected_dir = r'systemd home %%h [*] [[]test][?] "[\\]"'
    assert (
        f"EnvironmentFile={tmp_path}/{expected_dir}/systemd/user/taskparking.service.env"
        in daemon.read_text()
    )

    monkeypatch.setenv("SERVICE_CREDENTIAL", "relay-only")
    relay = service.install(cfg, relay=True)
    relay_env = relay.with_name("taskparking-relay.service.env")
    relay_before = relay_env.read_bytes()
    assert b'SERVICE_CREDENTIAL="relay-only"\n' in relay_before
    assert daemon_env.read_bytes() == daemon_before

    monkeypatch.setenv("SERVICE_CREDENTIAL", "daemon-rotated")
    assert service.install(cfg) == daemon
    assert b'SERVICE_CREDENTIAL="daemon-rotated"\n' in daemon_env.read_bytes()
    assert b"TOKEN=not-an-assignment" not in daemon_env.read_bytes()
    assert relay_env.read_bytes() == relay_before
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in (daemon_env, relay_env))
    assert commands == [
        ["daemon-reload"], ["enable", daemon.name], ["restart", daemon.name],
        ["daemon-reload"], ["enable", relay.name], ["restart", relay.name],
        ["daemon-reload"], ["enable", daemon.name], ["restart", daemon.name],
    ]

    assert service.uninstall(relay=True) == relay
    assert not relay_env.exists()
    assert daemon_env.exists()


def test_launchd_rotation_publishes_private_file_then_reloads(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(service.sys, "platform", "darwin")
    monkeypatch.setattr(service.Path, "home", lambda: tmp_path)
    monkeypatch.setenv("TASKPARKING_TEST_CREDENTIAL", "old")
    path = tmp_path / "Library" / "LaunchAgents" / "com.taskparking.daemon.plist"
    commands = []
    loaded = False

    def run(argv, **kwargs):
        nonlocal loaded
        command = argv[1]
        commands.append(command)
        if command == "print":
            return subprocess.CompletedProcess(argv, 0 if loaded else 113)
        if command == "bootstrap":
            loaded = True
        return subprocess.CompletedProcess(argv, 0)

    replace = os.replace
    writes = []

    def observed_replace(src, dest):
        assert dest == path
        assert stat.S_IMODE(Path(src).stat().st_mode) == 0o600
        if path.exists():
            assert plistlib.loads(path.read_bytes())["EnvironmentVariables"]["TASKPARKING_TEST_CREDENTIAL"] == "old"
        writes.append(plistlib.loads(Path(src).read_bytes())["EnvironmentVariables"]["TASKPARKING_TEST_CREDENTIAL"])
        replace(src, dest)

    monkeypatch.setattr(service.subprocess, "run", run)
    monkeypatch.setattr(service.os, "replace", observed_replace)
    assert service.install(cfg) == path
    monkeypatch.setenv("TASKPARKING_TEST_CREDENTIAL", "new\nvalue")
    assert service.install(cfg) == path
    assert writes == ["old", "new\nvalue"]
    assert plistlib.loads(path.read_bytes())["EnvironmentVariables"]["TASKPARKING_TEST_CREDENTIAL"] == "new\nvalue"
    assert commands == ["print", "enable", "bootstrap", "print", "bootout", "enable", "bootstrap"]
