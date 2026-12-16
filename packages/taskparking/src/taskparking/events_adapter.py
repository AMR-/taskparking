"""Thin adapter over fastmcp-events' client functions, so the rest of the daemon never imports it.

MCP Events extension (io.modelcontextprotocol/events, SEP-3415). Uses only what
fastmcp_events exports:
`EventsClientExtension` (passed to `Client(extensions=[...])`), `list_events`,
`poll_events_mcp`, `subscribe_webhook` and `unsubscribe_webhook`. Errors come back as
the SDK's `MCPError` with the extension's codes.

fastmcp-events is experimental (its API may change in any release); TaskParking pins it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from taskparking.upstream import UpstreamError, UpstreamToolError

# SEP-3415 error codes (and JSON-RPC invalid params / method not found)
INVALID_PARAMS = -32602
METHOD_NOT_FOUND = -32601
NOT_FOUND = -32023
FORBIDDEN = -32024
UNSUPPORTED = -32026
CALLBACK_ENDPOINT_ERROR = -32027
# These errors cannot be fixed by retrying. Other failures back off,
# including a server temporarily running out of subscription capacity.
TERMINAL_CODES = {INVALID_PARAMS, METHOD_NOT_FOUND, NOT_FOUND, FORBIDDEN, UNSUPPORTED}


class EventsUnavailable(UpstreamError):
    """fastmcp-events isn't installed, or the server doesn't offer Events."""


class EventRefused(UpstreamToolError):
    """The server refused the subscription for good (unknown event, forbidden, bad arguments)."""


@dataclass
class PollResult:
    events: list[dict[str, Any]] = field(default_factory=list)  # {eventId, name, timestamp, data}
    cursor: str | None = None
    truncated: bool = False
    has_more: bool = False
    next_poll_s: float | None = None


@dataclass
class Subscription:
    id: str
    refresh_before: float | None   # epoch seconds; None = no expiry
    cursor: str | None
    truncated: bool


def client_extensions() -> list[Any]:
    """Extensions for a FastMCP Client so it can speak Events; empty if fastmcp-events is missing."""
    try:
        from fastmcp_events import EventsClientExtension  # noqa: WPS433
    except ImportError:
        return []
    return [EventsClientExtension()]


def _api() -> Any:
    try:
        import fastmcp_events  # noqa: WPS433
    except ImportError as e:
        raise EventsUnavailable(f"fastmcp-events is not installed in the daemon environment ({e})") from e
    return fastmcp_events


def _translate(e: BaseException, what: str) -> BaseException:
    code = getattr(e, "code", None)
    if isinstance(code, int) and code in TERMINAL_CODES:
        return EventRefused(f"{what}: {e} (code {code})")
    if isinstance(e, RuntimeError) and "Events" in str(e):
        return EventsUnavailable(f"{what}: {e}")
    return UpstreamError(f"{what}: {type(e).__name__}: {e}")


def _epoch(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def event_result(e: Any, *, truncated: bool = False) -> dict[str, Any]:
    """Keep the occurrence intact; ticket status belongs to its data, not to the event park."""
    if hasattr(e, "model_dump"):
        d = e.model_dump(by_alias=True, mode="json", exclude_none=True)
    else:
        d = e
    result = {k: d[k] for k in ("eventId", "name", "timestamp", "data", "_meta", "cursor") if d.get(k) is not None}
    if truncated:
        result["note"] = "events may have been missed before this one (the server reported a gap)"
    return result


async def delivery_modes(client: Any, name: str) -> list[str]:
    """The delivery modes the server offers for event `name` (events/list). Raises EventRefused if
    the server doesn't list it."""
    api = _api()
    try:
        types = await api.list_events(client)
    except Exception as e:  # noqa: BLE001
        raise _translate(e, "events/list") from e
    for t in types:
        if t.name == name:
            return list(t.delivery)
    raise EventRefused(f"the server offers no event named {name!r} (it lists: "
                       + ", ".join(sorted(t.name for t in types)) + ")")


async def poll(client: Any, name: str, arguments: dict[str, Any] | None, cursor: str | None,
               max_events: int | None = None) -> PollResult:
    api = _api()
    try:
        r = await api.poll_events_mcp(client, name, arguments or None, cursor=cursor, max_events=max_events)
    except Exception as e:  # noqa: BLE001
        raise _translate(e, f"events/poll {name}") from e
    return PollResult(events=[event_result(e) for e in r.events], cursor=r.cursor, truncated=bool(r.truncated),
                      has_more=bool(r.has_more),
                      next_poll_s=(r.next_poll_ms / 1000.0) if r.next_poll_ms else None)


async def subscribe_webhook(client: Any, name: str, arguments: dict[str, Any] | None, url: str, secret: str,
                            cursor: str | None, ttl_ms: int | None) -> Subscription:
    """Create or refresh a webhook subscription (idempotent on name, arguments and url)."""
    api = _api()
    try:
        r = await api.subscribe_webhook(client, name, arguments or None, url=url, secret=secret, cursor=cursor,
                                        ttl_ms=ttl_ms)
    except Exception as e:  # noqa: BLE001
        if getattr(e, "code", None) == CALLBACK_ENDPOINT_ERROR:
            reason = (getattr(e, "data", None) or {}).get("reason") if isinstance(getattr(e, "data", None), dict) else None
            raise EventRefused(f"the server could not verify TaskParking's webhook URL ({reason or e}); "
                               "it must be public https and reach this TaskParking") from e
        raise _translate(e, f"events/subscribe {name}") from e
    return Subscription(id=r.id, refresh_before=_epoch(r.refresh_before), cursor=r.cursor,
                        truncated=bool(r.truncated))


async def unsubscribe_webhook(client: Any, name: str, arguments: dict[str, Any] | None, url: str) -> None:
    api = _api()
    try:
        await api.unsubscribe_webhook(client, name, arguments or None, url=url)
    except Exception as e:  # noqa: BLE001
        raise _translate(e, f"events/unsubscribe {name}") from e
