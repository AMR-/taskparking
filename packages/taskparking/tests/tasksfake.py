"""Stand-ins for the upstream side of tasks/get, tasks/update and tasks/cancel, for tests without FastMCP.

`install(monkeypatch, d, session)` swaps in:
  - tasks_adapter._wire -> simple request classes shaped like fastmcp_tasks.client_models
    (GetTaskRequest(params=GetTaskRequestParams(task_id=...)) and friends);
  - d.upstream.client -> a client whose `.session` is `session`.
FakeSession records each request as (method, params) using the spec's wire names.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from taskparking import tasks_adapter


class _Params:
    def __init__(self, task_id: str, input_responses: dict[str, Any] | None = None):
        self.task_id = task_id
        self.input_responses = input_responses


class _Req:
    method = ""

    def __init__(self, params: _Params):
        self.params = params


class GetTaskRequest(_Req):
    method = "tasks/get"


class UpdateTaskRequest(_Req):
    method = "tasks/update"


class CancelTaskRequest(_Req):
    method = "tasks/cancel"


class ClientGetTaskResult:
    pass


class Result:
    pass


client_models = SimpleNamespace(
    GetTaskRequest=GetTaskRequest, GetTaskRequestParams=_Params,
    UpdateTaskRequest=UpdateTaskRequest, UpdateTaskRequestParams=_Params,
    CancelTaskRequest=CancelTaskRequest, CancelTaskRequestParams=_Params,
    ClientGetTaskResult=ClientGetTaskResult,
)
mcp_types = SimpleNamespace(Result=Result)


class Status:
    """What tasks/get returns (attribute names as on fastmcp_tasks' ClientGetTaskResult)."""

    def __init__(self, status: str, **kw: Any):
        self.status = status
        self.status_message = None
        for k, v in kw.items():
            setattr(self, k, v)


class FakeSession:
    def __init__(self, *statuses: Status):
        self.statuses = list(statuses)
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.on_update = None  # optional callback(responses)

    async def send_request(self, request: Any, result_type: Any) -> Any:
        params = {"taskId": request.params.task_id}
        if request.params.input_responses is not None:
            params["inputResponses"] = request.params.input_responses
        self.sent.append((request.method, params))
        if request.method == "tasks/get":
            assert result_type is ClientGetTaskResult
            return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        assert result_type is Result
        if request.method == "tasks/update" and self.on_update:
            self.on_update(request.params.input_responses)
        return Result()

    def methods(self) -> list[str]:
        return [m for m, _ in self.sent]


def install(monkeypatch: Any, d: Any, session: FakeSession) -> None:
    monkeypatch.setattr(tasks_adapter, "_wire", lambda: (client_models, mcp_types))
    client = SimpleNamespace(session=session)

    async def fake_client(name: str) -> Any:
        return client

    monkeypatch.setattr(d.upstream, "client", fake_client)
