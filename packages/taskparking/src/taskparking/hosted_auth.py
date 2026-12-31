"""Sign-in for the hosted MCP endpoint, built on FastMCP's auth providers.

[hosted].auth:
  tokens        API tokens from `taskparking token create` (laptops, Copilot Studio "API key" auth)
  oidc          the company's identity provider ([hosted.oidc] provider = azure | oidc | remote)
  tokens+oidc   both: FastMCP MultiAuth with the identity provider as the OAuth server
  none          no MCP sign-in; direct loopback development only, without a public URL

Our own routes (/api/rpc, /relay/*) are outside FastMCP's auth middleware and
accept API tokens only; see hosted.py.

Written for FastMCP 4.x: TokenVerifier/AccessToken, MultiAuth(server=, verifiers=),
AzureProvider / OIDCProxy / RemoteAuthProvider. test_hosted_mcp.py exercises it.
"""

from __future__ import annotations

from enum import Enum
from typing import Any
from urllib.parse import urlsplit

from taskparking.config import Config, HostedConfig, expand_env
from taskparking.identity import TOKEN_PREFIX, AccessDenied, Identity, StoredTokens, identity_from_claims
from taskparking.wakers.httppost import LOCAL_HOSTS, absolute_http_url, https_base_url


class AuthMode(Enum):
    TOKENS = "tokens"
    OIDC = "oidc"
    BOTH = "tokens+oidc"
    NONE = "none"

    @property
    def tokens(self) -> bool:
        return self in (self.TOKENS, self.BOTH)

    @property
    def oidc(self) -> bool:
        return self in (self.OIDC, self.BOTH)


def hosted_auth_mode(hosted: HostedConfig) -> AuthMode:
    raw = hosted.auth
    normalized = "+".join(part.strip() for part in raw.lower().split("+")) if isinstance(raw, str) else ""
    if normalized == "oidc+tokens":
        normalized = "tokens+oidc"
    try:
        mode = AuthMode(normalized)
    except ValueError:
        raise RuntimeError("[hosted].auth must be tokens, oidc, tokens+oidc or none") from None
    if mode is AuthMode.NONE and (hosted.host not in LOCAL_HOSTS or hosted.public_url is not None):
        raise RuntimeError('[hosted].auth = "none" is only allowed with a loopback host and no public_url')
    if hosted.public_url is not None:
        try:
            https_base_url(hosted.public_url)
        except ValueError:
            raise RuntimeError("[hosted].public_url must be an HTTPS origin (HTTP only on loopback)") from None
    if hosted.internal_url is not None:
        try:
            _internal_origin(hosted.internal_url)
        except ValueError:
            raise RuntimeError("[hosted].internal_url must be an HTTP(S) origin with no path") from None
    return mode


def _internal_origin(url: str) -> str:
    parts = absolute_http_url(url)
    parsed = urlsplit(url)
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("internal_url must be an origin")
    return f"{parts.scheme}://{parts.netloc}"


def _fastmcp_auth_base() -> tuple[Any, Any]:
    try:
        from fastmcp.server.auth.auth import AccessToken, TokenVerifier  # type: ignore
    except ImportError:  # pragma: no cover — older/newer layouts
        from fastmcp.server.auth import AccessToken, TokenVerifier  # type: ignore
    return TokenVerifier, AccessToken


def token_claims(ident: Identity) -> dict[str, Any]:
    return {"tp_tenant": ident.tenant, "tp_user": ident.user, "tp_email": ident.email, "tp_name": ident.name,
            "sub": f"{ident.tenant}:{ident.user}"}


def make_token_verifier(tokens: StoredTokens, cfg: Config, required_scopes: list[str]) -> Any:
    TokenVerifier, AccessToken = _fastmcp_auth_base()

    class TaskParkingTokens(TokenVerifier):  # type: ignore[misc, valid-type]
        """API tokens: tp_... strings, stored as hashes."""

        def __init__(self) -> None:
            try:
                super().__init__(base_url=cfg.hosted.public_url)
            except TypeError:  # pragma: no cover — signature differs across versions
                super().__init__()
            self._tokens = tokens

        async def verify_token(self, token: str) -> Any:
            try:
                ident = self._tokens.verify(token)
            except AccessDenied:
                # The outer HTTP guard handles 403; never authenticate if state changed.
                return None
            if ident is None:
                return None
            return AccessToken(token=token, client_id=f"taskparking:{ident.tenant}:{ident.user}", scopes=required_scopes,
                               expires_at=None, claims=token_claims(ident))

    return TaskParkingTokens()


def make_oidc_provider(cfg: Config) -> Any:
    params = expand_env(dict(cfg.hosted.oidc))
    provider = str(params.pop("provider", "azure")).lower()
    base_url = cfg.hosted.public_url
    if not base_url:
        raise RuntimeError("[hosted].public_url is required for oidc sign-in (it is the OAuth redirect base)")
    if provider == "azure":
        from fastmcp.server.auth.providers.azure import AzureProvider  # type: ignore

        return AzureProvider(base_url=base_url, **params)
    if provider == "oidc":
        from fastmcp.server.auth.oidc_proxy import OIDCProxy  # type: ignore

        return OIDCProxy(base_url=base_url, **params)
    if provider == "remote":
        from fastmcp.server.auth import RemoteAuthProvider  # type: ignore
        from fastmcp.server.auth.providers.jwt import JWTVerifier  # type: ignore
        from pydantic import AnyHttpUrl

        servers = params.pop("authorization_servers", None) or [params.get("issuer")]
        verifier = JWTVerifier(**{k: v for k, v in params.items() if k in
                                  ("jwks_uri", "issuer", "audience", "algorithm", "public_key", "required_scopes")})
        return RemoteAuthProvider(token_verifier=verifier, authorization_servers=[AnyHttpUrl(s) for s in servers],
                                  base_url=base_url)
    raise RuntimeError(f"[hosted.oidc].provider must be azure, oidc or remote, not {provider!r}")


def build_auth(cfg: Config, tokens: StoredTokens, mode: AuthMode | None = None) -> Any:
    if mode is None:
        mode = hosted_auth_mode(cfg.hosted)
    if mode is AuthMode.NONE:
        return None
    server = make_oidc_provider(cfg) if mode.oidc else None
    # MultiAuth uses its OAuth provider's scopes at the MCP route for both credential types.
    # A TaskParking API token already grants MCP access in combined mode, independently of OIDC.
    scopes = server.required_scopes if server is not None else []
    verifier = make_token_verifier(tokens, cfg, list(scopes or ())) if mode.tokens else None
    if server is not None and verifier is not None:
        from fastmcp.server.auth import MultiAuth  # type: ignore

        return MultiAuth(server=server, verifiers={"taskparking-tokens": verifier})
    return server or verifier


def mcp_identity(access_token: Any, hosted: HostedConfig, tokens: StoredTokens, mode: AuthMode,
                 *, enroll: bool = False) -> Identity:
    if mode.tokens and access_token.token.startswith(TOKEN_PREFIX):
        verified = tokens.verify(access_token.token, record_use=False)
        if verified is None:
            raise AccessDenied("API token is no longer active")
        return verified
    if not mode.oidc:
        raise AccessDenied("not signed in")
    ident = identity_from_claims(access_token.claims, hosted)
    return tokens.oidc_account(ident, enroll=enroll)
