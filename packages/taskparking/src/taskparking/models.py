"""Data model for parked items."""

from __future__ import annotations

import json
import math
import secrets
from dataclasses import asdict, dataclass, field
from typing import Any

# Status lifecycle:
#   initializing -> waiting             (Events negotiation)
#   waiting -> waking -> done            (normal)
#   waiting -> blocked_auth              (upstream can't be reached/authed; notify once, no retry loop)
#   waiting -> waking -> input_required  (upstream task asked a question; agent is woken to answer)
#   input_required -> answering -> waiting (tasks/update acknowledged)
#                              -> answer_uncertain (no acknowledgment; never replay)
#   waiting -> failed / cancelled / expired
#   waking  -> wake_failed               (result is kept; resume() still works; waker can be retried)
INITIALIZING = "initializing"
WAITING = "waiting"
WAKING = "waking"
DONE = "done"
WAKE_FAILED = "wake_failed"
WAKE_UNCERTAIN = "wake_uncertain"  # dispatch was interrupted; automatic re-delivery is unsafe
BLOCKED_AUTH = "blocked_auth"
INPUT_REQUIRED = "input_required"
ANSWERING = "answering"
ANSWER_UNCERTAIN = "answer_uncertain"
FAILED = "failed"
CANCELLED = "cancelled"
EXPIRED = "expired"

TERMINAL = {DONE, WAKE_FAILED, WAKE_UNCERTAIN, FAILED, CANCELLED, EXPIRED}
ACTIVE = {INITIALIZING, WAITING, BLOCKED_AUTH, INPUT_REQUIRED, ANSWER_UNCERTAIN}
POLLING = {INITIALIZING, WAITING, WAKING, ANSWERING}  # wait() keeps waiting only in these
ANSWERABLE = {INPUT_REQUIRED, WAKING, WAKE_FAILED, WAKE_UNCERTAIN}

# wait_kind values
WAIT_TASK = "task"        # an MCP Tasks handle on an upstream server (proxy / call path)
WAIT_TICKET = "ticket"    # poll a check-tool on an upstream server (side-by-side path)
WAIT_TIMER = "timer"      # wake at a wall-clock time
WAIT_WEBHOOK = "webhook"  # complete on a POST to the park's capability URL, signed if required
WAIT_EVENT = "event"      # wake on the first matching event from an upstream's Events extension

WAIT_KINDS = {WAIT_TASK, WAIT_TICKET, WAIT_TIMER, WAIT_WEBHOOK, WAIT_EVENT}

# Owner of parks created through the local socket (single-user profile)
LOCAL_TENANT = "local"
LOCAL_USER = "local"

# Events a human can be notified about (statuses plus wake_failed / blocked_auth)
NOTIFY_EVENTS = {DONE, FAILED, EXPIRED, INPUT_REQUIRED, WAKE_FAILED, BLOCKED_AUTH, CANCELLED}
DEFAULT_NOTIFY_ON = [DONE, FAILED, EXPIRED, INPUT_REQUIRED, WAKE_FAILED, BLOCKED_AUTH]


def new_id() -> str:
    # Short, model-friendly ids: P-7f3a2c9e (32 bits; the store retries on collision)
    return "P-" + secrets.token_hex(4)


