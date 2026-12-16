# delay-server

A reference MCP server that returns a payload after a requested delay.
Use it to test ticket polling, MCP Tasks, and signed callbacks without
calling an external service. It runs locally or in a container.

## Tools

| tool | what it does |
|---|---|
| `delay(seconds, payload?)` | returns `payload` after `seconds` (MCP Task on Tasks-capable hosts) |
| `delay_until(at, payload?)` | same, until ISO-8601 time `at` (UTC if no offset) |
| `start_delay(...)` / `start_delay_until(...)` | return a ticket immediately; accept optional `continuation`, `callback_url` and `callback_secret` |
| `check_ticket(ticket_id)` | `{"status": "pending" \| "done" \| "failed", "result"?}` |
| `cancel_ticket(ticket_id)` | cancel a pending delay |
| `now()` | server time and `max_delay_s`, for computing `at` |

The result is `{"payload", "requested_at", "due_at", "completed_at", "late_by_s"}`.

Only ticket starts accept callbacks. After committing a ticket as done
or failed (including cancellation), the server attempts a `ticket.finished`
POST with the same data as `check_ticket`, in the MCP Events webhook format
([convention level 3](../../docs/SERVER_CONVENTION.md#level-3-push-completion)).
Hand it the `callback` values from a TaskParking webhook park
(`callback_url` and `callback_secret`) and the park completes without
anyone polling if delivery succeeds; the POST is signed with that secret
(Standard Webhooks). Delivery is best effort; the ticket result does not
include a delivery receipt and is unchanged if a callback is missed.
The default `DELAY_CALLBACKS=strict` permits only HTTPS callbacks to
public addresses. For a trusted local server and a loopback receiver,
explicitly set `DELAY_CALLBACKS=local`.

## Run it

Locally, HTTP on loopback port 8080:

```bash
uv run python examples/delay_server/server.py
curl -s localhost:8080/healthz
```

Register it with an agent as an HTTP server, e.g. Claude Code:

```bash
claude mcp add --scope user --transport http delay-server http://127.0.0.1:8080/mcp
```

Register the same URL with the agent and TaskParking so both reach the
same ticket store. TaskParking can discover the URL from the agent's MCP
configuration.

For local Docker on Linux:

```bash
docker build -f examples/delay_server/Dockerfile -t delay-server .
docker run --network host -v delay-data:/data delay-server
```

## Adapt it for a shared service

The bundled entry point is local-only. Do not put an unauthenticated
loopback instance behind a public proxy. A shared deployment needs a custom
entry point that calls `create_server(auth=..., ticket_principal=...)` and
then `run_http(server, tickets)`. Configure a FastMCP verifier you operate
and a stable, namespaced owner key for each authorized caller; see
[ticket ownership](../../docs/SERVER_CONVENTION.md#ticket-ownership-and-visibility).
The agent and TaskParking must authenticate as the same owner.

Set `HOST=0.0.0.0` and `DELAY_PUBLIC=1` only after wiring those choices,
keep strict callbacks, and terminate TLS. The included Fly.io and
Render files are templates for an authenticated deployment and will not
bring up a public instance with the stock entry point. Use a persistent
disk and an instance that does not sleep if delay timing matters.

Environment variables: `MAX_DELAY_S` (default 86400), `MAX_PENDING`
(default 1000), `DELAY_DB`, `DELAY_CALLBACKS` (default `strict`), `HOST`
(default `127.0.0.1`), `PORT` (default 8080), `DELAY_PUBLIC`, `LOG_LEVEL`.

### Restarts

Tickets live in SQLite on the mounted disk. If the server restarts
mid-delay, the next `check_ticket` can reclaim the ticket and the recovery
hook uses its original due time. For a callback still pending during restart,
use the check tool to confirm the outcome. When upgrading an existing deployment,
stop all old demo workers before starting the new version. On startup it moves
pending legacy callbacks to the helper's delivery fields and removes the old
callback arguments from ticket rows.

### Resource limits

`MAX_DELAY_S` limits the duration of a call. `MAX_PENDING` limits pending
tickets across instances sharing one SQLite database; it does not limit
direct or MCP Tasks calls. Abandoned tickets still count until a check
recovers them and they reach a terminal state. Apply proxy concurrency and
rate limits on shared deployments.
