# taskparking-server

Expose slow work as an MCP Task and as durable tickets with the same async
function. The library implements the [TaskParking ticket convention](https://github.com/AMR-/taskparking/blob/master/docs/SERVER_CONVENTION.md)
and runs independently of the TaskParking daemon.

`Parkable` provides:

1. A `task=True` tool (MCP Tasks extension, via fastmcp-tasks) for hosts
   that speak Tasks.
2. Ticket tools (`start_<name>`, `check_ticket`, `cancel_ticket`) backed by
   a SQLite store, for TaskParking's side-by-side path and for hosts with
   neither Tasks nor TaskParking (the model polls `check_ticket` itself).
3. Signed callbacks (convention level 3): `start_<name>` takes
   `callback_url` and `callback_secret`, and when the ticket finishes a
   `ticket.finished` event is POSTed there in the MCP Events webhook format
   (Standard Webhooks signature, retries, https and public addresses only
   by default).
4. The `ticket.finished` event type (MCP Events extension, via
   fastmcp-events): Events-capable clients subscribe with `{"ticket_id"}`
   by poll or push, or by webhook if you pass
   `events=EventsExtension(webhooks=WebhookDelivery(...))`.
5. `TASKPARKING_WATCHER=1` handling: a helper to fail fast instead of
   prompting when TaskParking's daemon is the caller.

If an external queue or database already manages your work, implement the
ticket convention against that store and use the callback and event helpers directly:
`send_ticket_callback(url, secret, check_response, finished_at)` when a
ticket finishes, and `add_ticket_events(events_extension, store)` with a
`store` that implements `FinishedTickets` (`finished_head()` and
`finished_after(ticket_id, cursor, limit)`).

```python
from fastmcp import FastMCP
from taskparking_server import Parkable

mcp = FastMCP("ExpertDesk")
parkable = Parkable(mcp, store_path="~/.expert-desk/tickets.sqlite")

@parkable.tool()
async def ask_expert(question: str) -> str:
    ...  # takes hours; return the answer
```

Tickets record which process owns them and are refreshed by a heartbeat,
so TaskParking's daemon instance of your server never fails a ticket that
your agent's instance is still working on. If the owner dies, the next
`check_ticket` from another instance claims the ticket and calls your
`recover` hook (or re-runs it with `rerun_on_restart=True`).

See the [server library guide](https://github.com/AMR-/taskparking/blob/master/docs/USAGE.md#9-for-mcp-server-authors-taskparking-server)
or use [`taskparking check-server`](https://github.com/AMR-/taskparking/blob/master/docs/SERVER_CONVENTION.md#checking-a-server)
to verify an implementation.
