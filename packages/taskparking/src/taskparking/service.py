"""Install/uninstall the daemon as a user service (launchd on macOS, systemd --user on Linux)."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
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
        r = subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True, text=True, timeout=5)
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


def install(cfg: Config, relay: bool = False) -> Path:
    """Install the daemon (or, with relay=True, the laptop relay) as a user service."""
    label, unit, argv, description = _names(relay)
    cfg.home.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
        path.parent.mkdir(parents=True, exist_ok=True)
        plist = {
            "Label": label,
            "ProgramArguments": argv,
            "RunAtLoad": True,
            # Relaunch only on failure. With TASKPARKING_SERVICE=1 "already running" (an
            # auto-started daemon holds the lock) exits 0, so the service does not loop.
            "KeepAlive": {"SuccessfulExit": False},
            "StandardOutPath": str(cfg.home / "relay.log" if relay else cfg.log_path),
            "StandardErrorPath": str(cfg.home / "relay.log" if relay else cfg.log_path),
            "EnvironmentVariables": {**service_env(), "TASKPARKING_SERVICE": "1"},
        }
        with path.open("wb") as f:
            plistlib.dump(plist, f)
        path.chmod(0o600)  # may hold env values
        # On first install there is no previous service to unload.
        subprocess.run(["launchctl", "unload", str(path)], capture_output=True)
        _activate_service(["launchctl", "load", "-w", str(path)], path)
        return path
    if sys.platform.startswith("linux"):
        if not systemd_user_available():
            hint = ("In WSL2, enable systemd: add\n    [boot]\n    systemd=true\nto /etc/wsl.conf, run "
                    "`wsl.exe --shutdown` from Windows, reopen WSL, and retry. " if _in_wsl() else "")
            raise RuntimeError(
                "systemd --user isn't running here, so a service can't be installed. " + hint +
                "Without a service the daemon still auto-starts when an agent first uses TaskParking."
            )
        path = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd" / "user" / unit
        path.parent.mkdir(parents=True, exist_ok=True)
        env_file = cfg.home / "service.env"
        env_file.write_text("".join(f"{k}={v}\n" for k, v in sorted({**service_env(), "TASKPARKING_SERVICE": "1"}.items())))
        env_file.chmod(0o600)  # may hold secrets; keep it out of the world-readable unit
        path.write_text(
            f"[Unit]\nDescription={description}\nAfter=default.target\n\n"
            "[Service]\n"
            f"ExecStart={' '.join(argv)}\n"
            f"EnvironmentFile={env_file}\n"
            "Restart=on-failure\nRestartSec=5\n\n"
            "[Install]\nWantedBy=default.target\n"
        )
        _activate_service(["systemctl", "--user", "daemon-reload"], path)
        _activate_service(["systemctl", "--user", "enable", "--now", unit], path)
        return path
    raise RuntimeError("install-service supports macOS (launchd) and Linux (systemd --user); on Windows run `taskparking daemon` from Task Scheduler")


def uninstall(relay: bool = False) -> Path | None:
    label, unit, _argv, _desc = _names(relay)
    if sys.platform == "darwin":
        path = Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"
        if path.exists():
            subprocess.run(["launchctl", "unload", "-w", str(path)], check=False)
            path.unlink()
            return path
        return None
    if sys.platform.startswith("linux"):
        path = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd" / "user" / unit
        if path.exists():
            subprocess.run(["systemctl", "--user", "disable", "--now", unit], check=False)
            path.unlink()
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
            return path
        return None
    return None
