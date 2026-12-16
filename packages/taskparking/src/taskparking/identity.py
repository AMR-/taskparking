"""Who is calling: identities, API tokens, and mapping sign-in claims to an identity.

Every park belongs to (tenant, user). Locally that is ("local", "local") and
the socket owner sees everything. Hosted, a caller is identified either by an
API token (made with `taskparking token create`) or by a sign-in token from
the company's identity provider (OIDC: Entra ID, Okta, Auth0, ...). Tools
only ever see and change parks of the caller's own (tenant, user).

API tokens are stored hashed (SHA-256 of a 256-bit random secret).
The plaintext is shown once.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from taskparking.models import LOCAL_TENANT, LOCAL_USER

if TYPE_CHECKING:
    from taskparking.store import Store

# Tenant ids become folder names (tenants/<tenant>/), so keep them path-safe.
TENANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
USER_MAX = 256
TOKEN_PREFIX = "tp_"


class IdentityError(ValueError):
    """A sign-in token was valid but doesn't map to an allowed identity."""


class AccessDenied(IdentityError):
    """A known credential or account is not permitted to sign in."""


@dataclass(frozen=True)
class Identity:
    tenant: str
    user: str
    email: str | None = None
    name: str | None = None
    source: str = "local"  # local | token | oidc | anonymous
    token_id: str | None = None  # internal; never included in public identity

    @property
    def is_local(self) -> bool:
        return self.source == "local"

    def public(self) -> dict[str, Any]:
        return {"tenant": self.tenant, "user": self.user, "email": self.email, "name": self.name, "source": self.source}


LOCAL = Identity(LOCAL_TENANT, LOCAL_USER, source="local")


def check_tenant(tenant: str) -> str:
    tenant = str(tenant)
    if not TENANT_RE.fullmatch(tenant):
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
    if not _safe_claim(user, USER_MAX):
        raise IdentityError("invalid user id")
    return user


def _safe_claim(value: Any, limit: int) -> bool:
    return (isinstance(value, str) and 0 < len(value) <= limit
            and not any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value))


# -- API tokens --------------------------------------------------------------------


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class StoredTokens:
    """Hosted API-token service; the legacy file is only an import source."""

    def __init__(self, store: Store, now=time.time):
        self.store = store
        self.now = now

    def import_legacy(self, path: Path) -> None:
        migration = "tokens.json-v1"
        if self.store.migration_done(migration) or not path.is_file():
            return
        records = [TokenRecord(**row) for row in json.loads(path.read_text() or "[]")]
        with self.store.transaction():
            if not self.store.claim_migration(migration):
                return
            for record in records:
                # Preserve the old token ID, hash, and display name.
                self.store.create_user(record.tenant, record.user, record.email, record.created_at)
                self._insert(record, legacy=True)

    def _insert(self, rec: TokenRecord, *, legacy: bool = False) -> None:
        self.store.add_api_token(
            {"id": rec.id, "tenant": rec.tenant, "user_id": rec.user, "token_hash": rec.hash,
             "label": rec.label, "name": rec.name, "created_at": rec.created_at}, legacy=legacy,
        )

    def issue(self, tenant: str, user: str, *, name: str | None = None,
              label: str | None = None) -> tuple[str, TokenRecord]:
        """Issue for an existing account inside the caller's owner transaction."""
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        rec = TokenRecord("T-" + secrets.token_hex(16), _hash(token), tenant, user, name=name,
                          label=label, created_at=self.now())
        self._insert(rec)
        return token, rec

    def create(self, tenant: str, user: str, email: str | None = None, name: str | None = None,
               label: str | None = None) -> tuple[str, TokenRecord]:
        tenant, user = check_remote_tenant(tenant), check_user(user)
        with self.store.transaction():
            self.store.lock_owner(tenant, user)
            self.store.create_user(tenant, user, email, self.now())
            if email is not None:
                self.store.update_user(tenant, user, email=email)
            return self.issue(tenant, user, name=name, label=label)

    def list(self) -> list[dict[str, Any]]:
        return [{**{k: v for k, v in row.items() if k != "user_id"}, "user": row["user_id"]}
                for row in self.store.list_api_tokens()]

    def revoke(self, token_id: str) -> bool:
        return self.store.revoke_api_token(token_id, self.now())

    def oidc_account(self, ident: Identity, *, enroll: bool) -> Identity:
        owner = ident.tenant, ident.user
        account = self.store.get_user(*owner)
        if account is None and enroll:
            with self.store.transaction():
                self.store.lock_owner(*owner)
                self.store.create_user(*owner, ident.email, self.now())
                account = self.store.get_user(*owner)
        if account is None:
            raise AccessDenied("user account is no longer active")
        if account["status"] == "suspended":
            raise AccessDenied("user is suspended")
        return ident

    def verify(self, token: str | None, *, record_use: bool = True) -> Identity | None:
        if not token or not token.startswith(TOKEN_PREFIX):
            return None
        row = self.store.api_token_by_hash(_hash(token))
        if row is None:
            return None
        if row["revoked_at"] is not None:
            raise AccessDenied("API token has been revoked")
        if row["status"] == "suspended":
            raise AccessDenied("user is suspended")
        if record_use:
            now = self.now()
            if row["last_used_at"] is None or row["last_used_at"] <= now - 60:
                self.store.touch_api_token(row["id"], now)
        return Identity(row["tenant"], row["user_id"], email=row["email"], name=row["name"], source="token",
                        token_id=row["id"])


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


def bearer(header_value: str | None) -> str | None:
    if not header_value:
        return None
    scheme, _, value = header_value.partition(" ")
    return value.strip() if scheme.lower() == "bearer" and value.strip() else None


# -- sign-in claims ------------------------------------------------------------------

def identity_from_claims(claims: dict[str, Any], hosted: Any) -> Identity:
    """Map verified OIDC claims. API token identity comes exclusively from the token store."""
    claims = claims or {}
    tenant = claims.get(hosted.tenant_claim)
    if tenant is None:
        tenant = hosted.default_tenant
    if not isinstance(tenant, str):
        raise IdentityError("invalid tenant claim")
    tenant = check_remote_tenant(tenant)
    if hosted.allowed_tenants and tenant not in hosted.allowed_tenants:
        raise IdentityError(f"tenant {tenant!r} is not allowed on this TaskParking ([hosted].allowed_tenants)")
    user = claims.get(hosted.user_claim)
    if user is None:
        user = claims.get("sub")
    if not _safe_claim(user, USER_MAX):
        raise IdentityError(f"sign-in token needs a valid {hosted.user_claim!r} or 'sub' claim")
    email = next((v for k in (hosted.email_claim, "email", "upn") if _safe_claim(v := claims.get(k), 320)), None)
    name = claims.get(hosted.name_claim)
    return Identity(tenant, check_user(user), email=email, name=name if _safe_claim(name, 256) else None, source="oidc")
