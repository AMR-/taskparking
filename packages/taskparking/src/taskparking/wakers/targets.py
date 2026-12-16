"""Named wake targets: start a cloud agent run when a park finishes.

Defined in [targets.<name>] (main config, shared) or tenants/<t>/wakers.toml
(per company). A park uses one by name: park(..., waker="<name>").

  type = "power_automate"   POST to a Power Automate flow ("When an HTTP request is
                            received"). The flow runs the Copilot Studio agent with the
                            message (Microsoft Copilot Studio connector, "Execute Agent").
      url = "${SALES_FLOW_URL}"

  type = "chatgpt"          Trigger a ChatGPT workspace agent run through its API channel.
      trigger_id = "agtch_..."             the API channel's trigger id
      token = "${CHATGPT_AGENT_TOKEN}"     a Workspace Agent access token
      conversation = "park"                "park" (default): one ChatGPT conversation per park,
                                           so re-wakes after an answer continue it; "none"

  type = "webhook"          Signed POST (same body as the webhook waker).
      url = "https://..."
      secret = "${...}"

Request shapes follow the vendors' docs as of 2026-12 (ChatGPT Workspace Agents API:
POST /v1/workspace_agents/{agtch_id}/trigger, {"input", "conversation_key"}, Idempotency-Key,
202 {"conversation_url"}; Power Automate HTTP trigger -> Copilot Studio "Execute Agent").

The message every target receives is the wake prompt: the park id, the outcome,
the start of the handoff note, an UNTRUSTED preview of the result, and the
instruction to call TaskParking's `resume` tool.
"""

from __future__ import annotations

import time
from typing import Any

from taskparking.config import expand_env, require_secret
from taskparking.stored_targets import CHATGPT_API, TRIGGER, StoredDestination
from taskparking.wakers.base import WakeContext, Waker
from taskparking.wakers.httppost import PostError, https_base_url, post_json
from taskparking.wakers.webhook import WebhookWaker

TARGET_TYPES = {"power_automate", "chatgpt", "webhook"}
PLATFORM_OF = {"power_automate": "copilot", "chatgpt": "chatgpt", "webhook": "webhook"}


def validate_target(name: str, spec: dict[str, Any]) -> None:
    t = spec.get("type")
    if t not in TARGET_TYPES:
        raise ValueError(f"[targets.{name}].type must be one of {sorted(TARGET_TYPES)}, not {t!r}")
    need = {"power_automate": ("url",), "chatgpt": ("trigger_id", "token"), "webhook": ("url",)}[t]
    missing = [k for k in need if not spec.get(k)]
    if missing:
        raise ValueError(f"[targets.{name}] ({t}) needs {missing}")


def platform_of(spec: dict[str, Any]) -> str:
    return str(spec.get("platform") or PLATFORM_OF.get(spec.get("type", ""), "unknown"))


class TargetWaker(Waker):
    def __init__(self, name: str, spec: dict[str, Any], retries: int = 3, backoff_s: float = 2.0):
        if not isinstance(spec.get("_stored"), StoredDestination):
            validate_target(name, spec)
        self.name = name
        self.spec = spec
        self.retries = retries
        self.backoff_s = backoff_s

    async def fire(self, ctx: WakeContext) -> dict[str, Any]:
        stored = self.spec.get("_stored")
        if isinstance(stored, StoredDestination):
            spec = {**stored.spec(), "type": self.spec["type"]}
            if spec["type"] == "chatgpt":
                spec["token"] = spec.pop("secret")
            return await self._fire(ctx, spec, stored)
        return await self._fire(ctx, self.spec, None)

    async def _fire(self, ctx: WakeContext, spec: dict[str, Any], stored: StoredDestination | None) -> dict[str, Any]:
        t = spec["type"]
        if t == "webhook":
            rep = await WebhookWaker(spec, self.retries, self.backoff_s, f"[targets.{self.name}]",
                                     stored=stored).fire(ctx)
            return {**rep, "target": self.name}
        if t == "power_automate":
            return await self._power_automate(ctx, spec, stored)
        return await self._chatgpt(ctx, spec, stored)

    async def _power_automate(self, ctx: WakeContext, spec: dict, stored: StoredDestination | None) -> dict[str, Any]:
        p = ctx.parked
        url = spec["url"] if stored else expand_env(spec["url"])
        if not url:
            raise RuntimeError(f"[targets.{self.name}].url expands to empty")
        payload = {
            "event": "taskparking.wake",
            "park_id": p.id,
            "outcome": ctx.outcome,
            "label": p.label or "",
            "message": ctx.prompt,
            "user": p.user_id,
            "email": p.user_email or "",
            "tenant": p.tenant,
            "sent_at": time.time(),
        }
        post = stored.post if stored else post_json
        res = await post(url, payload, retries=self.retries, backoff_s=self.backoff_s)
        report: dict[str, Any] = {"waker": "power_automate", "target": self.name, "status": res.status,
                                  "attempts": res.attempts}
        if isinstance(res.body, dict):
            conv = res.body.get("conversationId") or res.body.get("ConversationId") or res.body.get("conversation_id")
            if conv:
                report["conversation_id"] = str(conv)[:200]
            link = res.body.get("conversation_url")
            if isinstance(link, str) and link.startswith("https://"):
                report["wake_link"] = link
        return report

    async def _chatgpt(self, ctx: WakeContext, spec: dict, stored: StoredDestination | None) -> dict[str, Any]:
        p = ctx.parked
        token = spec["token"] if stored else require_secret(spec["token"], f"[targets.{self.name}].token")
        if not token or not token.isascii() or any(not 33 <= ord(c) <= 126 for c in token):
            raise PostError(f"[targets.{self.name}].token must be a non-empty bearer token without whitespace")
        trigger = str(spec["trigger_id"] if stored else expand_env(spec["trigger_id"]))
        if not TRIGGER.fullmatch(trigger):
            raise RuntimeError(f"[targets.{self.name}].trigger_id {trigger!r} doesn't look like agtch_...")
        try:
            base = https_base_url(spec.get("api_base") or CHATGPT_API, allow_path=True)
        except ValueError:
            raise PostError(f"[targets.{self.name}].api_base must be HTTPS without userinfo, query or fragment "
                            "(HTTP only on loopback)") from None
        body: dict[str, Any] = {"input": ctx.prompt}
        if spec.get("conversation", "park") == "park":
            body["conversation_key"] = f"taskparking-{p.id}"
        headers = {
            "Authorization": f"Bearer {token}",
            # Keep the original key on retries of a pre-migration park.
            "Idempotency-Key": f"taskparking-{p.id}-{p.wake_event or ctx.outcome}",
        }
        post = stored.post if stored else post_json
        res = await post(f"{base}/v1/workspace_agents/{trigger}/trigger", body, headers,
                         retries=self.retries, backoff_s=self.backoff_s)
        report: dict[str, Any] = {"waker": "chatgpt", "target": self.name, "status": res.status,
                                  "attempts": res.attempts}
        if isinstance(res.body, dict):
            link = res.body.get("conversation_url")
            if isinstance(link, str) and link.startswith("https://"):
                report["wake_link"] = link
            if res.body.get("agent_trigger_run_id"):
                report["run_id"] = str(res.body["agent_trigger_run_id"])[:100]
        return report
