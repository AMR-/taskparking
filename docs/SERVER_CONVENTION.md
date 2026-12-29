# TaskParking ticket convention (v1.2)

A start tool returns a ticket immediately; a check tool reports the eventual
outcome. This lets an MCP client start slow work without keeping the original
request open. Implement the protocol against your own store or use the
[`taskparking-server` helper](../packages/taskparking-server/).

To check a server against this page:

```bash
uv run taskparking check-server <name-or-url> --start <tool> --args '<json>'
```

See [Checking a server](#checking-a-server).

- [Roles](#roles)
- [Levels](#levels)
- [Level 1: tickets (required)](#level-1-tickets-required)
- [Level 2: cancel](#level-2-cancel)
- [Level 3: push completion](#level-3-push-completion)
- [Level 4: MCP Tasks](#level-4-mcp-tasks)
- [Continuation (v1.1, optional)](#continuation-v11-optional)
- [The ticket.finished event (v1.2, optional)](#the-ticketfinished-event-v12-optional)
- [Operational rules](#operational-rules)
- [Telling agents about it](#telling-agents-about-it)
- [Checking a server](#checking-a-server)
- [Versioning](#versioning)

## Roles

- **The server** does slow work (asks a human, runs a job, waits for data)
  and hands out tickets. It follows this page.
- **The client** is the agent's side: TaskParking, or simply an agent
  polling by itself. It holds the ticket and asks whether it's done.

The server never needs to know whether TaskParking exists. A server that
follows Level 1 works with every MCP host: with TaskParking the agent can
stop and be resumed; without it, the agent (or the user, later) calls the
check tool itself.

## Levels

| level | what | required |
|---|---|---|
| 1 | start tool returns a ticket; check tool reports status and result | **yes** |
| 2 | cancel tool | recommended |
| 3 | `callback_url` (+ `callback_secret`): the server POSTs a signed `ticket.finished` event when done | optional |
| 4 | the same work also offered as an MCP Task (`task=true`) | optional |

## Level 1: tickets (required)

### Start tool

Any tool that begins slow work and returns immediately (well within a
tool-call timeout; aim for under 5 seconds). Name it whatever you like;
`start_<verb>` is a good convention.

It returns a JSON object (structured content):

| field | type | required | meaning |
|---|---|---|---|
| `ticket_id` | string | **yes** | opaque id, 1–128 characters from `A–Z a–z 0–9 . _ : -` |
| `status` | string | **yes** | `"pending"`, or `"done"` / `"failed"` if it finished instantly |
| `check_tool` | string | recommended | name of the check tool (default assumption: `check_ticket`) |
| `poll_interval_s` | number | recommended | how often a client should check, in seconds (≥ 1) |
| `eta_s` | number | optional | best guess at seconds until done |
| `result` | any | when `status` is `done` | the result |
| `hint` | string | optional | text for the model, e.g. how to park this ticket |
| `continuation` | string | if the caller sent one | echoed back; see [Continuation](#continuation-v11-optional) |

```json
{"ticket_id": "T-8f2c19ab", "status": "pending", "check_tool": "check_ticket", "poll_interval_s": 30}
```

### Check tool

Takes the ticket id and reports where it stands. Default name
`check_ticket`, argument `ticket_id`. (Clients are told the tool name and
arguments when they park, so other names work; the defaults just make
life easier.)

| field | type | required | meaning |
|---|---|---|---|
| `status` | string | **yes** | exactly one of `"pending"`, `"done"`, `"failed"` |
| `result` | any | when `done` | the result; any JSON |
| `error` | string | when `failed` | human-readable reason |
| `ticket_id` | string | recommended | echo of the id |
| `continuation` | string | if the start call had one | returned verbatim (v1.1) |

```json
{"status": "done", "ticket_id": "T-8f2c19ab", "result": {"answer": "Use the release workflow.", "answered_by": "priya@example.com"}}
```

Rules:

1. **Status values are exactly `pending`, `done`, `failed`.** TaskParking
   tolerates synonyms (`completed`, `error`, …), but other clients may
   not. "Nobody knew the answer" is `done` with that in the result, or
   `failed` with an `error`; pick one and document it.
2. **Unknown ticket ids return `status: "failed"`** with an `error`
   (preferred), or an MCP tool error. Never `pending`: a client would poll
   a ticket that doesn't exist until it expires.
3. **Checking never starts a new ticket.** It may reconcile an abandoned
   pending ticket or reattach to its work. A check must not repeat live
   work or change a terminal result.
4. **Terminal states are final.** Once `done` or `failed`, a ticket stays
   that way with the same result, for at least 7 days (TaskParking's
   default park lifetime).
5. **Tickets are durable.** The check tool must give the right answer from
   a *different process* than the one that started the work, and after a
   restart. (TaskParking's daemon may run its own instance of your server,
   and a ticket can outlive the agent session that created it.)
6. **Don't return `pending` forever.** If the work can no longer finish
   (its worker died, a deadline passed), move the ticket to `failed`.

### Ticket ownership and visibility

Generate opaque IDs with at least 128 random bits. On a shared server an
ID is not authorization: bind it to a verified caller when created and
require that owner for check, cancel and every Events read. Respond to
other callers as you would for an unknown ticket. For hosted chat products,
consider a separate owner-scoped way to find tickets without the ID.

For `Parkable` on a shared server, configure both FastMCP authentication
and `ticket_principal=resolve_owner`. This callable receives a verified
FastMCP `AccessToken` and returns a stable, provider-namespaced owner key
(or `None` to deny). Choose the key according to your provider; don't use
the bearer token, a caller-supplied argument, or an OAuth client ID that
multiple people share. Use the same owner mapping for every replica and
make sure TaskParking checks with the same principal that started the
ticket. Authenticated requests without a resolver cannot access tickets.
Legacy rows without a principal stay local-only and aren't assigned to the
first authenticated caller who checks them.

An unauthenticated `Parkable` without a resolver is for a trusted local
server. Every client of that server shares the local namespace; don't put
it behind a public proxy. Generated start tools check the source tool's
access and visibility on the FastMCP server where `Parkable` registers them.
If you mount the tools on another server or use route-specific middleware,
apply corresponding policies to both MCP tool names there.

## Level 2: cancel

`cancel_ticket(ticket_id)` asks the server to stop the work. It returns
`{"cancelled": true}` when the worker observed cancellation and the ticket
is now `failed` (with an `error` saying it was cancelled). `Parkable`
returns `{"cancelled": false}` for a terminal or unknown ticket. Managed
cancellation may add `"cancellation_requested": true` while the worker is
still stopping. For an external ticket, supply an `on_cancel` handler that
can cancel the backend job. Check again for the outcome; stopping a Python
task doesn't guarantee cancellation of external jobs.

## Level 3: push completion

The start tool accepts optional `callback_url` and `callback_secret`
arguments. When the ticket becomes terminal, the server POSTs one
`ticket.finished` event to `callback_url`, in the MCP Events webhook format
([SEP-3415](https://modelcontextprotocol.io), "Webhook event delivery"):

```json
{"eventId": "T-8f2c19ab", "name": "ticket.finished", "timestamp": "2026-12-08T10:00:00Z",
 "data": {"status": "done", "ticket_id": "T-8f2c19ab", "result": {"answer": "..."}}, "cursor": null}
```

- `data` is exactly what the check tool returns (`status`, `result` /
  `error`, `ticket_id`, and `continuation` if the start call had one).
  `eventId` is the ticket id.
- `callback_secret` is a Standard Webhooks secret: `whsec_` and the base64
  of 24 to 64 random bytes, made by the caller. Reject any other value.
  With a secret, sign the POST like an Events webhook delivery:
  `webhook-id` (a random `msg_…` id, the same on every retry),
  `webhook-timestamp` (Unix seconds, fresh on every attempt),
  `webhook-signature: v1,<base64 HMAC-SHA256(key, id + "." + timestamp + "." + body)>`
  where `key` is the decoded secret, plus `X-MCP-Subscription-Id: ticket:<ticket_id>`.
  Without a secret, send the same body unsigned (the URL is then the only
  credential).
- `Content-Type: application/json`. Keep the body under 256 KiB; if the
  result is bigger, the caller reads it with the check tool.
- Only `https` URLs, and only to globally routable addresses: resolve the
  host when sending, refuse private and loopback addresses, connect to the
  address you checked, and never follow redirects. (Allow `http` and local
  addresses only as a development setting.)
- Retry on network errors, `408`, `425`, `429` and `5xx` with backoff, a few
  times within about 15 minutes. Don't retry other `4xx`: `410` means the
  receiver already has it or no longer wants it.
- Push is in addition to the check tool, never instead of it.

`Parkable` queues callbacks in an outbox as part of committing a terminal
ticket, including cancellation. With durable storage, pending callbacks can
be retried across restarts within the delivery policy. An attempted delivery
may repeat with the same `webhook-id`; delivery success is not part of the
ticket outcome. Check the ticket if a callback is missed. Keep the database
directory private to the server user: callback URLs and secrets are stored
unencrypted while needed. Clearing delivery fields does not erase historical
bytes from backups or SQLite sidecars.

A TaskParking client creates a webhook park; its reply has
`callback: {"callback_url": ..., "callback_secret": ...}` to pass straight
to the start tool. The park then completes without polling. The receiver
unwraps the check response for a plain webhook park; an Events park
preserves the occurrence itself, whether it arrives by replay or by
signed delivery. The receiver also answers the Events `verification`
challenge, so a server may verify the URL before its first delivery.

This is the Events webhook format registered a different way: through the
start tool's arguments, over the caller's own signed-in connection, for one
event. A server that also offers `events/subscribe` for `ticket.finished`
(below) sends the same body. `taskparking_server.callbacks.send_ticket_callback`
implements the POST and retry policy for any server. When called directly,
it does not persist deliveries; use your own outbox if you need retries
across restarts.

## Level 4: MCP Tasks

Offer the same work as a tool that supports the MCP Tasks extension
(`io.modelcontextprotocol/tasks`), so hosts that implement Tasks can use
it natively. Keep the ticket tools too: most hosts don't implement Tasks
yet. If you offer both, a task and a ticket for the same work should
report the same outcome.

`Parkable` installs Tasks and Events by default. For either, pass a
configured, unregistered extension instance to `tasks=` or `events=`,
or pass `False` to skip installing it. Duplicate explicit registrations
fail at setup. Both extension packages are dependencies even when a
server disables their features. Only managed `@parkable.tool()` tools
support native Tasks; an external start tool is ticket-only. Native Docket
Tasks and tickets are separate executions, not two views of the same job.

## Continuation (v1.1, optional)

A caller that has no TaskParking (and so nowhere to keep its own state)
can hand the server a note to give back later. The start tool accepts an
optional `continuation` argument: any string up to 16 KB (often JSON or a
short handoff note). The server:

- stores it with the ticket, **verbatim**, and never interprets it;
- echoes it in the start reply, every check-tool response for that ticket
  and the Level 3 callback body;
- never shows another user's continuation (it's as private as the result).

TaskParking itself doesn't need this (it keeps the handoff note in the
park), but it accepts callback bodies that carry it. `taskparking-server`
supports it automatically: every `start_<name>` tool gets an optional
`continuation` parameter (unless your tool already has a parameter of that
name), and `current_ticket()` gives a background run its ticket, so you
can include `ticket_id` and `continuation` in your own callbacks.

Check it with `taskparking check-server ... --continuation`.

## The ticket.finished event (v1.2, optional)

Servers that offer the MCP Events extension can also publish the
`ticket.finished` event type, so Events-capable clients can wait for a
ticket without polling the check tool:

- Subscription arguments: `{"ticket_id": "<id>"}` (required). Return only
  that ticket's event and apply the same ownership check as `check_ticket`.
- One occurrence per ticket, when it becomes terminal: `eventId` is the
  ticket id, `data` is the check-tool response.
- Offer poll at least; push and webhook as your server supports them.
- Cursors are positions in an event stream; treat them as opaque and reuse
  them only for the same ticket. As with every Events
  subscription, a new one starts "from now": clients subscribe, then check
  the ticket once in case it finished first.

`taskparking-server` registers it automatically unless Events are disabled.
The reader runs as the caller for poll and push. For webhook delivery,
`fastmcp-events` restores the verified subscriber claims but supplies an
empty bearer token. Use the claims to resolve the ticket owner. A server
that publishes Events directly implements async `FinishedTickets` methods
(`finished_head()` and `finished_after(ticket_id, cursor, limit)`) and calls
`add_ticket_events(events_extension, your_store)`. On an authenticated
server, pass `scoped=True` and an async `lookup` that enforces the same
visibility as the check tool.

## Operational rules

- **No interaction when `TASKPARKING_WATCHER=1`.** When TaskParking's
  daemon starts your server (stdio), it sets this variable. Nobody is
  watching: never open a browser or prompt. If credentials are missing,
  fail fast with an authentication error. `require_noninteractive()` raises
  `NonInteractiveError`; inside a `Parkable` background operation this
  becomes a terminal failed ticket, not an interactive prompt.
- **Recover safely.** `Parkable` takes over an abandoned managed ticket
  only if its observed worker and heartbeat still match. A recovery hook
  must call `await parkable.finish(ticket.id, result=...)` or
  `await parkable.fail(ticket.id, error=...)` under the new lease, or hand
  off one unstarted coroutine via `run_in_background(ticket, coro)` before
  returning. Automatic
  `rerun_on_restart=True` is opt-in and limited to snapshots whose bound
  arguments are JSON values: null, booleans, strings, numbers (finite),
  lists and objects with string keys. Older or typed snapshots, such as
  `datetime` or tuple arguments, need a recovery hook. Keep the tool's
  signature and input contract compatible with its stored snapshots.
  Use reattachment or idempotent work: a lease fences the local result,
  not an external side effect from an unreachable worker. External
  tickets have no lease or takeover; their backend is responsible for
  reporting a terminal result.
- **Start tools must be fast.** Do the slow part after returning the
  ticket.
- **Results are data.** Clients show results to models labelled as
  untrusted. Keep instructions out of results.

## Telling agents about it

Agents decide to park from what they read. In your server's
`instructions` and tool descriptions, say that the work is slow, which
tool starts it, and that the result should be parked. For example:

> Answers take hours. Call `start_ask_expert` to get a ticket. Don't wait:
> if you have TaskParking, park the ticket with
> `{"kind": "ticket", "server": "<this server>", "tool": "check_ticket", "args": {"ticket_id": "..."}}`;
> otherwise tell the user it's pending and check later with `check_ticket`.

## Checking a server

`taskparking check-server` connects to a server, starts a ticket, and polls
it to the end. It checks the ticket behavior listed below, but doesn't
exercise the optional Events support. It never needs the daemon.

```bash
# a server your agents already have configured, by name
uv run taskparking check-server delay-server --start start_delay --args '{"seconds": 3, "payload": {"x": 1}}'

# a URL
uv run taskparking check-server https://expert-desk.example.com/mcp \
  --start start_ask_expert --args '{"question": "test question"}' --timeout 600

# a stdio command
uv run taskparking check-server "python examples/hello_long_running_task_agent/server.py" \
  --start start_ask_expert --args '{"question": "how do deploys work", "delay_s": 2}'
```

Options: `--check TOOL` (default: the start reply's `check_tool`, else
`check_ticket`), `--cancel TOOL` (default `cancel_ticket` if listed),
`--timeout SECONDS` (default 120), `--skip-cancel`, `--continuation`
(also check the optional v1.1 field), `--json`.

What it checks:

| check | level | rule |
|---|---|---|
| start tool returns quickly | 1 | under 10 s |
| ticket shape | 1 | `ticket_id` valid, `status` canonical |
| check tool listed | 1 | named in `check_tool` or `check_ticket` exists |
| polling reaches a terminal state | 1 | within `--timeout` |
| status values canonical | 1 | only `pending` / `done` / `failed` (synonyms are warnings) |
| `done` has `result`; `failed` has `error` | 1 | |
| terminal state is stable | 1 | two more checks give the same answer |
| unknown ticket → failed | 1 | never `pending` |
| cancel works | 2 | a second ticket cancelled → `failed`; cancel is idempotent |
| `poll_interval_s` sensible | 1 | ≥ 1 if given (warning) |
| continuation echoed | opt | with `--continuation`: start accepts it, check returns it verbatim (doesn't affect the level) |

Durability across processes (rule 5) can't be proven from outside; the
checker reminds you to test it by restarting your server mid-ticket.

Use `--json` in your server's CI.

## Versioning

This is v1.2. v1.1 added the optional `continuation` field. v1.2 changed
the level 3 callback to the MCP Events webhook format (adding
`callback_secret`) and added the optional `ticket.finished` event type.
TaskParking's receiver still accepts the older level 3 body (the bare
check-tool response, optionally signed with `X-TaskParking-Signature`). Additive changes (new optional fields) keep
the major version. Clients must ignore fields they don't know. A breaking
change would become v2, and servers would advertise it in their
`instructions`.
