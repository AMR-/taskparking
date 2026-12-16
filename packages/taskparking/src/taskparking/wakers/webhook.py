"""webhook waker: signed POST to a URL from local config (n8n, Cursor Automations, custom)."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from typing import TYPE_CHECKING, Any

from taskparking.config import expand_env, require_secret
from taskparking.wakers.base import WakeContext, Waker
from taskparking.wakers.httppost import post_json

if TYPE_CHECKING:
    from taskparking.stored_targets import StoredDestination


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def verify(secret: str, body: bytes, signature: str | None) -> bool:
    if not isinstance(signature, str) or not re.fullmatch(
        r"sha256=[0-9a-f]{64}", signature
    ):
        return False
    return hmac.compare_digest(sign(secret, body), signature)


class WebhookWaker(Waker):
    name = "webhook"

    def __init__(
        self,
        cfg: dict[str, Any],
        retries: int = 3,
        backoff_s: float = 2.0,
        label: str = "[wakers.webhook]",
        *,
        stored: StoredDestination | None = None,
    ):
        self.cfg = cfg or {}
        self.retries = retries
        self.backoff_s = backoff_s
        self.label = label
        self.stored = stored

    async def fire(self, ctx: WakeContext) -> dict[str, Any]:
        cfg = self.cfg if self.stored else expand_env(self.cfg)
        url = cfg.get("url")
        if not url:
            raise RuntimeError(f"webhook waker: no url configured in {self.label}")
        payload = {
            "event": "taskparking.park.completed",
            "sent_at": time.time(),
            "outcome": ctx.outcome,
            "parked": ctx.parked.public(),
            "prompt": ctx.prompt,
        }
        body = json.dumps(payload, default=str).encode()
        headers = {}
        secret = (
            cfg.get("secret")
            if self.stored
            else require_secret(self.cfg.get("secret"), self.label)
        )
        if secret:
            headers["X-TaskParking-Signature"] = sign(secret, body)
        # Retries connection errors and 408/429/5xx; any other non-2xx raises (park -> wake_failed).
        post = self.stored.post if self.stored else post_json
        res = await post(
            url,
            None,
            headers,
            body=body,
            retries=self.retries,
            backoff_s=self.backoff_s,
        )
        return {"waker": "webhook", "status": res.status, "attempts": res.attempts}