@dataclass
class Parked:
    id: str
    created_at: float
    handoff: str
    wait_kind: str
    status: str = WAITING
    origin_agent: str | None = None        # claude | codex | opencode | unknown
    origin_session_id: str | None = None
    cwd: str | None = None
    # task wait
    upstream_server: str | None = None
    upstream_task_id: str | None = None
    # ticket wait
    check_tool: str | None = None
    check_args: dict[str, Any] = field(default_factory=dict)
    # timer wait
    wake_at: float | None = None
    # webhook wait (also event parks delivered by webhook)
    webhook_token: str | None = None
    webhook_secret: str | None = None   # whsec_ secret for Standard Webhooks (Events-format) deliveries
    # polling bookkeeping
    poll_interval_s: float = 5.0
    next_poll_at: float = 0.0
    attempts: int = 0
    last_error: str | None = None
    # outcome
    result: Any = None
    waker: str = "notify"
    woken_at: float | None = None
    finalized_at: float | None = None  # completion/cancellation time for record retention
    expires_at: float | None = None
    outcome: str | None = None   # intended final status, recorded when the park is claimed for waking
    wake_attempt: str | None = None  # ties an asynchronous wake report to this claim
    wake_event: str | None = None  # one logical completion, stable across delivery retries
    # ownership (hosted profile). Local parks belong to tenant "local", user "local".
    tenant: str = LOCAL_TENANT
    user_id: str = LOCAL_USER
    user_email: str | None = None   # hosted: the signed-in user's address, for the built-in `me` contact
    # what people see in notifications and lists (short, one line, written by the agent)
    label: str | None = None
    # optional replacement for the wake prompt's resume sentence; omitted from public()
    resume_instruction: str | None = None
    # contact ids to notify; None = the configured default
    notify: list[str] | None = None
    # where the parking agent runs: local | copilot | chatgpt | <target type> | unknown
    platform: str | None = None
    # the laptop (relay machine id) a remote local agent parked from; wakes go through its relay
    origin_machine: str | None = None
    # a link to the conversation the wake started, when the platform returns one
    wake_link: str | None = None
    # Internal resolver scope and fingerprint. Old rows have none and use their recorded origin.
    upstream_scope: str | None = None
    upstream_cwd: str | None = None
    upstream_binding: str | None = None
    wake_started_at: float | None = None  # distinguishes an interrupted dispatch from an unstarted claim
    # Null means this park predates destination binding. An empty notification map authorizes no deliveries.
    wake_destination: str | None = field(default=None, repr=False)
    notify_destinations: dict[str, str] | None = field(default=None, repr=False)
    strict_expiry: int = 0  # 1 when created with a hosted duration limit; persists across worker restarts

    @property
    def needs_input(self) -> bool:
        return (self.status == INPUT_REQUIRED or
                (self.status in (WAKING, WAKE_FAILED, WAKE_UNCERTAIN) and self.outcome == INPUT_REQUIRED))

    def set_expiry(self, requested_hours: float | None, default_hours: float | None,
                   max_hours: int | None = None) -> None:
        hours = requested_hours or default_hours  # preserve 0/None -> default
        if max_hours is None:
            self.strict_expiry = 0
            self.expires_at = self.created_at + hours * 3600 if hours else None
            if self.expires_at is not None and self.wake_at is not None and self.expires_at <= self.wake_at:
                self.expires_at = self.wake_at + 3600
            return

        if requested_hours is not None and (
            type(requested_hours) not in (int, float) or not 0 <= requested_hours <= max_hours
        ):
            raise ValueError(f"expires_in_hours must be a finite number from 0 to your account limit of {max_hours} hours")
        # A disabled (0), non-finite, or longer daemon default cannot remove the cap.
        hours = hours if hours is not None and 0 < hours <= max_hours else max_hours
        deadline = self.created_at + max_hours * 3600
        self.expires_at = self.created_at + hours * 3600
        if self.wake_at is not None:
            if not math.isfinite(self.wake_at) or self.wake_at > deadline:
                raise ValueError(f"timer wake must be finite and within your account limit of {max_hours} hours")
            if self.expires_at <= self.wake_at:
                self.expires_at = min(self.wake_at + 3600, deadline)
        self.strict_expiry = 1

    def expiry_result(self, now: float) -> dict[str, Any]:
        result: dict[str, Any] = {"kind": "expired", "at": now}
        task_deadline = self.check_args.get("task_expires_at") if self.wait_kind == WAIT_TASK else None
        if task_deadline is not None and now >= task_deadline:
            result["reason"] = ("the upstream task's lifetime (ttlMs) ran out; the server may have "
                                "discarded it. Start the work again if it's still needed.")
        return result

    def to_row(self) -> dict[str, Any]:
        d = asdict(self)
        d["check_args"] = json.dumps(self.check_args)
        d["result"] = json.dumps(self.result) if self.result is not None else None
        d["notify"] = json.dumps(self.notify) if self.notify is not None else None
        d["notify_destinations"] = json.dumps(self.notify_destinations) if self.notify_destinations is not None else None
        return d

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "Parked":
        row = dict(row)
        row["check_args"] = json.loads(row.get("check_args") or "{}")
        r = row.get("result")
        row["result"] = json.loads(r) if r else None
        n = row.get("notify")
        row["notify"] = json.loads(n) if n else None
        bindings = row.get("notify_destinations")
        row["notify_destinations"] = json.loads(bindings) if bindings is not None else None
        known = cls.__dataclass_fields__  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in row.items() if k in known})

    def public(self) -> dict[str, Any]:
        """What the model sees. Never includes secrets (webhook_token, webhook_secret) or internal poll state."""
        return {
            "parked_id": self.id,
            "status": self.status,
            "wait_kind": self.wait_kind,
            "created_at": self.created_at,
            "origin": {
                "agent": self.origin_agent,
                "session_id": self.origin_session_id,
                "cwd": self.cwd,
                "platform": self.platform,
                "machine": self.origin_machine,
            },
            "label": self.label,
            "user": self.user_id,
            "notify": self.notify,
            "upstream_server": self.upstream_server,
            "handoff": self.handoff,
            "result": self.result,
            "last_error": self.last_error,
            "woken_at": self.woken_at,
            "wake_link": self.wake_link,
            "expires_at": self.expires_at,
        }
