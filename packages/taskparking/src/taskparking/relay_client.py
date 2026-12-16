"""`taskparking relay`: the laptop side of a hosted TaskParking.

Learns about jobs from the hosted instance's MCP Events stream (the
`taskparking.relay_job` event type on /mcp, push or poll) and claims them over
HTTPS (GET /relay/jobs). With [relay].transport = "longpoll", or while the
event stream is down, it long-polls /relay/jobs instead. Everything is
outbound ([remote] url + token; no inbound port, works behind NAT). Jobs:

  wake    resume a local agent session with THIS machine's command templates
          ([wakers.command]). The job carries data only: agent, session id,
          working directory, prompt. The hosted server can't choose the command.
  notify  show a desktop toast.

Safety checks on every wake: the agent must be claude/codex/opencode, the
session id and directory are validated like local parks, and the directory must
be under [relay].allowed_cwd_prefixes (default: your home directory).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
from pathlib import Path
from typing import Any, AsyncContextManager, AsyncIterator, Awaitable, Callable

from taskparking.config import Config
from taskparking.models import Parked
from taskparking.relay_events import RELAY_EVENT
from taskparking.remote import RemoteClient, RemoteError, machine_id
from taskparking.wakers.base import PendingWake, WakeContext
from taskparking.wakers.command import CommandWaker

log = logging.getLogger("taskparking.relay")

_PARK_RE = re.compile(r"^P-[0-9a-f]{8}$")
PROMPT_MAX = 20_000
LOCAL_AGENTS = {"claude", "codex", "opencode"}
REPORT_ATTEMPTS_ONCE = 6


def allowed_prefixes(cfg: Config) -> list[Path]:
    raw = cfg.relay.allowed_cwd_prefixes or [str(Path.home())]
    return [Path(os.path.expanduser(p)).resolve() for p in raw]


def cwd_allowed(cwd: str, prefixes: list[Path]) -> bool:
    return _allowed_cwd(cwd, prefixes) is not None


def _allowed_cwd(cwd: str, prefixes: list[Path]) -> Path | None:
    try:
        real = Path(cwd).resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    return real if real.is_dir() and any(real == p or p in real.parents for p in prefixes) else None


# events() -> async context manager yielding an async iterator of events (anything; each one means
# "there may be work"). Tests pass their own; the default subscribes with fastmcp-events.
EventSource = Callable[[], AsyncContextManager[AsyncIterator[Any]]]


class Relay:
    def __init__(self, cfg: Config, client: RemoteClient | None = None,
                 desktop: Callable[[str, str], Awaitable[bool]] | None = None,
                 command: CommandWaker | None = None, events: EventSource | None = None):
        self.cfg = cfg
        self.client = client or RemoteClient.from_config(cfg)
        self.machine = machine_id(cfg)
        if desktop is None:
            from taskparking.wakers.notify import desktop_notify

            desktop = desktop_notify
        self.desktop = desktop
        self.command = command or CommandWaker(cfg.wakers.command)
        self.prefixes = allowed_prefixes(cfg)
        self.events = events or self._fastmcp_events
        self._running: set[asyncio.Task[None]] = set()

    async def run_job(self, job: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        kind = job.get("kind")
        payload = job.get("payload") or {}
        try:
            if kind == "notify":
                title = str(payload.get("title", "TaskParking"))[:200]
                body = str(payload.get("body", ""))[:2000]
                ok = await self.desktop(title, body)
                return ok, {"shown": ok} if ok else {"error": "no desktop notifier available on this machine"}
            if kind == "wake":
                return await self._wake(payload)
            return False, {"error": f"unknown job kind {kind!r}"}
        except Exception as e:  # noqa: BLE001
            return False, {"error": f"{type(e).__name__}: {e}"[:1000]}

    async def _wake(self, payload: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        from taskparking.daemon import clean_origin

        parked_id = str(payload.get("parked_id", ""))
        if not _PARK_RE.match(parked_id):
            return False, {"error": "bad parked_id"}
        origin = clean_origin({"agent": payload.get("agent"), "session_id": payload.get("session_id"),
                               "cwd": payload.get("cwd")})
        if origin.get("agent") not in LOCAL_AGENTS:
            return False, {"error": f"agent {origin.get('agent')!r} can't be resumed by a relay"}
        cwd = origin.get("cwd")
        workdir = _allowed_cwd(cwd, self.prefixes) if cwd else None
        if workdir is None:
            return False, {"error": f"working directory {cwd!r} is not under [relay].allowed_cwd_prefixes "
                                    f"({', '.join(map(str, self.prefixes))})"}
        prompt = str(payload.get("prompt", ""))[:PROMPT_MAX]
        p = Parked(id=parked_id, created_at=0.0, handoff="", wait_kind="timer", origin_agent=origin["agent"],
                   origin_session_id=origin.get("session_id"), cwd=str(workdir))
        report = await self.command.fire(WakeContext(parked=p, outcome=str(payload.get("outcome", "done")),
                                                     prompt=prompt))
        if isinstance(report, PendingWake):
            report = await report.completion
        return True, report

    async def once(self, wait_s: float | None = None) -> int:
        """One poll; wait for its jobs to finish and report before exiting."""
        return await self._claim(wait_s, background=False)

    async def _claim(self, wait_s: float | None = None, *, background: bool = True) -> int:
        """A continuous relay keeps claiming even while a resume command is still running."""
        wait = self.cfg.relay.poll_wait_seconds if wait_s is None else wait_s
        jobs = await self.client.relay_jobs(self.machine, wait)
        tasks = [asyncio.create_task(self._run_and_report(job, background=background)) for job in jobs]
        if background:
            for task in tasks:
                self._running.add(task)
                task.add_done_callback(self._running.discard)
        else:
            for result in await asyncio.gather(*tasks, return_exceptions=True):
                if isinstance(result, BaseException):
                    raise result
        return len(jobs)

    async def _run_and_report(self, job: dict[str, Any], *, background: bool = False) -> None:
        ok, report = await self.run_job(job)
        log.info("job %s (%s, park %s): %s", job.get("id"), job.get("kind"), job.get("parked_id"),
                 "ok" if ok else report.get("error"))
        # Keep retrying this same acknowledgement. In particular a lost HTTP
        # response may mean the server already committed it.
        delay, attempts = 1.0, 0
        while True:
            attempts += 1
            try:
                await self.client.relay_done(str(job["id"]), ok, report)
                return
            except RemoteError as e:
                status = e.status
                retryable = (status is None or status in (408, 425, 429)
                             or 200 <= status < 300 or 500 <= status < 600)
                if not retryable or (not background and attempts >= REPORT_ATTEMPTS_ONCE):
                    log.warning("could not acknowledge relay job %s: %s", job["id"], e)
                    if not background:
                        raise
                    return
                log.warning("acknowledging relay job %s failed: %s (retry in %.0fs)", job["id"], e, delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60.0)

    # -- the event stream ----------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def _fastmcp_events(self) -> AsyncIterator[AsyncIterator[Any]]:
        """Subscribe to taskparking.relay_job on the hosted /mcp with this machine's API token."""
        from fastmcp import Client  # noqa: WPS433
        from fastmcp_events import EventsClientExtension, subscribe_events  # noqa: WPS433

        url = self.client.url + "/" + self.cfg.relay.mcp_path.lstrip("/")
        async with Client(url, auth=self.client.token, extensions=[EventsClientExtension()]) as c:
            yield subscribe_events(c, RELAY_EVENT, {"machine": self.machine}).__aiter__()

    @staticmethod
    def events_available() -> bool:
        try:
            import fastmcp  # noqa: F401, WPS433
            import fastmcp_events  # noqa: F401, WPS433
        except ImportError:
            return False
        return True

    async def _claim_now(self) -> None:
        try:
            await self._claim(wait_s=0)
        except RemoteError as e:
            log.warning("claiming relay jobs failed: %s", e)

    async def events_session(self, stop: asyncio.Event) -> None:
        """Claim what's waiting, then claim again on every event (and every sweep_seconds) until the
        stream ends, fails, or `stop` is set."""
        await self._claim(wait_s=0)  # anything queued while we were away (raises if the token is refused)
        sweep = max(5.0, float(self.cfg.relay.sweep_seconds))

        async def consume() -> None:
            async with self.events() as stream:
                log.info("relay for machine %r: listening for %s events", self.machine, RELAY_EVENT)
                async for _event in stream:
                    await self._claim_now()

        async def sweeper() -> None:
            while True:
                await asyncio.sleep(sweep)
                await self._claim_now()

        tasks = [asyncio.create_task(consume()), asyncio.create_task(sweeper()),
                 asyncio.create_task(stop.wait())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for t in done:
            if t is tasks[0] and not t.cancelled() and t.exception() is not None:
                raise t.exception()  # type: ignore[misc]
        if not stop.is_set():
            raise RemoteError("the event stream ended")

    async def run_forever(self, stop: asyncio.Event | None = None) -> None:
        stop = stop or asyncio.Event()
        transport = (self.cfg.relay.transport or "events").lower()
        try:
            if transport == "events" and self.events_available():
                await self._run_events(stop)
            else:
                if transport == "events":
                    log.warning("fastmcp-events is not installed; the relay long-polls instead")
                await self._run_longpoll(stop)
        finally:
            tasks = list(self._running)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_events(self, stop: asyncio.Event) -> None:
        """Events first; while the stream is down, long-poll for a while, then try the stream again."""
        log.info("relay for machine %r -> %s (events)", self.machine, self.client.url)
        backoff = 30.0
        while not stop.is_set():
            try:
                await self.events_session(stop)
                backoff = 30.0
            except RemoteError as e:
                if e.status in (401, 403):
                    log.error("hosted TaskParking rejected the token: %s", e)
                    await self._sleep(stop, 300.0)
                    continue
                log.warning("relay event stream: %s; long-polling for %.0fs", e, backoff)
                await self._run_longpoll(stop, for_s=backoff)
                backoff = min(backoff * 2, 600.0)
            except Exception as e:  # noqa: BLE001 — connection or protocol errors from the stream
                log.warning("relay event stream failed (%s: %s); long-polling for %.0fs",
                            type(e).__name__, e, backoff)
                await self._run_longpoll(stop, for_s=backoff)
                backoff = min(backoff * 2, 600.0)

    @staticmethod
    async def _sleep(stop: asyncio.Event, seconds: float) -> None:
        try:
            await asyncio.wait_for(stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _run_longpoll(self, stop: asyncio.Event, for_s: float | None = None) -> None:
        loop = asyncio.get_running_loop()
        until = None if for_s is None else loop.time() + for_s
        backoff = 2.0
        if for_s is None:
            log.info("relay for machine %r -> %s (long-poll)", self.machine, self.client.url)
        while not stop.is_set() and (until is None or loop.time() < until):
            try:
                await self._claim()
                backoff = 2.0
            except RemoteError as e:
                if e.status in (401, 403):
                    log.error("hosted TaskParking rejected the token: %s", e)
                    backoff = 300.0
                else:
                    log.warning("relay poll failed: %s (retry in %.0fs)", e, backoff)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, 300.0)
