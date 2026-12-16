"""Install/uninstall the daemon as a user service (launchd on macOS, systemd --user on Linux)."""

from __future__ import annotations

import os
import plistlib
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from taskparking.config import Config

LABEL = "com.taskparking.daemon"
RELAY_LABEL = "com.taskparking.relay"

# Variables copied from the shell that runs `taskparking install-service` into the service
# definition. PATH matters most: the command waker runs `claude` / `codex` / `opencode`, and a
# launchd/systemd service otherwise gets a minimal PATH that usually doesn't include them.
# Add more with TASKPARKING_SERVICE_ENV="EXPERT_DESK_TOKEN,SLACK_WEBHOOK_URL".
_BASE_ENV = ("PATH", "HOME", "LANG", "CODEX_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME")


def service_env() -> dict[str, str]:
    extra = [k.strip() for k in os.environ.get("TASKPARKING_SERVICE_ENV", "").split(",") if k.strip()]
    keys = set(_BASE_ENV) | set(extra)
    return {k: v for k, v in os.environ.items() if k in keys or k.startswith("TASKPARKING_")}


def _daemon_argv() -> list[str]:
    return [sys.executable, "-m", "taskparking", "daemon", "--foreground"]


def _relay_argv() -> list[str]:
    return [sys.executable, "-m", "taskparking", "relay"]


def _names(relay: bool) -> tuple[str, str, list[str], str]:
    """(launchd label, systemd unit, argv, description)"""
    if relay:
        return RELAY_LABEL, "taskparking-relay.service", _relay_argv(), "TaskParking relay"
    return LABEL, "taskparking.service", _daemon_argv(), "TaskParking daemon"


def _in_wsl() -> bool:
    from taskparking.wakers.notify import is_wsl

    return is_wsl()


def systemd_user_available() -> bool:
    if not Path("/run/systemd/system").exists():
        return False
    try:
        r = subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True, text=True,
                           timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    # "running" or "degraded" both mean the user manager is up; errors mean no bus / no user manager
    return r.stdout.strip() in ("running", "degraded", "starting")


def _activate_service(argv: list[str], path: Path) -> None:
    try:
        subprocess.run(argv, capture_output=True, text=True, check=True)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip() or f"exit status {exc.returncode}"
        raise RuntimeError(f"wrote {path}, but {' '.join(argv)} failed: {detail}") from exc
    except OSError as exc:
        raise RuntimeError(f"wrote {path}, but could not run {argv[0]}: {exc}") from exc


def _write_private(path: Path, data: bytes) -> None:
    """Publish a complete file without following or writing through the old path."""
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def _env_file_contents(env: dict[str, str]) -> bytes:
    lines = []
    for key, value in sorted(env.items()):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise RuntimeError("invalid environment variable name in TASKPARKING_SERVICE_ENV")
        # systemd.exec(5): double-quoted EnvironmentFile values preserve real newlines
        # and whitespace; backslash and double quote are the only required escapes.
        if any(c == 0 or c == 0xFEFF or 0xD800 <= c <= 0xDFFF
               or 0xFDD0 <= c <= 0xFDEF or (c & 0xFFFF) in (0xFFFE, 0xFFFF)
               for c in map(ord, value)):
            raise RuntimeError(f"environment variable {key} cannot be encoded in a systemd EnvironmentFile")
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'{key}="{escaped}"\n')
    return "".join(lines).encode("utf-8")


def _systemd_env_path(path: Path) -> str:
    # EnvironmentFile= consumes the entire unquoted setting, expands %-specifiers,
    # then passes it to glob(3). Unlike ExecStart=, it does not unquote C escapes.
    raw = str(path.absolute())
    if "\n" in raw or "\r" in raw:
        raise RuntimeError("systemd EnvironmentFile paths cannot contain line breaks")
    literal = {"%": "%%", "*": "[*]", "?": "[?]", "[": "[[]", "\\": "[\\\\]"}
    return "".join(literal.get(c, c) for c in raw)


def _systemd_exec(argv: list[str]) -> str:
    # systemd.syntax(7) word quoting, plus literal %-specifiers. The ':' prefix
    # disables systemd.service(5) dollar expansion without involving a shell.
    escapes = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "%": "%%"}
    # systemd rejects some characters (e.g. quotes) in the executable path,
    # even when correctly escaped. Keep shell source constant and pass the
    # executable path and its arguments as positional parameters to exec.
    command = ["/bin/sh", "-c", 'exec "$@"', "taskparking", *argv]
    return ":" + " ".join('"' + "".join(escapes.get(c, c) for c in arg) + '"' for arg in command)


