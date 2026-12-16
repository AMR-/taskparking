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

Formats verified against public docs 2026-12-03; each parser is defensive and
skips what it doesn't understand. Entries named "taskparking" are ignored so
the daemon never discovers itself.

Secrets: env/header values are copied as-is into the UpstreamSpec held in
memory by the daemon. They are never written to the store or logs
(UpstreamSpec.redacted()).
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path
from typing import Any

from taskparking.config import Config, UpstreamSpec

SELF_NAMES = {"taskparking", "task-parking", "task_parking"}


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        text = path.read_text()
    except OSError:
        return None
    # tolerate JSONC (OpenCode): strip // and /* */ comments outside strings, trailing commas
    text = re.sub(r"(?m)^\s*//.*$", "", text)
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    text = re.sub(r",(\s*[}\]])", r"\1", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _from_mcp_servers_block(block: dict[str, Any], source: str) -> dict[str, UpstreamSpec]:
    """Claude Code / .mcp.json shape:
    {"name": {"command": "...", "args": [...], "env": {...}}}
    {"name": {"type": "http"|"sse", "url": "...", "headers": {...}}}
    """
    out: dict[str, UpstreamSpec] = {}
    for name, spec in (block or {}).items():
        if not isinstance(spec, dict) or name.lower() in SELF_NAMES:
            continue
        if spec.get("url"):
            out[name] = UpstreamSpec(name=name, url=spec["url"], headers=dict(spec.get("headers", {})), source=source)
        elif spec.get("command"):
            out[name] = UpstreamSpec(
                name=name,
                command=spec["command"],
                args=list(spec.get("args", [])),
                env=dict(spec.get("env", {})),
                cwd=spec.get("cwd"),
                source=source,
            )
    return out


def discover_claude_code(cwd: str | None, home: Path | None = None) -> dict[str, UpstreamSpec]:
    home = home or Path.home()
    out: dict[str, UpstreamSpec] = {}
    data = _read_json(home / ".claude.json")
    if not data:
        return out
    out.update(_from_mcp_servers_block(data.get("mcpServers", {}), "claude_code"))
    # per-project ("local" scope) entries live under projects[<abs cwd>].mcpServers
    if cwd:
        proj = (data.get("projects") or {}).get(cwd) or {}
        out.update(_from_mcp_servers_block(proj.get("mcpServers", {}), "claude_code"))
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
        data = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return out
    for name, spec in (data.get("mcp_servers") or {}).items():
        if not isinstance(spec, dict) or name.lower() in SELF_NAMES or spec.get("enabled") is False:
            continue
        if spec.get("url"):
            headers = dict(spec.get("http_headers", {}) or spec.get("headers", {}))
            if spec.get("bearer_token_env_var"):
                headers.setdefault("Authorization", "Bearer ${" + str(spec["bearer_token_env_var"]) + "}")
            out[name] = UpstreamSpec(name=name, url=spec["url"], headers=headers, source=source)
        elif spec.get("command"):
            out[name] = UpstreamSpec(
                name=name, command=spec["command"], args=list(spec.get("args", [])),
                env=dict(spec.get("env", {})), cwd=spec.get("cwd"), source=source,
            )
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
    for name, spec in block.items():
        if not isinstance(spec, dict) or name.lower() in SELF_NAMES:
            continue
        if spec.get("enabled") is False or spec.get("disabled") is True:
            continue
        url = spec.get("url")
        if spec.get("type") == "remote" or url:
            if not isinstance(url, str) or not url.strip():
                continue
            headers = spec.get("headers") or {}
            if isinstance(headers, dict):
                out[name] = UpstreamSpec(name=name, url=url, headers=dict(headers), source=source)
        else:
            cmd = spec.get("command")
            env = dict(spec.get("environment", {}))
            if isinstance(cmd, list) and cmd:
                out[name] = UpstreamSpec(name=name, command=cmd[0], args=list(cmd[1:]), env=env,
                                         cwd=spec.get("cwd"), source=source)
            elif isinstance(cmd, str):
                out[name] = UpstreamSpec(name=name, command=cmd, env=env, cwd=spec.get("cwd"), source=source)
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
