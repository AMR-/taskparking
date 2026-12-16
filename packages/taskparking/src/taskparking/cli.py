"""`taskparking` CLI.

  taskparking                      serve the MCP front on stdio (what hosts launch)
  taskparking serve [--http PORT]
  taskparking daemon [--foreground]
  taskparking install-service | uninstall-service
  taskparking status | list [--status S] | resume ID | cancel ID | retry-wake ID
  taskparking discover             show upstreams found in host configs (redacted)
  taskparking whoami               which agent/session the front would detect here
  taskparking webhook-deliver TOKEN [JSON]   complete a webhook park
  taskparking config path|example|init
  taskparking check-server TARGET --start TOOL [--args JSON]   check a server against the ticket convention
  taskparking answer ID JSON       answer an input_required park
  taskparking notifications ID     who was told about a park, how, and whether it arrived
  taskparking notify-test [ID...]  send a test notification (default: [notify].default)
  taskparking contacts check       validate the contacts file and routes
  taskparking token create|list|revoke   API tokens for a hosted instance
  taskparking relay [--once]       laptop side of a hosted instance (wakes + desktop toasts)
  taskparking install-service --relay    run the relay as a user service
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
from pathlib import Path
from typing import Any

from taskparking import __version__
from taskparking.config import ConfigError, config_path, load_config
from taskparking.ipc import DaemonUnavailable, IpcError


def _print(x: Any) -> None:
    print(json.dumps(x, indent=2, default=str))


class InvalidJsonArgument(ValueError):
    pass


def _reject_json_constant(_: str) -> None:
    raise ValueError("JSON numbers must be finite")


def _finite_json_float(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("JSON numbers must be finite")
    return value


def _json_argument(raw: str, key: str, *, object_only: bool = False) -> Any:
    try:
        value = json.loads(raw, parse_constant=_reject_json_constant, parse_float=_finite_json_float)
    except json.JSONDecodeError as e:
        raise InvalidJsonArgument(f"{key}: invalid JSON at line {e.lineno}, column {e.colno}: {e.msg}") from None
    except ValueError:
        raise InvalidJsonArgument(f"{key}: JSON numbers must be finite and within supported limits") from None
    except RecursionError:
        raise InvalidJsonArgument(f"{key}: JSON exceeds the supported nesting limit") from None
    if object_only and not isinstance(value, dict):
        raise InvalidJsonArgument(f"{key}: expected a JSON object")
    return value


async def _rpc(method: str, auto_start: bool = True, **params: Any) -> Any:
    from taskparking.daemon import connect

    cfg = load_config()
    client = await connect(cfg, auto_start=auto_start)
    try:
        return await client.call(method, **params)
    finally:
        await client.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="taskparking", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd")

    s = sub.add_parser("serve", help="run the MCP front")
    s.add_argument("--http", type=int, metavar="PORT", help="serve Streamable HTTP on this port instead of stdio")

    d = sub.add_parser("daemon", help="run the daemon")
    d.add_argument("--foreground", action="store_true", help="log to stderr and stay attached")

    isv = sub.add_parser("install-service")
    isv.add_argument("--relay", action="store_true", help="install the laptop relay instead of the daemon")
    usv = sub.add_parser("uninstall-service")
    usv.add_argument("--relay", action="store_true")
    sub.add_parser("status")
    sub.add_parser("discover")
    sub.add_parser("whoami")
    lp = sub.add_parser("list")
    lp.add_argument("--status")
    lp.add_argument("--server")
    lp.add_argument("--tenant", help="hosted: only this company's parks")
    lp.add_argument("--user", help="hosted: only this user's parks")
    nl = sub.add_parser("notifications", help="notification attempts for a park")
    nl.add_argument("parked_id")
    nt = sub.add_parser("notify-test", help="send a test notification")
    nt.add_argument("contacts", nargs="*", help="contact or group ids (default: [notify].default)")
    nt.add_argument("--tenant", help="hosted: use this company's contacts")
    ct = sub.add_parser("contacts", help="contacts file tools")
    ct.add_argument("what", choices=["check", "example"])
    ct.add_argument("--tenant")
    tk = sub.add_parser("token", help="API tokens for a hosted instance (stored hashed in the configured store)")
    tks = tk.add_subparsers(dest="token_cmd", required=True)
    tkc = tks.add_parser("create")
    tkc.add_argument("--user", required=True, help="user id (e.g. their email or directory object id)")
    tkc.add_argument("--tenant", help="company id (default: [hosted].default_tenant)")
    tkc.add_argument("--email")
    tkc.add_argument("--name")
    tkc.add_argument("--label", help="what the token is for (e.g. 'alex laptop', 'copilot connector')")
    tks.add_parser("list")
    tkr = tks.add_parser("revoke")
    tkr.add_argument("token_id")
    admin = sub.add_parser("admin-token", help="generate credentials for the internal admin API")
    admin.add_subparsers(dest="admin_token_cmd", required=True).add_parser("create")
    rl = sub.add_parser("relay", help="laptop side of a hosted TaskParking ([remote] url + token)")
    rl.add_argument("--once", action="store_true", help="poll once and exit (for testing)")
    rl.add_argument("--wait", type=float, help="long-poll seconds (default [relay].poll_wait_seconds)")
    for name in ("resume", "cancel", "retry-wake"):
        p = sub.add_parser(name)
        p.add_argument("parked_id")
    an = sub.add_parser("answer", help="answer an input_required park: taskparking answer P-1 '{\"key\": {...}}'")
    an.add_argument("parked_id")
    an.add_argument("responses")
    w = sub.add_parser("webhook-deliver")
    w.add_argument("token")
    w.add_argument("payload", nargs="?", default="null")
    w.add_argument("--failed", action="store_true")
    c = sub.add_parser("config")
    c.add_argument("what", choices=["path", "example", "init"])
    sub.add_parser("stop", help="ask the daemon to exit")
    cs = sub.add_parser("check-server", help="check a server against docs/SERVER_CONVENTION.md")
    cs.add_argument("target", help="server name from your agent configs, an http(s) URL, or a stdio command line")
    cs.add_argument("--start", required=True, help="tool that starts the slow work and returns a ticket")
    cs.add_argument("--args", default="{}", help="JSON arguments for the start tool")
    cs.add_argument("--check", help="check tool (default: start reply's check_tool, else check_ticket)")
    cs.add_argument("--cancel", help="cancel tool (default: cancel_ticket if listed)")
    cs.add_argument("--timeout", type=float, default=120.0, help="seconds to wait for the ticket to finish")
    cs.add_argument("--skip-cancel", action="store_true")
    cs.add_argument("--continuation", action="store_true",
                    help="also check the optional v1.1 continuation field")
    cs.add_argument("--json", action="store_true")

    try:
        return _run(ap.parse_args(argv))
    except InvalidJsonArgument as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


def _run(a: argparse.Namespace) -> int:
    cmd = a.cmd or "serve"

    if cmd == "serve":
        from taskparking.front import serve

        serve("http" if getattr(a, "http", None) else "stdio", port=getattr(a, "http", None) or 8765)
        return 0
    if cmd == "daemon":
        from taskparking.daemon import run_daemon

        # --foreground: log to stderr (interactive / service unit). Otherwise log to daemon.log.
        return run_daemon(foreground=bool(a.foreground))
    if cmd == "install-service":
        from taskparking.service import install

        try:
            print(f"installed: {install(load_config(), relay=a.relay)}")
        except RuntimeError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        return 0
    if cmd == "uninstall-service":
        from taskparking.service import uninstall

        print(f"removed: {uninstall(relay=a.relay)}")
        return 0
    if cmd == "token":
        return _token(a)
    if cmd == "admin-token":
        import secrets

        from taskparking.admin import ADMIN_PREFIX
        from taskparking.identity import _hash

        token = ADMIN_PREFIX + secrets.token_urlsafe(32)
        print(f"Admin token (shown once): {token}")
        print(f"TASKPARKING_ADMIN_TOKEN_HASH={_hash(token)}")
        return 0
    if cmd == "contacts":
        return _contacts(a)
    if cmd == "relay":
        return _relay(a)
    if cmd == "check-server":
        args = _json_argument(a.args, "--args", object_only=True)
        from taskparking.conformance import check_server

        try:
            report = asyncio.run(check_server(a.target, a.start, args, check_tool=a.check,
                                              cancel_tool=a.cancel, timeout_s=a.timeout, skip_cancel=a.skip_cancel,
                                              check_continuation=a.continuation))
        except Exception as e:  # noqa: BLE001 — connection / argument problems
            print(f"error: could not check {a.target}: {type(e).__name__}: {e}", file=sys.stderr)
            return 2
        print(json.dumps(report.as_dict(), indent=2, default=str) if a.json else report.text())
        return 0 if report.passed else 1
    if cmd == "whoami":
        from taskparking.wakers import sessions

        agent = sessions.detect_agent()
        _print({"agent": agent, "session_id": sessions.current_session(agent, os.getcwd()), "cwd": os.getcwd(),
                "env_markers": sorted(k for k in os.environ
                                      if k in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT")
                                      or k.startswith(("CODEX", "OPENCODE")))})
        return 0
    if cmd == "config":
        example = (Path(__file__).resolve().parent / "example_config.toml").read_text()
        if a.what == "path":
            print(config_path())
        elif a.what == "example":
            print(example)
        else:  # init
            dest = config_path()
            if dest.exists():
                print(f"{dest} already exists; not overwriting", file=sys.stderr)
                return 1
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(example)
            print(f"wrote {dest}")
        return 0

    try:
        if cmd == "status":
            _print(asyncio.run(_rpc("ping", auto_start=False)))
        elif cmd == "discover":
            _print(asyncio.run(_rpc("discover", cwd=os.getcwd())))
        elif cmd == "list":
            _print(asyncio.run(_rpc("list", status=a.status, server=a.server, limit=200, tenant=a.tenant,
                                    user=a.user)))
        elif cmd == "notifications":
            _print(asyncio.run(_rpc("notifications", parked_id=a.parked_id)))
        elif cmd == "notify-test":
            _print(asyncio.run(_rpc("notify_test", contacts=a.contacts or None, tenant=a.tenant)))
        elif cmd == "resume":
            _print(asyncio.run(_rpc("resume", parked_id=a.parked_id)))
        elif cmd == "cancel":
            _print(asyncio.run(_rpc("cancel", parked_id=a.parked_id)))
        elif cmd == "retry-wake":
            _print(asyncio.run(_rpc("retry_wake", parked_id=a.parked_id)))
        elif cmd == "answer":
            responses = _json_argument(a.responses, "responses", object_only=True)
            _print(asyncio.run(_rpc("answer", parked_id=a.parked_id, responses=responses)))
        elif cmd == "webhook-deliver":
            payload = _json_argument(a.payload, "payload")
            _print(asyncio.run(_rpc("deliver_webhook", token=a.token, payload=payload, failed=a.failed)))
        elif cmd == "stop":
            _print(asyncio.run(_rpc("shutdown", auto_start=False)))
    except DaemonUnavailable as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except IpcError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


def _token(a: argparse.Namespace) -> int:
    from contextlib import closing

    from taskparking.identity import StoredTokens
    from taskparking.store import make_store

    cfg = load_config()
    with closing(make_store(cfg)) as db:
        store = StoredTokens(db)
        store.import_legacy(cfg.tokens_path)
        return _token_command(a, cfg, store)


def _token_command(a, cfg, store) -> int:
    from taskparking.identity import IdentityError

    if a.token_cmd == "create":
        try:
            token, rec = store.create(a.tenant or cfg.hosted.default_tenant, a.user, email=a.email, name=a.name,
                                      label=a.label)
        except IdentityError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        print(f"token id: {rec.id}  tenant: {rec.tenant}  user: {rec.user}")
        print("token (shown once; store it in a secret manager or the agent's connector settings):")
        print(token)
        return 0
    if a.token_cmd == "list":
        _print(store.list())
        return 0
    ok = store.revoke(a.token_id)
    print("revoked" if ok else f"no token {a.token_id!r}", file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def _contacts(a: argparse.Namespace) -> int:
    if a.what == "example":
        print((Path(__file__).resolve().parent / "example_contacts.yaml").read_text())
        return 0
    from taskparking.contacts import ContactsError
    from taskparking.models import LOCAL_TENANT
    from taskparking.tenants import Tenants

    cfg = load_config()
    try:
        st = Tenants(cfg).get(a.tenant or LOCAL_TENANT)
    except (ContactsError, ValueError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    _print({"contacts_file": st.contacts.source, "contacts": {c.id: c.method for c in st.contacts.contacts.values()},
            "groups": st.contacts.groups, "default": st.notify_default, "on": st.notify_on,
            "routes": sorted(st.routes), "targets": sorted(st.targets)})
    return 0


def _relay(a: argparse.Namespace) -> int:
    import logging

    from taskparking.relay_client import Relay
    from taskparking.remote import RemoteError

    logging.basicConfig(level=os.environ.get("TASKPARKING_LOG", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()
    try:
        relay = Relay(cfg)
        if a.once:
            n = asyncio.run(relay.once(a.wait))
            print(f"handled {n} job(s)")
            return 0
        asyncio.run(relay.run_forever())
    except RemoteError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
