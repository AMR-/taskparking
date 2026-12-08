"""Who is calling: identities, API tokens, and mapping sign-in claims to an identity.

Every park belongs to (tenant, user). Locally that is ("local", "local") and
the socket owner sees everything. Hosted, a caller is identified either by an
API token (made with `taskparking token create`) or by a sign-in token from
the company's identity provider (OIDC: Entra ID, Okta, Auth0, ...). Tools
only ever see and change parks of the caller's own (tenant, user).

API tokens are stored hashed (SHA-256 of a 256-bit random secret) in
~/.taskparking/tokens.json, mode 600. The plaintext is shown once.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from taskparking.models import LOCAL_TENANT, LOCAL_USER

# Tenant ids become folder names (tenants/<tenant>/), so keep them path-safe.
TENANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
USER_MAX = 256
TOKEN_PREFIX = "tp_"


class IdentityError(ValueError):
    """A sign-in token was valid but doesn't map to an allowed identity."""


@dataclass(frozen=True)
class Identity:
    tenant: str
    user: str
    email: str | None = None
    name: str | None = None
    source: str = "local"  # local | token | oidc | anonymous

    @property
    def is_local(self) -> bool:
        return self.source == "local"

    def public(self) -> dict[str, Any]:
        return {"tenant": self.tenant, "user": self.user, "email": self.email, "name": self.name, "source": self.source}


LOCAL = Identity(LOCAL_TENANT, LOCAL_USER, source="local")


def check_tenant(tenant: str) -> str:
    tenant = str(tenant)
    if not TENANT_RE.match(tenant):
        raise IdentityError(f"invalid tenant id {tenant!r}: letters, digits, . _ - only (max 64)")
    return tenant


def check_remote_tenant(tenant: str) -> str:
    """Tenants of signed-in callers. "local" is reserved for the machine owner's socket."""
    tenant = check_tenant(tenant)
    if tenant == LOCAL_TENANT:
        raise IdentityError(f"tenant id {LOCAL_TENANT!r} is reserved for local parks")
    return tenant


def check_user(user: str) -> str:
    user = str(user).strip()
    if not user or len(user) > USER_MAX or any(ord(c) < 32 for c in user):
        raise IdentityError("invalid user id")
    return user


# -- API tokens --------------------------------------------------------------------


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class TokenRecord:
    id: str
    hash: str
    tenant: str
    user: str
    email: str | None = None
    name: str | None = None
    label: str | None = None
    created_at: float = field(default_factory=time.time)


class TokenStore:
    """API tokens file. Reads it on every verify (it's small), so `token revoke` takes effect
    without restarting the daemon."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def _load(self) -> list[TokenRecord]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text() or "[]")
        return [TokenRecord(**d) for d in data]

    def _save(self, records: list[TokenRecord]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump([asdict(r) for r in records], f, indent=2)
        os.replace(tmp, self.path)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def create(self, tenant: str, user: str, email: str | None = None, name: str | None = None,
               label: str | None = None) -> tuple[str, TokenRecord]:
        """Returns (plaintext token, record). The plaintext is not stored."""
        rec = TokenRecord(id="T-" + secrets.token_hex(4), hash="", tenant=check_remote_tenant(tenant), user=check_user(user),
                          email=email, name=name, label=label)
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        rec.hash = _hash(token)
        records = self._load()
        records.append(rec)
        self._save(records)
        return token, rec

    def list(self) -> list[dict[str, Any]]:
        return [{k: v for k, v in asdict(r).items() if k != "hash"} for r in self._load()]

    def revoke(self, token_id: str) -> bool:
        records = self._load()
        keep = [r for r in records if r.id != token_id]
        if len(keep) == len(records):
            return False
        self._save(keep)
        return True

    def verify(self, token: str | None) -> Identity | None:
        if not token or not token.startswith(TOKEN_PREFIX):
            return None
        h = _hash(token)
        for r in self._load():
            if hmac.compare_digest(r.hash, h):
                return Identity(r.tenant, r.user, email=r.email, name=r.name, source="token")
        return None


def bearer(header_value: str | None) -> str | None:
    if not header_value:
        return None
    scheme, _, value = header_value.partition(" ")
    return value.strip() if scheme.lower() == "bearer" and value.strip() else None


# -- sign-in claims ------------------------------------------------------------------

# Claims our own token verifier puts on its AccessToken (see hosted_auth.py)
TP_CLAIMS = ("tp_tenant", "tp_user", "tp_email", "tp_name")


def identity_from_claims(claims: dict[str, Any], hosted: Any) -> Identity:
    """Map an authenticated token's claims to an Identity.

    API tokens carry tp_* claims. Identity-provider tokens are mapped with [hosted]
    tenant_claim / user_claim / email_claim / name_claim (Entra defaults: tid, oid,
    preferred_username, name)."""
    claims = dict(claims or {})
    if "tp_tenant" in claims and "tp_user" in claims:
        return Identity(check_remote_tenant(claims["tp_tenant"]), check_user(claims["tp_user"]),
                        email=claims.get("tp_email"), name=claims.get("tp_name"), source="token")
    tenant = claims.get(hosted.tenant_claim) or hosted.default_tenant
    user = claims.get(hosted.user_claim) or claims.get("sub")
    if not user:
        raise IdentityError(f"sign-in token has no {hosted.user_claim!r} or 'sub' claim")
    tenant = check_remote_tenant(tenant)
    if hosted.allowed_tenants and tenant not in hosted.allowed_tenants:
        raise IdentityError(f"tenant {tenant!r} is not allowed on this TaskParking ([hosted].allowed_tenants)")
    email = claims.get(hosted.email_claim) or claims.get("email") or claims.get("upn")
    return Identity(tenant, check_user(user), email=email, name=claims.get(hosted.name_claim), source="oidc")
