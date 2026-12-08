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
        unknown = [i for i in ids if i not in self.contacts and i not in self.groups and i not in BUILTIN_IDS]
        if unknown:
            raise ContactsError(f"unknown contact id(s) {unknown}; known: {self.known_ids()}")
        return ids

    def expand(self, ids: list[str]) -> list[str]:
        """Group ids -> contact ids (recursive, de-duplicated, order kept). Built-ins pass through."""
        out: list[str] = []
        seen: set[str] = set()

        def walk(i: str, depth: int) -> None:
            if depth > 10:
                raise ContactsError(f"contact group nesting too deep at {i!r}")
            if i in self.groups and i not in self.contacts:
                for j in self.groups[i]:
                    walk(j, depth + 1)
                return
            if i not in seen:
                seen.add(i)
                out.append(i)

        for i in ids:
            walk(i, 0)
        if len(out) > MAX_EXPAND:
            raise ContactsError(f"notify expands to {len(out)} contacts (max {MAX_EXPAND})")
        return out


EMPTY = ContactBook(contacts={}, groups={})


def parse_contacts(data: Any, source: str | None = None, routes: set[str] | None = None) -> ContactBook:
    """Validate the YAML structure. `routes` = methods that have a configured delivery route;
    when given, a contact whose method is neither built in nor routed is an error."""
    if data is None:
        return ContactBook({}, {}, source)
    if not isinstance(data, dict):
        raise ContactsError("contacts file must be a mapping with a `contacts:` list")
    extra = set(data) - {"contacts", "groups"}
    if extra:
        raise ContactsError(f"unknown top-level keys {sorted(extra)} (expected contacts, groups)")
    contacts: dict[str, Contact] = {}
    for n, c in enumerate(data.get("contacts") or []):
        if not isinstance(c, dict):
            raise ContactsError(f"contacts[{n}] must be a mapping")
        bad = set(c) - {"id", "name", "method", "address"}
        if bad:
            raise ContactsError(f"contacts[{n}]: unknown keys {sorted(bad)}")
        cid = str(c.get("id", ""))
        if not ID_RE.match(cid):
            raise ContactsError(f"contacts[{n}]: id {cid!r} must be letters, digits, . _ - (max 64)")
        if cid in contacts:
            raise ContactsError(f"duplicate contact id {cid!r}")
        method = str(c.get("method", "")).lower()
        if not METHOD_RE.match(method):
            raise ContactsError(f"contact {cid!r}: method {method!r} is not a valid method name")
        address = c.get("address")
        address = None if address is None else str(address)
        if method in NEEDS_ADDRESS or method not in BUILTIN_METHODS:
            if not address:
                raise ContactsError(f"contact {cid!r}: method {method!r} needs an address")
        if routes is not None and method not in BUILTIN_METHODS and method not in routes:
            raise ContactsError(
                f"contact {cid!r}: TaskParking doesn't send {method!r} itself; add [notify.routes.{method}] "
                f"(an MCP tool or a webhook) to your config")
        contacts[cid] = Contact(cid, method, address, None if c.get("name") is None else str(c.get("name")))
    groups: dict[str, list[str]] = {}
    raw_groups = data.get("groups") or {}
    if not isinstance(raw_groups, dict):
        raise ContactsError("groups must be a mapping of group id -> list of ids")
    for gid, members in raw_groups.items():
        gid = str(gid)
        if not ID_RE.match(gid):
            raise ContactsError(f"group id {gid!r} must be letters, digits, . _ - (max 64)")
        if gid in contacts:
            raise ContactsError(f"{gid!r} is both a contact and a group")
        if not isinstance(members, list) or not members:
            raise ContactsError(f"group {gid!r} must be a non-empty list")
        groups[gid] = [str(m) for m in members]
    book = ContactBook(contacts, groups, source)
    for gid, members in groups.items():
        missing = [m for m in members if m not in contacts and m not in groups and m not in BUILTIN_IDS]
        if missing:
            raise ContactsError(f"group {gid!r} names unknown ids {missing}")
    book.expand(list(groups))  # catches cycles / runaway nesting now, not at send time
    return book


def load_contacts(path: Path | None, routes: set[str] | None = None) -> ContactBook:
    if path is None or not Path(path).exists():
        return ContactBook({}, {}, str(path) if path else None)
    import yaml  # PyYAML

    try:
        data = yaml.safe_load(Path(path).read_text())
    except yaml.YAMLError as e:
        raise ContactsError(f"{path}: not valid YAML: {e}") from e
    return parse_contacts(data, str(path), routes)
