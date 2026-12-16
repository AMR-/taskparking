"""Discover upstream MCP servers from the host's own config files.

The daemon needs to reach an upstream after the client session is gone, so it
reads the same definitions the host reads without requiring duplicate
configuration. Precedence (highest first):

  1. [upstreams.<name>] in TaskParking's own config
  2. ./.mcp.json in the front's cwd (Claude Code project scope)
  3. Claude Code user config (~/.claude.json, incl. per-project entries for cwd)
  4. ./.codex/config.toml and ./opencode.json[c] in the front's cwd (project scope)
  5. Codex ($CODEX_HOME/config.toml, default ~/.codex)
  6. OpenCode global (~/.config/opencode/opencode.json[c])

Unsupported or malformed host entries are skipped independently. Entries
named "taskparking" are ignored so the daemon never discovers itself.
Connection settings are kept separate from the model-facing summary.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from taskparking.config import Config, ConfigError, UpstreamSpec

SELF_NAMES = {"taskparking", "task-parking", "task_parking"}
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _strip_jsonc(text: str) -> str | None:
    """Remove comments and trailing commas outside strings, leaving all other syntax to JSON."""
    out: list[str] = []
    in_string = escaped = False
    last = ""
    comma: int | None = None
    i = 0
    while i < len(text):
        char = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == "/" and text.startswith(("//", "/*"), i):
            if text[i + 1] == "/":
                i += 2
                while i < len(text) and text[i] not in "\r\n":
                    i += 1
            else:
                end = text.find("*/", i + 2)
                if end == -1:
                    return None
                i = end + 2
            out.append(" ")  # A comment separates tokens; it must not join them.
            continue
        elif char not in " \t\r\n":
            if char in "]}" and comma is not None:
                out[comma] = " "
            comma = len(out) if char == "," and last not in {"", "[", "{"} else None
            in_string = char == '"'
            last = char
        out.append(char)
        i += 1
    return "".join(out)


def _reject_constant(_: str) -> None:
    raise ValueError("not a JSON number")


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None
    try:
        data = json.loads(text, parse_constant=_reject_constant)
    except json.JSONDecodeError:
        patched = _strip_jsonc(text)
        if patched is None:
            return None
        try:
            data = json.loads(patched, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            return None
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _server_entries(block: Any) -> Iterator[tuple[str, dict[str, Any]]]:
    if isinstance(block, dict):
        for name, spec in block.items():
            if name.strip() and name.lower() not in SELF_NAMES and isinstance(spec, dict):
                yield name, spec


def _host_spec(name: str, spec: dict[str, Any], source: str) -> UpstreamSpec | None:
    try:
        return UpstreamSpec.from_config(name, spec | {"spawn": "auto"}, source=source, key=name)
    except ConfigError:
        return None


def _from_mcp_servers_block(block: Any, source: str) -> dict[str, UpstreamSpec]:
    """Claude Code / .mcp.json shape:
    {"name": {"command": "...", "args": [...], "env": {...}}}
    {"name": {"type": "http"|"sse", "url": "...", "headers": {...}}}
    """
    out: dict[str, UpstreamSpec] = {}
    for name, spec in _server_entries(block):
        kind = spec.get("type")
        if kind is not None and not isinstance(kind, str):
            continue
        if kind in {"http", "sse"} and not spec.get("url"):
            continue
        if found := _host_spec(name, spec, source):
            out[name] = found
    return out


def discover_claude_code(cwd: str | None, home: Path | None = None) -> dict[str, UpstreamSpec]:
    home = home or Path.home()
    out: dict[str, UpstreamSpec] = {}
    data = _read_json(home / ".claude.json")
    if not data:
        return out
    out.update(_from_mcp_servers_block(data.get("mcpServers", {}), "claude_code"))
    # per-project ("local" scope) entries live under projects[<abs cwd>].mcpServers
    projects = data.get("projects")
    if cwd and isinstance(projects, dict) and isinstance(proj := projects.get(cwd), dict):
        out.update(_from_mcp_servers_block(proj.get("mcpServers"), "claude_code"))
    return out


def discover_project_mcp_json(cwd: str | None) -> dict[str, UpstreamSpec]:
    if not cwd:
        return {}
    data = _read_json(Path(cwd) / ".mcp.json")
    if not data:
        return {}
    return _from_mcp_servers_block(data.get("mcpServers", {}), "project_mcp_json")


def codex_home(home: Path | None = None) -> Path:
    """$CODEX_HOME if set (and no explicit home was passed, as in tests), else ~/.codex."""
    if home is None and os.environ.get("CODEX_HOME"):
        return Path(os.environ["CODEX_HOME"]).expanduser()
    return (home or Path.home()) / ".codex"


def _codex_servers(path: Path, source: str) -> dict[str, UpstreamSpec]:
    """[mcp_servers.name] tables:
    command = "npx"; args = [...]; env = { KEY = "v" }; cwd = "..."
    -- or --
    url = "https://..."; bearer_token_env_var = "TOKEN_VAR"; http_headers = { X = "v" }
    enabled = false skips the server."""
    out: dict[str, UpstreamSpec] = {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError, RecursionError):
        return out
    for name, spec in _server_entries(data.get("mcp_servers")):
        if spec.get("enabled", True) is not True:
            continue
        http_headers = spec.get("http_headers", {})
        normalized = spec if http_headers == {} else spec | {"headers": http_headers}
        found = _host_spec(name, normalized, source)
        if found is None:
            continue
        if found.is_http and "bearer_token_env_var" in spec:
            token_var = spec["bearer_token_env_var"]
            if not isinstance(token_var, str) or not _ENV_NAME.fullmatch(token_var):
                continue
            found.headers.setdefault("Authorization", f"Bearer ${{{token_var}}}")
        out[name] = found
    return out


def discover_codex(home: Path | None = None) -> dict[str, UpstreamSpec]:
    """User-level Codex config: $CODEX_HOME/config.toml (default ~/.codex/config.toml)."""
    return _codex_servers(codex_home(home) / "config.toml", "codex")


def discover_codex_project(cwd: str | None) -> dict[str, UpstreamSpec]:
    """Project-scoped Codex config: <cwd>/.codex/config.toml. Codex loads it only for projects you
    trust; the daemon reads it only for parks made in that directory."""
    if not cwd:
        return {}
    return _codex_servers(Path(cwd) / ".codex" / "config.toml", "codex_project")


def _opencode_block(data: dict[str, Any], source: str) -> dict[str, UpstreamSpec]:
    """Read local commands and remote URLs from either OpenCode MCP layout."""
    out: dict[str, UpstreamSpec] = {}
    block = data.get("mcp") or {}
    if not isinstance(block, dict):
        return out
    if isinstance(block.get("servers"), dict):  # OpenCode v2: names live under mcp.servers
        block = block["servers"]
    for name, spec in _server_entries(block):
        if spec.get("enabled", True) is not True or spec.get("disabled", False) is not False:
            continue
        kind = spec.get("type")
        if kind is not None and not isinstance(kind, str):
            continue
        if kind == "remote" and not spec.get("url"):
            continue
        normalized = spec | {"env": spec.get("environment", {})}
        if isinstance(cmd := spec.get("command"), list):
            if not cmd:
                continue
            normalized.update(command=cmd[0], args=cmd[1:])
        if found := _host_spec(name, normalized, source):
            out[name] = found
    return out


def _opencode_dir(base: Path, source: str) -> dict[str, UpstreamSpec]:
    for fname in ("opencode.json", "opencode.jsonc"):
        data = _read_json(base / fname)
        if data:
            return _opencode_block(data, source)
    return {}


def discover_opencode(home: Path | None = None) -> dict[str, UpstreamSpec]:
    """Global OpenCode config: $XDG_CONFIG_HOME/opencode/opencode.json(c)."""
    home = home or Path.home()
    base = Path(os.environ.get("XDG_CONFIG_HOME", home / ".config")) / "opencode"
    return _opencode_dir(base, "opencode")


def discover_opencode_project(cwd: str | None) -> dict[str, UpstreamSpec]:
    """Project OpenCode config: <cwd>/opencode.json(c)."""
    if not cwd:
        return {}
    return _opencode_dir(Path(cwd), "opencode_project")


def discover_all(cfg: Config, cwd: str | None = None, home: Path | None = None) -> dict[str, UpstreamSpec]:
    """Merge every source by precedence. Lowest precedence first, then overwrite."""
    merged: dict[str, UpstreamSpec] = {}
    d = cfg.discovery
    # user-level sources first, then project-level (more specific wins), then our own config
    if d.opencode:
        merged.update(discover_opencode(home))
    if d.codex:
        merged.update(discover_codex(home))
    if d.claude_code:
        merged.update(discover_claude_code(cwd, home))
    if d.opencode:
        merged.update(discover_opencode_project(cwd))
    if d.codex:
        merged.update(discover_codex_project(cwd))
    if d.project_mcp_json:
        merged.update(discover_project_mcp_json(cwd))
    merged.update(cfg.upstreams)
    return merged
