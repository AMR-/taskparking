# taskparking-server

Give slow MCP tools durable tickets, whether work runs in the server or in
an external worker. `Parkable` implements the
[TaskParking ticket convention](https://github.com/AMR-/taskparking/blob/master/docs/SERVER_CONVENTION.md)
without requiring the TaskParking daemon.

## Managed work

```python
from fastmcp import FastMCP
from taskparking_server import Parkable

mcp = FastMCP("Reports")
parkable = Parkable(mcp, store_path="~/.reports/tickets.sqlite")

@parkable.tool()
async def summarize_report(report_id: str) -> str:
    return await build_summary(report_id)  # your slow operation
```

This registers `summarize_report` as a direct tool with native MCP Tasks
enabled by default, plus `start_summarize_report` and the shared
`check_ticket` and `cancel_ticket` tools. Native Tasks are Docket jobs:
they are separate from tickets and don't share IDs, results, or cancellation.
Managed tickets carry a worker lease and heartbeat. A check can take over
an orphaned ticket and invoke `recover` or, if opted in and the inputs can
be replayed, rerun the tool.

## External work

Use `external()` when a queue or another service runs the work:

```python
from taskparking_server import NewTicketContext

@parkable.external(start_name="start_export")
async def export(dataset: str, *, ticket: NewTicketContext) -> None:
    record = await ticket.create()
    await enqueue_export(dataset, ticket_id=record.id)  # your queue adapter

# Later, in the worker, using a Parkable backed by the same ticket store:
async def export_ready(ticket_id: str, download_url: str) -> None:
    await parkable.finish(ticket_id, result={"download_url": download_url})
```

Commit before a worker can report completion, or pass an async
`custom_creator(record: NewTicket, *, max_pending: int | None) -> Ticket` to
`await ticket.create(custom_creator)` if your backend can commit the ticket
and enqueue work in one transaction. `ticket.callback` is the destination
the caller supplied, or `None`. `create(callback=CallbackTarget(url, secret))`
replaces it after the same `CallbackPolicy` check. `create(finished={"result": ...})`
or `finished={"error": "..."}` creates the ticket and then settles it, so
the start reply can include `result` or `error`. If the handler doesn't
call `create()`, `Parkable` creates the ticket after the handler returns
successfully.

External tools don't register native Tasks and have no worker leases or
automatic recovery. Use `await parkable.fail(ticket_id, error=...)` when
work fails, and supply `on_cancel` to let the backend handle cancellation.
Optional `extra(record)` fields are snapshotted at completion and cannot
overwrite convention fields.

## Storage and delivery

Pass `store=...` to inject an async `TicketStore`, or `store_path=...` to
use `SQLiteTicketStore` (the default). Managed tools require
`LeasedTicketStore`; `MemoryTicketStore` is useful for tests, not for
sharing tickets across processes. Set `check_name` and `cancel_name` to
change the shared tool names.

Both styles support signed start-tool callbacks and the optional MCP
`ticket.finished` event. `Parkable` saves callback work with the terminal
ticket and retries according to `CallbackPolicy`, with the same `webhook-id`
across attempts. The FastMCP lifespan runs the outbox worker, or you can
set `auto_deliver=False` and call `await parkable.deliver_pending(limit=...)`
explicitly. Delivery can repeat and ultimately fail; it never rewrites
the ticket outcome.
Event subscribers can poll or receive push, or use webhooks if you pass
`events=EventsExtension(webhooks=WebhookDelivery(...))`.

If you're implementing the convention without `Parkable`, you can still
call `send_ticket_callback` and register `add_ticket_events` against an
async `FinishedTickets` source. On an authenticated server, provide a
scoped visibility lookup. Use `require_noninteractive` before prompting
when the server may run under `TASKPARKING_WATCHER=1`.

See the [server library guide](https://github.com/AMR-/taskparking/blob/master/docs/USAGE.md#9-for-mcp-server-authors-taskparking-server)
or use [`taskparking check-server`](https://github.com/AMR-/taskparking/blob/master/docs/SERVER_CONVENTION.md#checking-a-server)
to verify an implementation.
