"""Wakers: pluggable actions that run when a park completes.

Each wake attempt is claimed before dispatch. A reported failure keeps the
result available for resume or retry; an interrupted dispatch may already
have reached the destination and is recorded as uncertain.

Built-in wakers: notify, command, webhook (and relay, registered by the daemon).
Named targets ([targets.<name>], or a tenant's wakers.toml) are resolved per park.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

from taskparking.config import Config, expand_env
from taskparking.wakers.base import Waker, WakeContext, build_prompt
from taskparking.wakers.command import CommandWaker
from taskparking.wakers.fake import FakeWaker
from taskparking.wakers.notify import NotifyWaker
from taskparking.wakers.targets import TargetWaker
from taskparking.wakers.webhook import WebhookWaker

if TYPE_CHECKING:
    from taskparking.store import Store

__all__ = ["Waker", "WakeContext", "build_prompt", "Registry", "make_registry"]


class Registry:
    def __init__(self, retries: int = 3, backoff_s: float = 2.0) -> None:
        self._wakers: dict[str, Waker] = {}
        self.retries = retries
        self.backoff_s = backoff_s

    def register(self, waker: Waker) -> None:
        self._wakers[waker.name] = waker

    def has(self, name: str) -> bool:
        return name in self._wakers

    def builtin_binding(self, name: str, store: Store) -> str | None:
        waker = self._wakers.get(name)
        if isinstance(waker, WebhookWaker):
            return "builtin-webhook:" + store.destination_fingerprint(waker.cfg, expand_env(waker.cfg))
        return "builtin" if waker is not None else None

    def get(self, name: str) -> Waker:
        if name not in self._wakers:
            raise KeyError(f"unknown waker {name!r}; configured: {sorted(self._wakers)}")
        return self._wakers[name]

    def resolve(self, name: str, targets: dict[str, dict[str, Any]] | None = None) -> Waker:
        """A built-in waker, or a named target from the park's tenant settings."""
        if name in self._wakers:
            return self._wakers[name]
        if targets and name in targets:
            return TargetWaker(name, targets[name], self.retries, self.backoff_s)
        known = sorted(set(self._wakers) | set(targets or {}))
        raise KeyError(f"unknown waker {name!r}; available: {known}")

    def names(self) -> list[str]:
        return sorted(self._wakers)


def make_registry(cfg: Config, extra: dict[str, Any] | None = None) -> Registry:
    reg = Registry(retries=cfg.wakers.retries, backoff_s=cfg.wakers.retry_backoff_s)
    reg.register(NotifyWaker())
    reg.register(CommandWaker(cfg.wakers.command))
    reg.register(WebhookWaker(cfg.wakers.webhook, cfg.wakers.retries, cfg.wakers.retry_backoff_s))
    if (extra or {}).get("fake") or os.environ.get("TASKPARKING_ENABLE_FAKE_WAKER") == "1":
        reg.register(FakeWaker(path=(extra or {}).get("fake_path") or os.environ.get("TASKPARKING_FAKE_WAKER_PATH")))
    return reg
