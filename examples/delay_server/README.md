# delay-server

An MCP server that takes exactly as long as you tell it to. It exists so you
can test agents that use TaskParking against something slow, predictable and
free: no API tokens, no real coworkers, no flaky external services.

It is built with `taskparking-server`, so it is also a second reference
implementation of a TaskParking-compatible server, this time one meant to
be **hosted** rather than run as a local subprocess.

## Tools

| tool | what it does |
|---|---|
| `delay(seconds, payload?, callback_url?, callback_secret?)` | returns `payload` after `seconds` (MCP Task on Tasks-capable hosts) |
| `delay_until(at, payload?, callback_url?, callback_secret?)` | same, until ISO-8601 time `at` (UTC if no offset) |
| `start_delay(...)` / `start_delay_until(...)` | return a ticket immediately |
| `check_ticket(ticket_id)` | `{"status": "pending" \| "done" \| "failed", "result"?}` |
| `cancel_ticket(ticket_id)` | cancel a pending delay |
| `now()` | server time and `max_delay_s`, for computing `at` |

The result is `{"payload", "requested_at", "due_at", "completed_at", "late_by_s", "callback"?}`.

`callback_url` turns polling into push: when the delay ends the server
POSTs a `ticket.finished` event there, in the MCP Events webhook format
([convention level 3](../../docs/SERVER_CONVENTION.md#level-3-push-completion)).
Hand it the `callback` values from a TaskParking webhook park
(`callback_url` and `callback_secret`) and the park completes without
anyone polling; the POST is signed with that secret (Standard Webhooks).
A hosted copy (the Dockerfile sets `DELAY_CALLBACKS=strict`) only calls
back to https URLs on public addresses.

## Run it

Locally, HTTP on port 8080:

```bash
uv run python examples/delay_server/server.py
curl -s localhost:8080/healthz
```

Register it with an agent as an HTTP server, e.g. Claude Code:

```bash
claude mcp add --scope user --transport http delay-server http://127.0.0.1:8080/mcp
```

Because it is HTTP, TaskParking's daemon reaches the same instance your
agent used. Nothing is spawned, and tickets are shared trivially.

## Host it

Anything that runs a Docker image with a small persistent disk works. Two
ready-made configs:

- **Fly.io** (`fly.toml`): from the repo root,
  `fly launch --copy-config --no-deploy`, edit the app name,
  `fly volumes create delay_data --size 1`, `fly deploy`. Keep
  `auto_stop_machines = false`: a sleeping machine can't finish a delay on
  time.
- **Render** (`render.yaml`): connect the repo as a Blueprint. Use a paid
  instance for the same reason; the free tier sleeps.

Or plain Docker on any VPS:

```bash
docker build -f examples/delay_server/Dockerfile -t delay-server .
docker run -d --restart unless-stopped -p 8080:8080 -v delay-data:/data delay-server
```

Put TLS in front (Caddy, the platform's edge) and point agents at
`https://your-host/mcp`.

Environment variables: `MAX_DELAY_S` (default 86400), `MAX_PENDING`
(default 1000), `DELAY_DB`, `DELAY_CALLBACKS` (`strict` in the image), `HOST`, `PORT`,
`LOG_LEVEL`.

### Restarts

Tickets live in SQLite on the mounted disk. If the server restarts
mid-delay, the next `check_ticket` notices the old process is gone, claims
the ticket, and the `recover` hook finishes it at the original due time.
So a deploy during a 6-hour delay costs nothing.

### Abuse

This is a sleep-as-a-service endpoint, so cap it: `MAX_DELAY_S` and
`MAX_PENDING` are enforced per instance. If you publish a URL, expect to
add rate limiting at the edge.

## Public instance

If you host one for the community, put its URL here and in the top-level
README. Suggested limits for a shared instance: `MAX_DELAY_S=7200`,
`MAX_PENDING=500`.
