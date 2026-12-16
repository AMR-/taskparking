"""Thin adapter over fastmcp-tasks so the rest of the daemon never imports it.

Follows the official Tasks extension (io.modelcontextprotocol/tasks, SEP-2663):
  - a task id is a durable handle: after a daemon restart we keep polling the
    same id with `tasks/get` (`reattach()` -> TaskRef);
  - polls respect the server's `pollIntervalMs` (TaskPoll.poll_interval_s);
  - the task's `ttlMs` (TaskPoll.ttl_s, from `createdAt`) caps how long a park
    waits, since servers may discard tasks after it.

FastMCP 4.2's ToolTask API cannot rebuild a handle from an ID or submit answers
from an independent caller. Use the same typed requests as
fastmcp_tasks/client.py (`_send_get`, `_send_update`, `_send_cancel`) through
`Client.session.send_request`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from collections.abc import Awaitable, Callable
from typing import Any

from taskparking.upstream import UpstreamError, UpstreamToolError, monitor_session, normalize_result

WORKING = "working"
INPUT_REQUIRED = "input_required"
COMPLETED = "completed"
FAILED = "failed"
CANCELLED = "cancelled"
TERMINAL = {COMPLETED, FAILED, CANCELLED}


@dataclass
class TaskPoll:
    status: str
    message: str | None = None
    result: Any = None
    input_requests: Any = None
    poll_interval_s: float | None = None   # server's pollIntervalMs, in seconds
    ttl_s: float | None = None             # server's ttlMs, in seconds (None: unknown or no expiry)
    created_at: float | None = None        # server's createdAt, epoch seconds


TASKS_EXT = "io.modelcontextprotocol/tasks"


def _field(obj: Any, *names: str) -> Any:
    """Read the first present field from a pydantic model, plain object or dict (camel or snake case)."""
    for n in names:
        if isinstance(obj, dict):
            if obj.get(n) is not None:
                return obj[n]
        else:
            v = getattr(obj, n, None)
            if v is not None:
                return v
    return None


def _epoch(v: Any) -> float | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, datetime):
        return v.timestamp()
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def timing_hints(st: Any) -> tuple[float | None, float | None, float | None]:
    """(poll_interval_s, ttl_s, created_at) from a task status. Field names are the extension's
    (pollIntervalMs, ttlMs, createdAt) and their snake_case forms, which FastMCP 4 uses for
    every wire field (its documented camelCase -> snake_case rename)."""
    pi = _field(st, "poll_interval_ms", "pollIntervalMs")
    ttl = _field(st, "ttl_ms", "ttlMs")
    created = _field(st, "created_at", "createdAt")
    try:
        pi_s = float(pi) / 1000.0 if pi is not None else None
    except (TypeError, ValueError):
        pi_s = None
    try:
        ttl_s = float(ttl) / 1000.0 if ttl is not None else None
    except (TypeError, ValueError):
        ttl_s = None
    return (pi_s if pi_s and pi_s > 0 else None, ttl_s if ttl_s and ttl_s > 0 else None, _epoch(created))


class ReattachUnsupported(UpstreamError):
    pass


def task_id_of(handle: Any) -> str:
    return str(getattr(handle, "task_id"))


async def poll(handle: Any) -> TaskPoll:
    """One poll of a ToolTask handle. Does NOT answer input requests (the daemon has no model)."""
    st = await handle.status()
    status = _field(st, "status")
    status = str(status if status is not None else st)
    message = _field(st, "status_message", "statusMessage")
    pi_s, ttl_s, created = timing_hints(st)
    hints = {"poll_interval_s": pi_s, "ttl_s": ttl_s, "created_at": created}
    if status == COMPLETED:
        try:
            res = await handle.result()
            value = res.data if isinstance(res, _Value) else normalize_result(res)
        except UpstreamToolError as e:
            return TaskPoll(status=FAILED, message=f"{type(e).__name__}: {e}", **hints)
        return TaskPoll(status=COMPLETED, message=message, result=value, **hints)
    if status == INPUT_REQUIRED:
        reqs = _field(st, "input_requests", "inputRequests")
        return TaskPoll(status=INPUT_REQUIRED, message=message, input_requests=_jsonable(reqs), **hints)
    if status in (FAILED, CANCELLED):
        err = _field(st, "error")
        if err is not None and not message:
            message = str(_field(err, "message") or err)
        return TaskPoll(status=status, message=message, **hints)
    return TaskPoll(status=WORKING, message=message, **hints)


async def cancel(handle: Any) -> None:
    await handle.cancel()


class AnswerUnsupported(UpstreamError):
    pass


def normalize_responses(responses: dict[str, Any]) -> dict[str, Any]:
    """Each input request key maps to an ElicitResult-shaped dict:
    {"action": "accept"|"decline"|"cancel", "content": {...}}. A bare content
    dict is wrapped as an accept."""
    out: dict[str, Any] = {}
    for key, val in (responses or {}).items():
        if isinstance(val, dict) and "action" in val:
            out[key] = val
        else:
            out[key] = {"action": "accept", "content": val if isinstance(val, dict) else {"value": val}}
    return out


def _wire() -> tuple[Any, Any]:
    """(fastmcp_tasks.client_models, mcp_types). Imported lazily so tests without FastMCP can
    substitute stand-ins (see tests/test_tasks_spec_alignment.py)."""
    import mcp_types  # noqa: WPS433
    from fastmcp_tasks import client_models  # noqa: WPS433

    return client_models, mcp_types


async def answer(client: Any, task_id: str, responses: dict[str, Any]) -> None:
    await prepare_answer(client, task_id, responses)()


def prepare_answer(client: Any, task_id: str, responses: dict[str, Any]) -> Callable[[], Awaitable[None]]:
    """Validate/build `tasks/update` without sending it; callers can claim its delivery separately."""
    responses = normalize_responses(responses)
    try:
        cm, mt = _wire()
    except ImportError as e:
        raise AnswerUnsupported(f"cannot send input to task {task_id}: fastmcp-tasks is not installed ({e})") from e
    request = cm.UpdateTaskRequest(params=cm.UpdateTaskRequestParams(task_id=task_id, input_responses=responses))
    session = client.session

    async def send() -> None:
        await monitor_session(client, session.send_request(request, mt.Result))

    return send


class TaskRef:
    """A handle to an existing upstream task, rebuilt from its id (e.g. after a daemon restart).

    Same surface poll()/cancel() use on a fastmcp_tasks ToolTask (status, result, cancel),
    sending `tasks/get` / `tasks/cancel` as fastmcp_tasks/client.py `_send_get` / `_send_cancel`
    do. status() returns the same ClientGetTaskResult a ToolTask's status() returns.
    result() reads the CallToolResult the spec inlines in a completed `tasks/get`.
    """

    def __init__(self, client: Any, task_id: str):
        self.client = client
        self.task_id = task_id
        self._last: Any = None

    async def status(self) -> Any:
        cm, _ = _wire()
        request = cm.GetTaskRequest(params=cm.GetTaskRequestParams(task_id=self.task_id))
        self._last = await monitor_session(self.client, self.client.session.send_request(request, cm.ClientGetTaskResult))
        return self._last

    async def result(self) -> _Value:
        st = self._last
        if st is None or _field(st, "status") != COMPLETED:
            st = await self.status()
        status = _field(st, "status")
        if status != COMPLETED:
            raise UpstreamError(f"task {self.task_id} is {status}, not completed")
        return _Value(tool_result_value(_field(st, "result")))  # raises UpstreamToolError on isError

    async def cancel(self) -> None:
        cm, mt = _wire()
        request = cm.CancelTaskRequest(params=cm.CancelTaskRequestParams(task_id=self.task_id))
        await monitor_session(self.client, self.client.session.send_request(request, mt.Result))


async def reattach(client: Any, task_id: str) -> TaskRef:
    """A handle for an existing task id: "a task ID is a durable handle... it can resume
    polling with the same ID" (SEP-2663). Sends nothing yet; the next poll does a `tasks/get`.
    Raises ReattachUnsupported only if fastmcp-tasks isn't installed."""
    try:
        _wire()
    except ImportError as e:
        raise ReattachUnsupported(
            f"cannot resume polling task {task_id}: fastmcp-tasks is not installed ({e})") from e
    return TaskRef(client, task_id)


