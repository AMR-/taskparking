"""Sign-in for the hosted MCP endpoint, built on FastMCP's auth providers.

[hosted].auth:
  tokens        API tokens from `taskparking token create` (laptops, Copilot Studio "API key" auth)
  oidc          the company's identity provider ([hosted.oidc] provider = azure | oidc | remote)
  tokens+oidc   both: FastMCP MultiAuth with the identity provider as the OAuth server
  none          no sign-in; refused unless bound to 127.0.0.1 (local testing only)

Our own routes (/api/rpc, /relay/*) are outside FastMCP's auth middleware and
accept API tokens only; see hosted.py.

VERIFY against the FastMCP version you install (written for FastMCP 4.x docs,
2026-12): import paths of TokenVerifier/AccessToken, TokenVerifier.__init__
arguments, MultiAuth(server=, verifiers=), AzureProvider / OIDCProxy /
RemoteAuthProvider arguments. docs/HOSTED.md "First run" walks through it.
"""

from __future__ import annotations

from typing import Any

from taskparking.config import Config, expand_env
from taskparking.identity import Identity, TokenStore


def _fastmcp_auth_base() -> tuple[Any, Any]:
    try:
        from fastmcp.server.auth.auth import AccessToken, TokenVerifier  # type: ignore
    except ImportError:  # pragma: no cover — older/newer layouts
        from fastmcp.server.auth import AccessToken, TokenVerifier  # type: ignore
    return TokenVerifier, AccessToken


def token_claims(ident: Identity) -> dict[str, Any]:
    return {"tp_tenant": ident.tenant, "tp_user": ident.user, "tp_email": ident.email, "tp_name": ident.name,
            "sub": f"{ident.tenant}:{ident.user}"}


def make_token_verifier(tokens: TokenStore, cfg: Config) -> Any:
    TokenVerifier, AccessToken = _fastmcp_auth_base()

    class TaskParkingTokens(TokenVerifier):  # type: ignore[misc, valid-type]
        """API tokens: tp_... strings, stored hashed in tokens.json."""

        def __init__(self) -> None:
            try:
                super().__init__(base_url=cfg.hosted.public_url)
            except TypeError:  # pragma: no cover — signature differs across versions
                super().__init__()
            self._tokens = tokens

        async def verify_token(self, token: str) -> Any:
            ident = self._tokens.verify(token)
            if ident is None:
                return None
            return AccessToken(token=token, client_id=f"taskparking:{ident.tenant}:{ident.user}", scopes=[],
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


def build_auth(cfg: Config, tokens: TokenStore) -> Any:
    mode = cfg.hosted.auth.replace(" ", "").lower()
    if mode == "none":
        return None
    parts = set(mode.split("+"))
    if not parts <= {"tokens", "oidc"}:
        raise RuntimeError(f"[hosted].auth must be tokens, oidc, tokens+oidc or none, not {cfg.hosted.auth!r}")
    verifier = make_token_verifier(tokens, cfg) if "tokens" in parts else None
    server = make_oidc_provider(cfg) if "oidc" in parts else None
    if server is not None and verifier is not None:
        from fastmcp.server.auth import MultiAuth  # type: ignore

        return MultiAuth(server=server, verifiers={"taskparking-tokens": verifier})
    return server or verifier
