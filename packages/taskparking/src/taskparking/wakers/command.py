"""command waker: resume the originating agent's session (or start a fresh one).

The daemon executes only locally configured or built-in templates. Model- or
upstream-supplied strings are substituted into placeholders as single argv
tokens, never re-parsed by a shell.

Default templates were verified 2026-12-03 against megamen32/agent-resume and
the vendors' CLI docs. Re-verify when you upgrade an agent.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import signal
import sys
import time
from pathlib import Path
from typing import Any

from taskparking.config import home
from taskparking.wakers.base import PendingWake, WakeContext, Waker

DEFAULT_TEMPLATES: dict[str, str] = {
    # Claude Code: headless resume of a specific session. Note: `claude -p` gets no MCP Tasks,
    # so the resumed session relies on TaskParking's `resume` tool, which is exactly the point.
    "claude": "claude --print --resume {session} {prompt}",
    "claude_no_session": "claude --print --continue {prompt}",
    # Codex: `-C` must come BEFORE `resume` to set the working directory.
    "codex": "codex exec -C {cwd} resume {session} {prompt}",
    "codex_no_session": "codex exec -C {cwd} resume --last {prompt}",
    # OpenCode
    # OpenCode: `opencode run` is the headless form. (`opencode --session X --prompt P` opens the TUI,
    # which can't run under the daemon.)
    "opencode": "opencode run --session {session} {prompt}",
    "opencode_no_session": "opencode run --continue {prompt}",
}


def render(template: str, **values: str) -> list[str]:
    """Split the template with shlex, then substitute placeholders token-by-token.
    A placeholder always yields exactly one argv token, whatever it contains."""
    out: list[str] = []
    for tok in shlex.split(template):
        try:
            out.append(tok.format(**values))
        except (KeyError, IndexError) as e:
            raise ValueError(f"command template references unknown placeholder {e} in {template!r}") from e
    return out


class CommandWaker(Waker):
    name = "command"

    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg or {}
        self.templates = {**DEFAULT_TEMPLATES, **{k: v for k, v in self.cfg.items() if isinstance(v, str)}}
        self.timeout = float(self.cfg.get("timeout_seconds", 1800))
        self.grace = float(self.cfg.get("grace_seconds", 3))

    def pick_template(self, agent: str | None, session: str | None) -> str:
        if not agent or agent == "unknown":
            raise RuntimeError("command waker: origin agent unknown; cannot pick a resume command (use notify, or pass origin_agent)")
        key = agent if session else f"{agent}_no_session"
        if key not in self.templates:
            raise RuntimeError(f"command waker: no template {key!r} in [wakers.command]")
        return self.templates[key]

    async def fire(self, ctx: WakeContext) -> dict[str, Any] | PendingWake:
        p = ctx.parked
        template = self.pick_template(p.origin_agent, p.origin_session_id)
        argv = render(
            template,
            session=p.origin_session_id or "",
            cwd=p.cwd or ".",
            prompt=ctx.prompt,
            parked_id=p.id,
        )
        log_dir = home() / "wakes"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"{p.id}-{int(time.time())}.log"
        with log_path.open("ab") as log:
            log.write(("$ " + " ".join(shlex.quote(a) for a in argv) + "\n").encode())
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=p.cwd or None,
                stdout=log,
                stderr=asyncio.subprocess.STDOUT,
                stdin=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
        report = {"waker": "command", "pid": proc.pid, "argv0": argv[0], "log": str(log_path), "state": "running"}
        task = asyncio.create_task(self._finish(proc, log_path, report))
        try:
            done, _ = await asyncio.wait({task}, timeout=self.grace)
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await self._kill(proc)
            raise
        return task.result() if done else PendingWake(report, task)

    async def _finish(self, proc: asyncio.subprocess.Process, log_path: Path,
                      report: dict[str, Any]) -> dict[str, Any]:
        try:
            rc = await asyncio.wait_for(proc.wait(), timeout=self.timeout)
        except asyncio.CancelledError:
            await self._kill(proc)
            raise
        except TimeoutError:
            await self._kill(proc)
            error = f"resume command timed out after {self.timeout:g}s"
        else:
            if rc == 0:
                return {**report, "state": "exited_0"}
            error = f"resume command exited {rc}"
        with log_path.open("ab") as log:
            log.write(f"\n[taskparking] {error}\n".encode())
        raise RuntimeError(f"{error}; see {log_path}")

    @staticmethod
    async def _kill(proc: asyncio.subprocess.Process) -> None:
        # Kill the group so MCP servers spawned by the agent are stopped too.
        if proc.returncode is None:
            try:
                if sys.platform != "win32":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except ProcessLookupError:
                pass
        await proc.wait()