def _unit_path(unit: str) -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd" / "user" / unit


def _env_path(unit_path: Path) -> Path:
    return unit_path.with_name(f"{unit_path.name}.env")


def _launchd_target(label: str) -> tuple[str, str]:
    domain = f"gui/{os.getuid()}"
    return domain, f"{domain}/{label}"


def install(cfg: Config, relay: bool = False) -> Path:
    """Install the daemon (or, with relay=True, the laptop relay) as a user service."""
    label, unit, argv, description = _names(relay)
    cfg.home.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = {**service_env(), "TASKPARKING_SERVICE": "1"}
    for key in ("TASKPARKING_HOME", "TASKPARKING_CONFIG"):
        if key in env:
            env[key] = str(Path(env[key]).expanduser().absolute())
    if sys.platform == "darwin":
        path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
        path.parent.mkdir(parents=True, exist_ok=True)
        log_path = (cfg.home / "relay.log" if relay else cfg.log_path).absolute()
        plist = {
            "Label": label,
            "ProgramArguments": argv,
            "RunAtLoad": True,
            # Relaunch only on failure. With TASKPARKING_SERVICE=1 "already running" (an
            # auto-started daemon holds the lock) exits 0, so the service does not loop.
            "KeepAlive": {"SuccessfulExit": False},
            "StandardOutPath": str(log_path),
            "StandardErrorPath": str(log_path),
            "EnvironmentVariables": env,
        }
        _write_private(path, plistlib.dumps(plist, fmt=plistlib.FMT_BINARY))
        domain, target = _launchd_target(label)
        try:
            loaded = subprocess.run(["launchctl", "print", target], capture_output=True, check=False)
        except OSError as exc:
            raise RuntimeError(f"wrote {path}, but could not query launchctl: {exc}") from exc
        if loaded.returncode == 0:
            _activate_service(["launchctl", "bootout", target], path)
        _activate_service(["launchctl", "enable", target], path)
        _activate_service(["launchctl", "bootstrap", domain, str(path)], path)
        return path
    if sys.platform.startswith("linux"):
        if not systemd_user_available():
            hint = ("In WSL2, enable systemd: add\n    [boot]\n    systemd=true\nto /etc/wsl.conf, run "
                    "`wsl.exe --shutdown` from Windows, reopen WSL, and retry. " if _in_wsl() else "")
            raise RuntimeError(
                "systemd --user isn't running here, so a service can't be installed. " + hint +
                "Without a service the daemon still auto-starts when an agent first uses TaskParking."
            )
        path = _unit_path(unit)
        env_file = _env_path(path)
        env_setting = _systemd_env_path(env_file)
        env_bytes = _env_file_contents(env)
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_private(env_file, env_bytes)
        unit_contents = (
            f"[Unit]\nDescription={description}\nAfter=default.target\n\n"
            "[Service]\n"
            f"ExecStart={_systemd_exec(argv)}\n"
            f"EnvironmentFile={env_setting}\n"
            "Restart=on-failure\nRestartSec=5\n\n"
            "[Install]\nWantedBy=default.target\n"
        )
        _write_private(path, unit_contents.encode("utf-8"))
        _activate_service(["systemctl", "--user", "daemon-reload"], path)
        _activate_service(["systemctl", "--user", "enable", unit], path)
        _activate_service(["systemctl", "--user", "restart", unit], path)
        return path
    raise RuntimeError("install-service supports macOS (launchd) and Linux (systemd --user); on Windows run `taskparking daemon` from Task Scheduler")


def uninstall(relay: bool = False) -> Path | None:
    label, unit, _argv, _desc = _names(relay)
    if sys.platform == "darwin":
        path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
        if path.exists():
            _, target = _launchd_target(label)
            subprocess.run(["launchctl", "disable", target], check=False)
            subprocess.run(["launchctl", "bootout", target], check=False)
            path.unlink()
            return path
        return None
    if sys.platform.startswith("linux"):
        path = _unit_path(unit)
        if path.exists():
            subprocess.run(["systemctl", "--user", "disable", "--now", unit], check=False)
            path.unlink()
            _env_path(path).unlink(missing_ok=True)
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
            return path
        return None
    return None
