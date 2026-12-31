"""Config file, paths, and upstream server specs.

Paths (override root with TASKPARKING_HOME):
  ~/.taskparking/config.toml   user config (optional)
  ~/.taskparking/parked.sqlite store
  ~/.taskparking/daemon.sock   front<->daemon socket (Windows: daemon.port file + TCP)
  ~/.taskparking/daemon.lock   pidfile/lock
  ~/.taskparking/daemon.log
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from taskparking.models import DEFAULT_NOTIFY_ON, NOTIFY_EVENTS

# ${NAME} (TaskParking, Claude Code) and {env:NAME} (OpenCode)
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\{env:([A-Za-z_][A-Za-z0-9_]*)\}")


def home() -> Path:
    return Path(os.environ.get("TASKPARKING_HOME", Path.home() / ".taskparking")).expanduser()


def config_path() -> Path:
    return Path(os.environ.get("TASKPARKING_CONFIG", home() / "config.toml")).expanduser()


class ConfigError(ValueError):
    """A configuration value has the wrong type or shape."""


class MissingSecret(RuntimeError):
    """A configured ${VAR} secret expanded to empty. Fail closed rather than run unsigned."""


def require_secret(configured: str | None, what: str, env: dict[str, str] | None = None) -> str | None:
    """None if not configured; the expanded value if configured; raises if configured but empty."""
    if not configured:
        return None
    value = expand_env(configured, env)
    if not value:
        raise MissingSecret(f"{what}: secret is configured as {configured!r} but expands to empty in the daemon's environment")
    return value


def expand_env(value: Any, env: dict[str, str] | None = None) -> Any:
    """Expand ${VAR} and {env:VAR}; unset variables expand to empty strings."""
    env = os.environ if env is None else env

    def one(s: str) -> str:
        return _VAR.sub(lambda m: env.get(m.group(1) or m.group(2), ""), s)

    if isinstance(value, str):
        return one(value)
    if isinstance(value, list):
        return [expand_env(v, env) for v in value]
    if isinstance(value, dict):
        return {k: expand_env(v, env) for k, v in value.items()}
    return value


def _table(value: Any, key: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(f"{key} must be a table")
    return value


def _string(value: Any, key: str, *, nonblank: bool = False) -> str:
    if not isinstance(value, str) or (nonblank and not value.strip()):
        raise ConfigError(f"{key} must be a {'non-empty ' if nonblank else ''}string")
    return value


def _string_list(value: Any, key: str, *, nonblank: bool = False) -> list[str]:
    if not isinstance(value, list):
        raise ConfigError(f"{key} must be an array of strings")
    return [_string(item, f"{key}[{i}]", nonblank=nonblank) for i, item in enumerate(value)]


def _string_map(value: Any, key: str) -> dict[str, str]:
    if not isinstance(value, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        raise ConfigError(f"{key} must be a table of string values")
    return dict(value)


def _http_url(value: Any, key: str) -> str:
    url = _string(value, key, nonblank=True)
    if _VAR.search(url):
        return url  # The template can supply any part of the URL, including its scheme and host.
    try:
        parts = urlsplit(url)
        _ = parts.port  # Accessing the port also checks its syntax and range.
    except ValueError:
        raise ConfigError(f"{key} must be an absolute HTTP(S) URL") from None
    if parts.scheme not in {"http", "https"} or not parts.hostname or any(c.isspace() or ord(c) < 32 for c in url):
        raise ConfigError(f"{key} must be an absolute HTTP(S) URL")
    return url


@dataclass
class UpstreamSpec:
    """How to reach one upstream MCP server. Secrets stay as ${VAR} references
    until the moment of connection."""

    name: str
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    spawn: str = "auto"  # auto | never
    source: str = "config"  # config | claude_code | codex | opencode | project_mcp_json | in_memory

    @property
    def is_http(self) -> bool:
        return bool(self.url)

    @classmethod
    def from_config(cls, name: str, value: Any, *, source: str, key: str) -> UpstreamSpec:
        """Validate one normalized entry without expanding or exposing its settings."""
        spec = _table(value, key)
        url = _http_url(spec["url"], f"{key}.url") if spec.get("url") is not None else None
        command = _string(spec["command"], f"{key}.command", nonblank=True) if spec.get("command") is not None else None
        if url is None and command is None:
            raise ConfigError(f"{key} needs a url or command")
        cwd = _string(spec["cwd"], f"{key}.cwd") if spec.get("cwd") is not None else None
        spawn = _string(spec.get("spawn", "auto"), f"{key}.spawn")
        if spawn not in {"auto", "never"}:
            raise ConfigError(f"{key}.spawn must be auto or never")
        return cls(
            name=name, url=url, command=command, cwd=cwd, spawn=spawn, source=source,
            args=_string_list(spec.get("args", []), f"{key}.args"),
            env=_string_map(spec.get("env", {}), f"{key}.env"),
            headers=_string_map(spec.get("headers", {}), f"{key}.headers"),
        )

    def redacted(self) -> dict[str, str]:
        """Only routing metadata is safe to show a model, regardless of credential format."""
        return {"name": self.name, "kind": "http" if self.is_http else "stdio", "source": self.source}


@dataclass
class DaemonConfig:
    tick_seconds: float = 2.0
    idle_upstream_seconds: float = 120.0
    default_expiry_hours: float = 168.0
    auto_start: bool = True
    max_wait_seconds: int = 45


@dataclass
class DiscoveryConfig:
    claude_code: bool = True
    codex: bool = True
    opencode: bool = True
    project_mcp_json: bool = True


@dataclass
class WakerConfig:
    default: str = "notify"
    command: dict[str, Any] = field(default_factory=dict)
    webhook: dict[str, Any] = field(default_factory=dict)
    # How often (and how far apart) an HTTP waker retries a failed delivery before the park
    # goes to wake_failed.
    retries: int = 3
    retry_backoff_s: float = 2.0


@dataclass
class NotifyConfig:
    """[notify]: who hears about parks, and when. Contacts live in a separate YAML file.

    contacts_file: path to contacts.yaml (relative paths are relative to the config file).
                   Without one, the built-in contacts are `me` (desktop toast locally; the
                   signed-in user when hosted) and `log` (log only).
    default:       contact ids notified when a park doesn't name its own.
    on:            events that notify: done failed expired input_required wake_failed blocked_auth cancelled
    routes:        how to deliver methods TaskParking doesn't send itself (email, teams, sms, ...):
                   [notify.routes.email] mcp = {server, tool, args} | webhook = "https://..."
    webhook_secret: signs `webhook` contacts and webhook routes (X-TaskParking-Signature).
    """

    contacts_file: str | None = None
    default: list[str] = field(default_factory=lambda: ["me"])
    on: list[str] = field(default_factory=lambda: list(DEFAULT_NOTIFY_ON))
    routes: dict[str, dict[str, Any]] = field(default_factory=dict)
    webhook_secret: str | None = None


def _load_notify(raw: Any) -> NotifyConfig:
    base = "[notify]"
    notify = _table(raw, base)
    cfg = _dc(NotifyConfig, notify)
    for field_name in ("contacts_file", "webhook_secret"):
        if field_name in notify:
            _string(notify[field_name], f"{base}.{field_name}")
    cfg.default = _string_list(cfg.default, f"{base}.default", nonblank=True)
    cfg.on = [event.lower() for event in _string_list(cfg.on, f"{base}.on")]
    for i, event in enumerate(cfg.on):
        if event not in NOTIFY_EVENTS:
            raise ConfigError(f"{base}.on[{i}] must be one of {', '.join(sorted(NOTIFY_EVENTS))}")
    for method, value in _table(cfg.routes, f"{base}.routes").items():
        key = f"[notify.routes.{method}]"
        route = _table(value, key)
        if ("mcp" in route) == ("webhook" in route):
            raise ConfigError(f"{key} needs exactly one of mcp or webhook")
        if "secret" in route:
            _string(route["secret"], f"{key}.secret")
        if "webhook" in route:
            _http_url(route["webhook"], f"{key}.webhook")
        else:
            mcp = _table(route["mcp"], f"{key}.mcp")
            for field_name in ("server", "tool"):
                _string(mcp.get(field_name), f"{key}.mcp.{field_name}", nonblank=True)
            if "args" in mcp:
                _table(mcp["args"], f"{key}.mcp.args")
    return cfg


@dataclass
class StoreConfig:
    """[store]: sqlite (default, ~/.taskparking/parked.sqlite) or postgres (dsn, supports ${VAR})."""

    backend: str = "sqlite"
    dsn: str | None = None
    retention_days: int = 0

    def __post_init__(self) -> None:
        if type(self.retention_days) is not int or self.retention_days < 0:
            raise ValueError("[store].retention_days must be a non-negative integer")


@dataclass
class HostedTargetsConfig:
    allowed_hosts: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class HostedAdminConfig:
    enabled: bool = False
    token_hash: str | None = None
    allow_from: list[str] = field(default_factory=lambda: ["127.0.0.1/32", "::1/128"])


@dataclass
class HostedConfig:
    """[hosted]: serve TaskParking over HTTPS to cloud agents (Copilot Studio, ChatGPT) and to
    laptops (remote front, relay). Runs inside the daemon. Put TLS in front (Caddy, nginx, a
    platform load balancer); bind 127.0.0.1 behind it.

    auth:        "tokens" (API tokens from `taskparking token create`), "oidc" (company sign-in),
                 "tokens+oidc" (both; recommended), or "none" (only allowed on 127.0.0.1, for tests).
    oidc:        [hosted.oidc] provider = "azure" | "oidc" | "remote", plus that provider's settings.
    claims:      which token claims name the company (tenant), the user, and their email.
    allowed_tenants: tenant ids allowed to sign in (empty = any tenant the identity provider admits;
                 set this when an Entra app is multi-tenant).
    """

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8000
    public_url: str | None = None          # https://tp.example.com  (no path)
    internal_url: str | None = None        # http://taskparking:8787 for a server on the same private network
    mcp_path: str = "/mcp"
    auth: str = "tokens+oidc"
    oidc: dict[str, Any] = field(default_factory=dict)
    tenant_claim: str = "tid"
    user_claim: str = "oid"
    email_claim: str = "preferred_username"
    name_claim: str = "name"
    default_tenant: str = "default"        # for tokens without a tenant claim (single-company installs)
    allowed_tenants: list[str] = field(default_factory=list)
    tenants_dir: str | None = None         # default ~/.taskparking/tenants
    stateless_http: bool = True
    # Upstream servers signed-in callers may make the daemon poll (ticket parks) or call (`call`).
    # The daemon uses its own credentials for them, so the default is none: hosted callers
    # park on webhooks (the service pushes to webhook_url) or timers.
    ticket_upstreams: list[str] = field(default_factory=list)
    max_open_parks_per_user: int = 500
    max_park_hours: int | None = None
    max_wake_targets: int | None = None
    relay_job_timeout_hours: float = 24.0
    relay_lease_seconds: float = 120.0
    max_body_bytes: int = 1_000_000
    targets: HostedTargetsConfig = field(default_factory=HostedTargetsConfig)
    admin: HostedAdminConfig = field(default_factory=HostedAdminConfig)
    # How often the relay's event stream (MCP Events, taskparking.relay_job) checks for new jobs.
    relay_event_poll_ms: int = 5_000

    def __post_init__(self) -> None:
        for field_name, minimum in (("max_park_hours", 1), ("max_wake_targets", 0)):
            value = getattr(self, field_name)
            if value is not None and (type(value) is not int or not minimum <= value <= 2**31 - 1):
                raise ValueError(f"[hosted].{field_name} must be an integer from {minimum} to {2**31 - 1}")


@dataclass
class RemoteConfig:
    """[remote]: make this machine's TaskParking front forward to a hosted instance instead of
    the local daemon. Parks then live on the hosted instance (one list across Copilot, ChatGPT
    and laptop agents); run `taskparking relay` here so command wakes and desktop toasts reach
    this machine."""

    url: str | None = None                 # https://tp.example.com
    token: str | None = None               # "${TASKPARKING_TOKEN}"
    machine: str | None = None             # default: this computer's hostname
    timeout_seconds: float = 60.0


@dataclass
class RelayConfig:
    """[relay]: the laptop side of a hosted instance (uses [remote] url/token)."""

    poll_wait_seconds: float = 25.0
    # A wake only runs a resume command whose working directory is under one of these
    # (default: your home directory). The hosted server sends data, never commands.
    allowed_cwd_prefixes: list[str] = field(default_factory=list)
    # "events": learn about new jobs from the hosted instance's MCP Events stream
    # (taskparking.relay_job, push or poll) and claim them over HTTPS; falls back to the
    # long-poll while the stream is down. "longpoll": the HTTPS long-poll only.
    transport: str = "events"
    mcp_path: str = "/mcp"           # the hosted instance's [hosted].mcp_path
    sweep_seconds: float = 60.0      # with events: also claim on this schedule, in case one was missed


@dataclass
class WebhookReceiverConfig:
    """Inbound HTTP listener that completes `webhook` parks.

    Off by default. Binds 127.0.0.1 by default; expose it with a tunnel, not by
    binding 0.0.0.0 on a laptop. `secret` (supports ${VAR}) makes an HMAC
    signature mandatory on every delivery that isn't signed with the park's own
    secret. Each webhook park also gets a `whsec_` secret for Events-format
    (Standard Webhooks) deliveries; `require_signature` refuses unsigned POSTs
    for such parks (default off: the URL's token alone is the capability).
    These settings apply to the hosted server's /webhook route too.
    """

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8787
    public_url: str | None = None  # e.g. https://tp.example.ts.net — used to build webhook_url
    secret: str | None = None
    max_body_bytes: int = 1_000_000
    require_signature: bool = False


@dataclass
class Config:
    daemon: DaemonConfig = field(default_factory=DaemonConfig)
    discovery: DiscoveryConfig = field(default_factory=DiscoveryConfig)
    wakers: WakerConfig = field(default_factory=WakerConfig)
    webhook_receiver: WebhookReceiverConfig = field(default_factory=WebhookReceiverConfig)
    upstreams: dict[str, UpstreamSpec] = field(default_factory=dict)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    store: StoreConfig = field(default_factory=StoreConfig)
    hosted: HostedConfig = field(default_factory=HostedConfig)
    remote: RemoteConfig = field(default_factory=RemoteConfig)
    relay: RelayConfig = field(default_factory=RelayConfig)
    # [targets.<name>]: named wake targets (power_automate, chatgpt, webhook). Tenants add their
    # own in tenants/<tenant>/wakers.toml.
    targets: dict[str, dict[str, Any]] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)
    source_path: Path | None = None

    @property
    def home(self) -> Path:
        return home()

    @property
    def config_dir(self) -> Path:
        return self.source_path.parent if self.source_path is not None else home()

    def resolve_path(self, p: str | None) -> Path | None:
        """Config-relative path (relative to the config file's directory), with ~ expanded."""
        if not p:
            return None
        path = Path(os.path.expanduser(p))
        return path if path.is_absolute() else self.config_dir / path

    @property
    def tenants_dir(self) -> Path:
        return self.resolve_path(self.hosted.tenants_dir) or (self.home / "tenants")

    @property
    def tokens_path(self) -> Path:
        return self.home / "tokens.json"

    @property
    def store_path(self) -> Path:
        return self.home / "parked.sqlite"

    @property
    def socket_path(self) -> Path:
        return self.home / "daemon.sock"

    @property
    def port_file(self) -> Path:
        return self.home / "daemon.port"

    @property
    def lock_path(self) -> Path:
        return self.home / "daemon.lock"

    @property
    def log_path(self) -> Path:
        return self.home / "daemon.log"


def _dc(cls, d: dict[str, Any]):
    known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
    return cls(**{k: v for k, v in d.items() if k in known})


def load_config(path: Path | None = None) -> Config:
    path = path or config_path()
    raw: dict[str, Any] = {}
    if path.exists():
        raw = tomllib.loads(path.read_text())
    cfg = Config(raw=raw, source_path=path)
    if "daemon" in raw:
        cfg.daemon = _dc(DaemonConfig, raw["daemon"])
    if "discovery" in raw:
        cfg.discovery = _dc(DiscoveryConfig, raw["discovery"])
    if "webhook_receiver" in raw:
        cfg.webhook_receiver = _dc(WebhookReceiverConfig, raw["webhook_receiver"])
    if "wakers" in raw:
        w = raw["wakers"]
        if "notify" in w:
            raise ValueError("[wakers.notify] was replaced by [notify] and a contacts file; see docs/NOTIFICATIONS.md")
        cfg.wakers = WakerConfig(
            default=w.get("default", "notify"),
            command=w.get("command", {}),
            webhook=w.get("webhook", {}),
            retries=int(w.get("retries", 3)),
            retry_backoff_s=float(w.get("retry_backoff_s", 2.0)),
        )
    if "notify" in raw:
        cfg.notify = _load_notify(raw["notify"])
    if "store" in raw:
        cfg.store = _dc(StoreConfig, raw["store"])
    if "hosted" in raw:
        cfg.hosted = _dc(HostedConfig, raw["hosted"])
        cfg.hosted.targets = _dc(HostedTargetsConfig, raw["hosted"].get("targets", {}))
        cfg.hosted.admin = _dc(HostedAdminConfig, raw["hosted"].get("admin", {}))
    if "remote" in raw:
        cfg.remote = _dc(RemoteConfig, raw["remote"])
    if "relay" in raw:
        cfg.relay = _dc(RelayConfig, raw["relay"])
    for name, spec in (raw.get("targets") or {}).items():
        cfg.targets[str(name)] = dict(spec)
    for name, spec in _table(raw.get("upstreams", {}), "[upstreams]").items():
        cfg.upstreams[name] = UpstreamSpec.from_config(name, spec, source="config", key=f"[upstreams.{name}]")
    return cfg
