# Approval Desk

One MCP server, one SQLite database, two kinds of work:

- `request_approval(item)` queues a human decision and returns a ticket immediately.
  There is no native MCP Task for this tool. An operator can approve or reject it
  from a separate process, even while the MCP server is down.
- `build_summary(items, delay_s)` is server-managed work. It supports a direct
  call, native MCP Tasks, and the `start_build_summary` ticket entry point.
  The summary is safe to replay if its worker goes away.

Both ticket entry points use `check_ticket` and `cancel_ticket`. They support
opaque `continuation`, `ticket.finished` via MCP Events, and optional terminal
callbacks. A client sees only its own tickets; the owner key comes from the
verified token's subject, not a tool argument.

## Run locally

From the repository root, start the bearer-authenticated MCP server:

```bash
export APPROVAL_DESK_TOKEN="$(uv run python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export APPROVAL_DESK_DB="$HOME/.approval-desk/desk.sqlite"
uv run python -m examples.approval_desk.server serve --port 8080
```

In your MCP client, configure `approval-desk` at `http://127.0.0.1:8080/mcp`
with `Authorization: Bearer <your token>`. To let the TaskParking daemon poll
the same server, put this in its config (`uv run taskparking config path`):

```toml
[upstreams.approval-desk]
url = "http://127.0.0.1:8080/mcp"
headers = { Authorization = "Bearer ${APPROVAL_DESK_TOKEN}" }
```

Run the daemon with the same token in its environment. This loopback demo
configures one requester identity; people sharing the token share that
identity. Operator commands need access to the database file, not the bearer
token. Keep the database in a private directory.

For an MCP Events client, poll or subscribe to `ticket.finished` with
`{"ticket_id":"<ticket_id>"}`. To also accept Events webhook subscriptions,
start the server with `serve --port 8080 --events-webhooks`. The receiver
must answer the verification challenge at a public HTTPS endpoint. The
demo keeps these subscriptions in memory; subscribe again after restart.
Ticket callbacks requested with `callback_url` use the separate durable
outbox described below.

## Walk through a request

The server gives agents these instructions:

> Use `request_approval(item)` for a human decision. It starts an external
> ticket immediately; the desk operator resolves it separately, so don't
> wait in this turn. With TaskParking, park it with
> `wait_on={"kind":"ticket","server":"approval-desk","tool":"check_ticket","args":{"ticket_id":"<id from request_approval>"}}`.
> Without TaskParking, report that approval is pending and call
> `check_ticket` later.

1. Call `request_approval` with `{"item":"Publish the release notes"}`.
   It returns `status: "pending"` and a `ticket_id`. The server's MCP
   instructions tell agents to park it. Call TaskParking's `park`:

   ```json
   {
     "handoff": "Release notes are ready. If approved, publish them; otherwise report the denial.",
     "wait_on": {
       "kind": "ticket",
       "server": "approval-desk",
       "tool": "check_ticket",
       "args": {"ticket_id": "<ticket_id>"}
     }
   }
   ```

   Without TaskParking, tell the user the approval is pending and call
   `check_ticket` later. You can also send a `continuation` string when starting
   either ticket and verify that it comes back unchanged.
2. Resolve it in another terminal. Use `reject` instead of `approve` to
   produce a failed ticket with a denial reason.

   ```bash
   uv run python -m examples.approval_desk.server --db "$HOME/.approval-desk/desk.sqlite" resolve '<ticket_id>' approve
   ```

   The command prints the persisted result. If the ticket was already
   cancelled, a late decision cannot overwrite it. To see cross-process
   durability, stop the server before running `resolve` and then start it
   again with the same database and token.
3. Call `check_ticket` with the original ID. The approved ticket now returns
   `done` and `{"approved":true,"item":"Publish the release notes"}`. For the
   managed path, try `start_build_summary` with `{"items":["b","a"]}` and use the
   same check tool to see `{"count":2,"items":["a","b"]}`. Cancel a pending
   approval with `cancel_ticket`; you do not need a separate cancel tool.

## How the example is put together

`server.py` injects the `NewTicketContext` into `request_approval`. That tool
calls `await ticket.create(store.create_approval)`, which enforces the pending
limit and inserts the ticket and its approval row in one transaction. The
operator calls `Parkable.finish` or `Parkable.fail`; the store commits the
terminal ticket, the approval's state, and any outbox entry together.

The mounted server drains callbacks during its lifespan. An operator can
also run an out-of-process worker for one batch against the same database:

```bash
uv run python -m examples.approval_desk.server deliver --limit 20
```

Each attempt has a fenced lease. If a sender exits before settling an attempt,
another sender can reclaim it with the same webhook ID. Receivers can
deduplicate by that ID; a crash between sending and settling can cause a repeat.

## Conformance and store tests

```bash
uv run python -m examples.approval_desk.check
uv run pytest examples/approval_desk
```

`check.py` uses a temporary database and authenticated loopback server and
runs `taskparking check-server --json --continuation` for both ticket entry
points. Its separate fixture approver resolves exactly the first test
approval; the checker itself exercises cancellation and continuation on new
tickets. It checks Level 2 (including cancellation), not Events or callback
transport. The tests also exercise store transactions and the walkthrough:
start an approval, stop the server, resolve it from the command line, then
restart and read the outcome through both check and Events.
