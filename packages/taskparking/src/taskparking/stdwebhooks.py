"""Standard Webhooks signatures, as the MCP Events extension profiles them (SEP-3415).

Every delivery carries `webhook-id`, `webhook-timestamp` and `webhook-signature`
headers. The signature is `v1,` + base64(HMAC-SHA256(key, f"{id}.{timestamp}." + body)),
where `key` is the base64-decoded part of a `whsec_` secret (24 to 64 bytes). The
header may hold several space-separated signatures (secret rotation); any match is
enough. Receivers refuse deliveries more than 5 minutes old.

Stdlib only, so the receiver works without FastMCP installed. The same scheme is in
fastmcp_events.webhooks; tests/test_stdwebhooks.py checks the two agree.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Iterable, Mapping
from typing import Any

SECRET_PREFIX = "whsec_"
SUBSCRIPTION_ID_HEADER = "X-MCP-Subscription-Id"
TOLERANCE_S = 300


class WebhookVerificationError(ValueError):
    """Missing headers, a stale timestamp, or no matching signature."""


def new_secret() -> str:
    """`whsec_` + base64 of 32 random bytes."""
    return SECRET_PREFIX + base64.b64encode(secrets.token_bytes(32)).decode()


def new_message_id(kind: str | None = None) -> str:
    """A `webhook-id`: letters, digits, `_` and `-` only. Control envelopes use msg_<type>_<random>."""
    return f"msg_{kind}_{secrets.token_hex(12)}" if kind else f"msg_{secrets.token_hex(16)}"


def secret_key(secret: str) -> bytes:
    if not isinstance(secret, str) or not secret.startswith(SECRET_PREFIX):
        raise ValueError("a webhook secret starts with whsec_")
    try:
        key = base64.b64decode(secret[len(SECRET_PREFIX):], validate=True)
    except binascii.Error:
        raise ValueError("a webhook secret is whsec_ followed by base64") from None
    if not 24 <= len(key) <= 64:
        raise ValueError("a webhook secret encodes 24 to 64 bytes")
    return key


def is_valid_secret(secret: Any) -> bool:
    try:
        secret_key(secret)
    except ValueError:
        return False
    return True


def sign(secret: str, message_id: str, timestamp: int, body: bytes) -> str:
    digest = hmac.new(secret_key(secret), f"{message_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def signed_headers(secret: str, message_id: str, body: bytes, subscription_id: str | None = None,
                   timestamp: int | None = None) -> dict[str, str]:
    ts = int(time.time()) if timestamp is None else int(timestamp)
    headers = {
        "Content-Type": "application/json",
        "webhook-id": message_id,
        "webhook-timestamp": str(ts),
        "webhook-signature": sign(secret, message_id, ts, body),
    }
    if subscription_id:
        headers[SUBSCRIPTION_ID_HEADER] = subscription_id
    return headers


def is_signed(headers: Mapping[str, str]) -> bool:
    return any(k.lower() == "webhook-signature" for k in headers)


def verify(secrets_: str | Iterable[str], headers: Mapping[str, str], body: bytes,
           tolerance: int = TOLERANCE_S, now: float | None = None) -> Any:
    """Check signature and age on the raw body; return the parsed JSON body."""
    lowered = {k.lower(): v for k, v in headers.items()}
    message_id = lowered.get("webhook-id")
    timestamp = lowered.get("webhook-timestamp")
    signatures = lowered.get("webhook-signature")
    if not (message_id and timestamp and signatures):
        raise WebhookVerificationError("missing Standard Webhooks headers")
    try:
        sent = int(timestamp)
    except ValueError:
        raise WebhookVerificationError("invalid webhook-timestamp") from None
    if abs(int(time.time() if now is None else now) - sent) > tolerance:
        raise WebhookVerificationError("delivery timestamp is outside the tolerance")
    offered = [s.encode() for s in signatures.split()]
    candidates = [secrets_] if isinstance(secrets_, str) else list(secrets_)
    for secret in candidates:
        try:
            expected = sign(secret, message_id, sent, body).encode()
        except ValueError:
            continue
        if any(hmac.compare_digest(expected, given) for given in offered):
            try:
                return json.loads(body) if body else None
            except ValueError:
                raise WebhookVerificationError("body is not JSON") from None
    raise WebhookVerificationError("no signature matches")
