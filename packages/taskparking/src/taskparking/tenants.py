"""Per-company settings: contacts, notification routes and wake targets.

Locally (and for single-company hosting) everything comes from the main
config: [notify], [notify.routes.*], [targets.*] and the contacts file.

A hosted instance serving several companies adds one folder per company:

    ~/.taskparking/tenants/<tenant id>/contacts.yaml   replaces the main contacts file
    ~/.taskparking/tenants/<tenant id>/wakers.toml     [notify] default/on/routes and [targets.*],
                                                       merged over the main config (tenant wins)

The tenant id is whatever identifies the company in sign-in tokens (Entra: the
directory id, a GUID) or the tenant given to `taskparking token create`.
Anything in the main config is shared by every tenant, so keep company-specific
URLs and secrets in the tenant folders. Files are re-read when they change.
"""

from __future__ import annotations

import logging
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from taskparking.config import Config
from taskparking.contacts import Contact, ContactBook, ContactsError, load_contacts
from taskparking.identity import check_tenant
from taskparking.models import LOCAL_TENANT
from taskparking.stored_targets import StoredDestination

if TYPE_CHECKING:
    from taskparking.store import Store

log = logging.getLogger("taskparking.tenants")


@dataclass
class TenantSettings:
    tenant: str
    contacts: ContactBook
    targets: dict[str, dict[str, Any]] = field(default_factory=dict)
    routes: dict[str, dict[str, Any]] = field(default_factory=dict)
    notify_default: list[str] = field(default_factory=lambda: ["me"])
    notify_on: list[str] = field(default_factory=list)


def _mtime(p: Path | None) -> float | None:
    try:
        return p.stat().st_mtime if p is not None else None
    except OSError:
        return None


class Tenants:
    def __init__(self, cfg: Config, store: Store | None = None):
        self.cfg = cfg
        self.store = store
        self._cache: dict[str, tuple[tuple[Any, ...], TenantSettings]] = {}

    def _files(self, tenant: str) -> tuple[Path | None, Path | None, Path | None]:
        main_contacts = self.cfg.resolve_path(self.cfg.notify.contacts_file)
        if tenant == LOCAL_TENANT:
            return main_contacts, None, None
        folder = self.cfg.tenants_dir / check_tenant(tenant)
        return main_contacts, folder / "contacts.yaml", folder / "wakers.toml"

    def get(self, tenant: str, user_id: str | None = None) -> TenantSettings:
        files = self._files(tenant)
        if self.store is not None and tenant != LOCAL_TENANT:
            rows = self.store.list_targets(tenant, user_id, inherit=True)
            if rows:
                # Don't cache mutable or user-specific destination settings.
                return self._load(tenant, *files, stored=rows)
        key = tuple((str(f), _mtime(f)) for f in files)
        hit = self._cache.get(tenant)
        if hit is not None and hit[0] == key:
            return hit[1]
        settings = self._load(tenant, *files)
        self._cache[tenant] = (key, settings)
        return settings

    def _load(self, tenant: str, main_contacts: Path | None, t_contacts: Path | None,
              t_wakers: Path | None, *, stored: list[dict[str, Any]] = ()) -> TenantSettings:
        n = self.cfg.notify
        routes = dict(n.routes)
        targets = dict(self.cfg.targets)
        default = list(n.default)
        on = list(n.on)
        if t_wakers is not None and t_wakers.exists():
            raw = tomllib.loads(t_wakers.read_text())
            extra = set(raw) - {"notify", "targets"}
            if extra:
                raise ContactsError(f"{t_wakers}: unknown sections {sorted(extra)} (expected notify, targets)")
            tn = raw.get("notify") or {}
            routes.update({str(k): dict(v) for k, v in (tn.get("routes") or {}).items()})
            if "default" in tn:
                default = [str(x) for x in tn["default"]]
            if "on" in tn:
                on = [str(x).lower() for x in tn["on"]]
            targets.update({str(k): dict(v) for k, v in (raw.get("targets") or {}).items()})
        stored_routes = set()
        for row in stored:
            spec = {"type": row["type"], "_stored": StoredDestination(row, self.cfg.hosted.targets)}
            if row["kind"] == "target":
                targets[row["name"]] = spec
            else:
                routes[row["name"]] = spec
                stored_routes.add(row["name"])
        contacts_path = t_contacts if (t_contacts is not None and t_contacts.exists()) else main_contacts
        book = load_contacts(contacts_path, routes=set(routes))
        for name in stored_routes - book.groups.keys() - {"me", "log"}:
            book.contacts.setdefault(name, Contact(name, name))
        book.validate_ids(default)
        return TenantSettings(tenant=tenant, contacts=book, targets=targets, routes=routes,
                              notify_default=default, notify_on=on)