def tool_result_value(res: Any) -> Any:
    """The value of a CallToolResult carried inline in a tasks/get response (model or dict).
    Raises UpstreamToolError for isError results, like normalize_result."""
    if res is None:
        return None
    if not isinstance(res, dict) and hasattr(res, "model_dump"):
        res = res.model_dump(mode="json", by_alias=True)
    if not isinstance(res, dict):
        return normalize_result(res)
    if res.get("isError") or res.get("is_error"):
        texts = [c.get("text", "") for c in res.get("content") or [] if isinstance(c, dict)]
        raise UpstreamToolError("upstream tool error: " + " ".join(t for t in texts if t))
    sc = res.get("structuredContent", res.get("structured_content"))
    if sc is not None:
        return sc["result"] if isinstance(sc, dict) and set(sc) == {"result"} else sc
    texts = [c.get("text") for c in res.get("content") or [] if isinstance(c, dict) and c.get("text") is not None]
    if texts:
        return texts[0] if len(texts) == 1 else texts
    return res


class _Value:
    """Wraps an already-normalized value so poll() passes it through unchanged."""

    def __init__(self, value: Any):
        self.data = value
        self.is_error = False


def _jsonable(x: Any) -> Any:
    if x is None:
        return None
    if hasattr(x, "model_dump"):
        return x.model_dump(mode="json")
    if isinstance(x, dict):
        return {k: _jsonable(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_jsonable(v) for v in x]
    return x if isinstance(x, (str, int, float, bool)) else str(x)
