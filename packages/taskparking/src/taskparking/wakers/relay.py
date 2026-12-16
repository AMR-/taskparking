"""relay waker (hosted side): resume a laptop agent through that laptop's relay.

A local agent (Claude Code, Codex, OpenCode) whose TaskParking front forwards
to a hosted instance parks with waker "command". The hosted instance can't run
commands on the laptop, so the park's wake becomes a relay job: data only
(agent, session id, working directory, prompt). The laptop's `taskparking relay`
picks it up over an outbound connection and runs its OWN local command
template, the same as the local command waker would.

The wake is deferred: the park stays `waking` until the relay reports back
(then done / input_required / ..., or wake_failed). If no relay reports within
[hosted].relay_job_timeout_hours, the park goes to wake_failed (still resumable).
"""

from __future__ import annotations

from typing import Any

from taskparking.clock import Clock
from taskparking.store import Store
from taskparking.wakers.base import WakeContext, Waker


class RelayWaker(Waker):
    name = "relay"

    def __init__(self, store: Store, clock: Clock):
        self.store = store
        self.clock = clock

    async def fire(self, ctx: WakeContext) -> dict[str, Any]:
        p = ctx.parked
        if not p.origin_machine:
            raise RuntimeError("relay waker: this park didn't come from a laptop relay (no origin machine)")
        if not p.origin_agent or p.origin_agent == "unknown":
            raise RuntimeError("relay waker: origin agent unknown; cannot pick a resume command")
        payload = {
            "parked_id": p.id,
            "outcome": ctx.outcome,
            "wake_attempt": p.wake_attempt,
            "agent": p.origin_agent,
            "session_id": p.origin_session_id,
            "cwd": p.cwd,
            "prompt": ctx.prompt,
        }
        job = self.store.enqueue_relay_job(p.tenant, p.user_id, p.origin_machine, p.id, "wake", payload,
                                           self.clock.now(), require_park=True)
        return {"waker": "relay", "deferred": True, "job": job, "machine": p.origin_machine}
