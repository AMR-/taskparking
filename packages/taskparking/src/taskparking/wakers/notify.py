"""notify waker and desktop toasts.

`notify` is the "don't start an agent" waker: the park is marked finished and
the people in its contacts are told (see taskparking.notifier). The desktop
toast helpers here are used by the notifier and by the laptop relay.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
from pathlib import Path
from typing import Any

from taskparking.wakers.base import WakeContext, Waker


def is_wsl() -> bool:
    """True inside Windows Subsystem for Linux."""
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        return "microsoft" in Path("/proc/version").read_text().lower()
    except OSError:
        return False


# Windows toast. Title and body come from environment variables, never spliced into the script.
# The AppId is Windows PowerShell's, which is registered on every Windows 10/11 install; an
# unregistered id like "TaskParking" makes Windows drop the toast silently.
_PS_TOAST = (
    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null;"
    "$t=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent('ToastText02');"
    "$n=$t.GetElementsByTagName('text');"
    "$n.Item(0).AppendChild($t.CreateTextNode($env:TP_TITLE))|Out-Null;"
    "$n.Item(1).AppendChild($t.CreateTextNode($env:TP_BODY))|Out-Null;"
    "$id='{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe';"
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($id).Show($t)"
)


def _notify_command(title: str, body: str) -> tuple[list[str], dict[str, str] | None] | None:
    """Pick the notifier for this platform. Returns (argv, env) or None if there is none."""
    if sys.platform == "darwin" and shutil.which("osascript"):
        return (["osascript", "-e", "on run argv", "-e", "display notification (item 1 of argv) with title (item 2 of argv)",
                 "-e", "end run", "--", body, title], None)
    if sys.platform == "win32":
        return (["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS_TOAST],
                {**os.environ, "TP_TITLE": title, "TP_BODY": body})
    if is_wsl():
        # In WSL, notify-send usually has no notification daemon to talk to (it may "succeed" and show
        # nothing), so use a Windows toast through WSL interop. WSLENV forwards the two variables to
        # the Windows process.
        ps = shutil.which("powershell.exe") or "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
        if shutil.which("powershell.exe") or Path(ps).exists():
            wslenv = ":".join(x for x in (os.environ.get("WSLENV", ""), "TP_TITLE/u", "TP_BODY/u") if x)
            return ([ps, "-NoProfile", "-NonInteractive", "-Command", _PS_TOAST],
                    {**os.environ, "TP_TITLE": title, "TP_BODY": body, "WSLENV": wslenv})
    if shutil.which("notify-send"):
        return (["notify-send", "--", title, body], None)
    return None


async def desktop_notify(title: str, body: str) -> bool:
    """Show a desktop notification. `body` is untrusted (it previews upstream results), so it is
    never interpolated into a script: it travels as argv / environment and the script reads it."""
    picked = _notify_command(title, body[:500])
    if picked is None:
        return False
    cmd, env = picked
    try:
        proc = await asyncio.create_subprocess_exec(*cmd, env=env, stdout=asyncio.subprocess.DEVNULL,
                                                    stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return False
    try:
        await asyncio.wait_for(proc.wait(), timeout=20)
    except asyncio.TimeoutError:
        proc.kill()
        return False
    return proc.returncode == 0


class NotifyWaker(Waker):
    """Wakes nothing. Notifications go out after every wake attempt regardless of waker, so
    with this waker the people in the park's contacts are the only ones told."""

    name = "notify"

    def __init__(self, cfg: dict[str, Any] | None = None):
        self.cfg = cfg or {}

    async def fire(self, ctx: WakeContext) -> dict[str, Any]:
        return {"waker": "notify", "note": "no agent started; the park's contacts are notified"}
