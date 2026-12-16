"""Contacts: who TaskParking tells about parks, read from a small YAML file.

    contacts:
      - id: alex-desktop
        name: Alex
        method: desktop
      - id: alex-email
        name: Alex
        method: email
        address: alex@example.com
      - id: research-slack
        name: Research team
        method: slack
        address: ${SLACK_RESEARCH_WEBHOOK}
    groups:
      me: [alex-desktop, alex-email]

One method per entry. A park names contact ids (or group ids) in `notify`;
unknown ids are rejected, so an agent can't be talked into sending results to
an address someone slipped into a document. Addresses may use ${VAR}; they are
expanded when a message is sent, never stored expanded.

Built-in ids, used when the file doesn't define them:
  me   locally: a desktop toast. Hosted: the signed-in user (email to their
       address if an email route is configured, plus a desktop toast through
       their laptop relay if they run one).
  log  write to the daemon log only.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
METHOD_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
# Methods TaskParking delivers itself. Anything else (email, teams, sms, ...) needs a route.
BUILTIN_METHODS = {"log", "desktop", "slack", "webhook"}
NEEDS_ADDRESS = {"slack", "webhook"}
BUILTIN_IDS = ("me", "log")
MAX_EXPAND = 50


class ContactsError(ValueError):
    pass


@dataclass(frozen=True)
class Contact:
    id: str
    method: str
    address: str | None = None
    name: str | None = None


@dataclass
class ContactBook:
    contacts: dict[str, Contact]
    groups: dict[str, list[str]]
    source: str | None = None

    def known_ids(self) -> list[str]:
        return sorted(set(self.contacts) | set(self.groups) | set(BUILTIN_IDS))

    def validate_ids(self, ids: list[str]) -> list[str]:
        ids = [str(i) for i in ids]
        unknown = [
            i
            for i in ids
            if i not in self.contacts and i not in self.groups and i not in BUILTIN_IDS
        ]
        if unknown:
            raise ContactsError(
                f"unknown contact id(s) {unknown}; known: {self.known_ids()}"
            )
        self.expand(ids)
        return ids

    def expand(self, ids: list[str]) -> list[str]:
        """Group ids -> contact ids (recursive, de-duplicated, order kept). Built-ins pass through."""
        return self._expand(ids, limit=MAX_EXPAND)

    def _expand(self, ids: list[str], *, limit: int | None) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        active: set[str] = set()
        visited: dict[str, int] = {}

        def walk(i: str, depth: int) -> None:
            if depth > 10:
                raise ContactsError(f"contact group nesting too deep at {i!r}")
            if i in self.groups and i not in self.contacts:
                if i in active:
                    raise ContactsError(f"contact group cycle at {i!r}")
                # Only a deeper visit can uncover a nesting-limit violation.
                if visited.get(i, -1) >= depth:
                    return
                active.add(i)
                for j in self.groups[i]:
                    walk(j, depth + 1)
                active.remove(i)
                visited[i] = depth
                return
            if i not in seen:
                seen.add(i)
                out.append(i)

        for i in ids:
            walk(i, 0)
        if limit is not None and len(out) > limit:
            raise ContactsError(f"notify expands to {len(out)} contacts (max {limit})")
        return out


EMPTY = ContactBook(contacts={}, groups={})


def validate_route(method: str, route: Any) -> None:
    """Validate route structure without requiring environment secrets or reaching its destination."""
    from taskparking.config import expand_env
    from taskparking.stored_targets import StoredDestination
    from taskparking.wakers.httppost import absolute_http_url

    key = f"[notify.routes.{method}]"
    if not isinstance(route, dict):
        raise ContactsError(f"{key} must be a table")
    if isinstance(route.get("_stored"), StoredDestination):
        return
    if set(route) == {"mcp"}:
        spec = route["mcp"]
        if not isinstance(spec, dict) or set(spec) - {"server", "tool", "args"}:
            raise ContactsError(
                f"{key}.mcp must be a table with server, tool and optional args"
            )
        if any(
            not isinstance(spec.get(k), str) or not spec[k].strip()
            for k in ("server", "tool")
        ):
            raise ContactsError(f"{key}.mcp needs a non-empty server and tool")
        if "args" in spec and not isinstance(spec["args"], dict):
            raise ContactsError(f"{key}.mcp.args must be a table")
    elif "webhook" in route and set(route) <= {"webhook", "secret"}:
        webhook = route["webhook"]
        if not isinstance(webhook, str) or not webhook.strip():
            raise ContactsError(
                f"{key}.webhook must be a non-empty HTTP(S) URL or environment reference"
            )
        if expand_env(webhook, {}) == webhook:
            try:
                absolute_http_url(webhook)
            except ValueError as exc:
                raise ContactsError(
                    f"{key}.webhook must be an absolute HTTP(S) URL"
                ) from exc
        if "secret" in route and not isinstance(route["secret"], str):
            raise ContactsError(f"{key}.secret must be a string")
    else:
        raise ContactsError(
            f"{key} needs exactly one delivery route: `mcp` or `webhook`"
        )


Routes = Mapping[str, Any] | set[str]


def parse_contacts(
    data: Any, source: str | None = None, routes: Routes | None = None
) -> ContactBook:
    """Validate the YAML and configured routes; a set of names only checks route availability."""
    if isinstance(routes, Mapping):
        for method, route in routes.items():
            validate_route(method, route)
    if data is None:
        return ContactBook({}, {}, source)
    if not isinstance(data, dict):
        raise ContactsError("contacts file must be a mapping with a `contacts:` list")
    extra = set(data) - {"contacts", "groups"}
    if extra:
        raise ContactsError(
            f"unknown top-level keys {sorted(extra)} (expected contacts, groups)"
        )
    contacts: dict[str, Contact] = {}
    raw_contacts = data.get("contacts", [])
    if raw_contacts is None:
        raw_contacts = []
    if not isinstance(raw_contacts, list):
        raise ContactsError("contacts must be a list")
    for n, c in enumerate(raw_contacts):
        if not isinstance(c, dict):
            raise ContactsError(f"contacts[{n}] must be a mapping")
        bad = set(c) - {"id", "name", "method", "address"}
        if bad:
            raise ContactsError(f"contacts[{n}]: unknown keys {sorted(bad)}")
        cid = str(c.get("id", ""))
        if not ID_RE.fullmatch(cid):
            raise ContactsError(
                f"contacts[{n}]: id {cid!r} must be letters, digits, . _ - (max 64)"
            )
        if cid in contacts:
            raise ContactsError(f"duplicate contact id {cid!r}")
        method = str(c.get("method", "")).lower()
        if not METHOD_RE.fullmatch(method):
            raise ContactsError(
                f"contact {cid!r}: method {method!r} is not a valid method name"
            )
        address = c.get("address")
        address = None if address is None else str(address)
        if method in NEEDS_ADDRESS or method not in BUILTIN_METHODS:
            if not address:
                raise ContactsError(
                    f"contact {cid!r}: method {method!r} needs an address"
                )
        if (
            routes is not None
            and method not in BUILTIN_METHODS
            and method not in routes
        ):
            raise ContactsError(
                f"contact {cid!r}: TaskParking doesn't send {method!r} itself; add [notify.routes.{method}] "
                f"(an MCP tool or a webhook) to your config"
            )
        contacts[cid] = Contact(
            cid, method, address, None if c.get("name") is None else str(c.get("name"))
        )
    groups: dict[str, list[str]] = {}
    raw_groups = data.get("groups", {})
    if raw_groups is None:
        raw_groups = {}
    if not isinstance(raw_groups, dict):
        raise ContactsError("groups must be a mapping of group id -> list of ids")
    for gid, members in raw_groups.items():
        gid = str(gid)
        if not ID_RE.fullmatch(gid):
            raise ContactsError(
                f"group id {gid!r} must be letters, digits, . _ - (max 64)"
            )
        if gid in contacts:
            raise ContactsError(f"{gid!r} is both a contact and a group")
        if not isinstance(members, list) or not members:
            raise ContactsError(f"group {gid!r} must be a non-empty list")
        groups[gid] = [str(m) for m in members]
    book = ContactBook(contacts, groups, source)
    for gid, members in groups.items():
        missing = [
            m
            for m in members
            if m not in contacts and m not in groups and m not in BUILTIN_IDS
        ]
        if missing:
            raise ContactsError(f"group {gid!r} names unknown ids {missing}")
    # Check group structure without treating every group as one recipient list.
    book._expand(list(groups), limit=None)
    return book


def load_contacts(path: Path | None, routes: Routes | None = None) -> ContactBook:
    if path is None:
        return parse_contacts(None, routes=routes)
    import yaml  # PyYAML

    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise ContactsError(f"{path}: configured contacts file not found") from e
    except (OSError, UnicodeError) as e:
        raise ContactsError(f"{path}: cannot read contacts file: {e}") from e
    except yaml.YAMLError as e:
        raise ContactsError(f"{path}: not valid YAML: {e}") from e
    return parse_contacts(data, str(path), routes)
