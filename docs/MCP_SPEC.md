# TaskParking and the MCP specification

**The MCP specification now says how a server hands back slow work and how
it reports that something happened. It deliberately leaves the next step to
the app the agent runs in: keeping track while the agent is gone, waking the
right agent, and telling the person. TaskParking is that next step, for the
agents that don't do it yet and across all of them once they do. It also
ships the server side, so you can make your own MCP server parkable.**

> Status words on this page: **shipped** is in the current release;
> **planned** is agreed and not built yet. "The spec" means the official
> Model Context Protocol specification and its official extensions, as
> published by the MCP project (checked December 2026).

- [What the spec covers, and what it leaves to the host](#what-the-spec-covers-and-what-it-leaves-to-the-host)
- [Where hosts are today](#where-hosts-are-today)
- [How TaskParking lines up with the spec](#how-taskparking-lines-up-with-the-spec)
- [Beyond the spec: useful even when every host supports it](#beyond-the-spec-useful-even-when-every-host-supports-it)
- [Two packages: the agent side and the server side](#two-packages-the-agent-side-and-the-server-side)
- [Where we differ from the spec, and why](#where-we-differ-from-the-spec-and-why)
- [What we track next](#what-we-track-next)

## What the spec covers, and what it leaves to the host

| Spec piece | What it defines | What it leaves to the host |
|---|---|---|
| **Core, 2026-07-28** | Stateless request/response MCP; state across calls is a handle a tool returns and the model passes back | — |
| **Tasks extension** (`io.modelcontextprotocol/tasks`, SEP-2663) | A tool call can return a durable task id; the client polls `tasks/get`, answers questions with `tasks/update`, cancels with `tasks/cancel`; the server suggests `pollIntervalMs` and a lifetime `ttlMs` | Keeping the id while the agent isn't running; noticing completion; getting the agent going again |
| **Events extension** (`io.modelcontextprotocol/events`, SEP-3415, Beta) | A server tells a client that something happened: by poll, push, or signed webhook; subscriptions, callback verification, signatures | Whether and how the event reaches the model. The spec says this is an application concern and does not prescribe it |

The Events spec even lists the missing piece as an open question: a standard
"task updated" event, so that a client that started a task and disconnected
learns it finished ("kick off a long job, close the laptop, get notified
when done"). That is not in the spec today.

## Where hosts are today

From public sources in October 2026: Claude Code, Cursor and OpenCode
support neither Tasks nor Events; Codex has no Tasks; ChatGPT accepts
Events as webhooks in its Work chats but doesn't declare Tasks. The MCP
project's own extension support matrix lists no client with Tasks support.
Hosts will catch up; TaskParking works now, and keeps working after.

## How TaskParking lines up with the spec

| Spec feature | TaskParking, agent side | taskparking-server, server side |
|---|---|---|
| 2026-07-28 core | **Shipped**, through FastMCP 4 (local front and hosted connector) | **Shipped**, through FastMCP 4 |
| Tasks: start, poll `tasks/get`, result inline | **Shipped**: `call` declares the extension per request, polls, wakes the agent with the result | **Shipped**: `Parkable` tools run as Tasks (fastmcp-tasks) |
| Tasks: `pollIntervalMs` | **Shipped**: never polls faster than the server asks | (FastMCP) |
| Tasks: `ttlMs` | **Shipped**: a park never outwaits the task; expiry says why | (FastMCP) |
| Tasks: `input_required` → `tasks/update` | **Shipped**: the agent is woken with the question and answers with `answer` | (FastMCP) |
| Tasks: `tasks/cancel` | **Shipped** (`cancel_parked`) | (FastMCP) |
| Tasks: resume polling by id after a restart | **Shipped**: the daemon keeps polling the stored task id; `answer` and cancel still work | (FastMCP) |
| Events: poll delivery | **Shipped**: event parks poll from "now", at the server's `nextPollMs` or slower; the laptop relay polls its job events when push isn't available | **Shipped**: a `ticket.finished` event type, read from the ticket store (fastmcp-events) |
| Events: push delivery | **Shipped** for the laptop relay (`taskparking.relay_job` on the hosted connector). Event parks don't use push (one open request per park) | **Shipped** (fastmcp-events) |
| Events: webhook delivery (subscribe, verify, sign, retry) | **Shipped**, opt-in: an event park subscribes by webhook when the server offers it and this TaskParking has a public https receiver; the receiver verifies signatures and answers the verification challenge, the daemon renews before `refreshBefore` and unsubscribes when done | **Shipped** when you pass `WebhookDelivery` (fastmcp-events does subscriptions, verification, signing, retries and the address rules) |
| Events: wait for any event | **Shipped**: `wait_on {"kind": "event", "server", "name", "arguments"}` completes on the first matching event ("wake me when the build for acme/api finishes") | — |
| Events: receiver discovery (`/.well-known/mcp-webhook-receiver.json`) | **Shipped**: both receivers publish `{"receivers": ["/webhook/"]}` | — |

Agents and hosts that don't support Tasks can still use servers that do:
they call TaskParking's `call` tool, and TaskParking speaks Tasks to the
server on their behalf.

## Beyond the spec: useful even when every host supports it

- **A handoff note with every park.** The spec keeps a task id; TaskParking
  also keeps what the agent was doing and what to do next, so a new chat, a
  different agent or a person can carry on.
- **One list across platforms.** A person's parks from Copilot Studio,
  ChatGPT and their laptop agents in one place ("what's waiting for me?").
- **Waking agents that aren't running.** Resume a Claude Code, Codex or
  OpenCode session; start a Copilot Studio agent through Power Automate;
  trigger a ChatGPT workspace agent. Each wake happens exactly once.
- **Telling people.** Desktop, Slack, webhooks, and email or Teams through
  routes you choose, after every wake attempt; messages point to the work
  and never contain the result.
- **Waiting on things that aren't MCP.** Timers, and any system that can
  POST to a URL.
- **Servers without Tasks or Events.** A small ticket convention (start a
  job, check it later; the pattern the Tasks proposal itself cites as
  today's workaround) makes any server parkable, with a checker
  (`taskparking check-server`).
- **Hosted, with sign-in.** API tokens and company sign-in (Entra ID or any
  OpenID Connect provider), per-person isolation, per-company settings.

## Two packages: the agent side and the server side

- **`taskparking`** (the agent side): the MCP server agents talk to, the
  daemon that waits and wakes, the hosted connector, the laptop relay.
  See [USAGE.md](USAGE.md), [HOSTED.md](HOSTED.md).
- **`taskparking-server`** (the server side): add one decorator and a slow
  tool becomes a Task for hosts that support it, a ticket for those that
  don't, a `ticket.finished` event for clients that speak Events, and a
  signed callback for callers that pass a URL. Servers with their own
  database use the same pieces: implement a two-method reader over your
  storage (`FinishedTickets`) and call `send_ticket_callback` when a ticket
  finishes. You don't implement subscriptions, verification or signing
  yourself. See [SERVER_CONVENTION.md](SERVER_CONVENTION.md).

## Where we differ from the spec, and why

- **Callbacks registered through the tool call ("Events-format callbacks").**
  A service learns where to report completion from `callback_url` and
  `callback_secret` arguments the agent passes to its start tool. What it
  sends is an Events webhook delivery: a `ticket.finished` EventOccurrence
  body, Standard Webhooks signature with the caller's `whsec_` secret, the
  same headers, retry rules and address checks. Anything that receives
  Events webhooks receives ours. Two things differ, on purpose: it is
  registered through the agent's own (already signed-in) connection rather
  than by `events/subscribe`, so a hosted TaskParking never needs
  credentials for anyone's services; and it is one-shot (one ticket, one
  event), so there is no lease to renew. We call it an Events-format
  callback, not an implementation of `events/subscribe`; for that, use an
  event park with webhook delivery where TaskParking can sign in.
- **One occurrence, not a stream.** TaskParking waits for "this finished",
  not for a feed of happenings. The Events extension allows exactly that:
  no delivery mode is mandatory and replay is optional, so a server can offer
  a single "ticket finished" event and still be a complete implementation.
- **Our own `/api/rpc` and relay claim endpoint.** Laptop fronts talk to a
  hosted instance through a small JSON API. The relay hears about new jobs
  through standard Events (`taskparking.relay_job`, push or poll), then
  claims them over HTTPS (`GET /relay/jobs`), because a wake must be handed
  out exactly once and an event may arrive twice or not at all. Claiming
  through a tool would put relay plumbing in every agent's tool list.
- **Event parks take the first event and stop.** A park waits for one
  matching event, then unsubscribes; it never processes a stream. A server's
  event types and arguments do the matching.

## What we track next

- The standard "task updated" event (Events open question 4): if it's
  adopted, TaskParking uses it in place of its own "ticket finished" event.
- FastMCP's Events support (experimental: poll, push and, since 4.2.7,
  webhooks; TaskParking pins the 4.2 line) and a public way to poll a task
  by id (today TaskParking sends `tasks/get` with fastmcp-tasks' own request
  models, as its client does).
- Host support for Tasks and Events, so TaskParking can step aside where a
  host does the job natively and keep doing the parts above that hosts don't.

Sources: the MCP specification and SEPs at modelcontextprotocol.io
(SEP-2663 Tasks, SEP-3415 Events, the 2026-07-28 release and changelog, the
extension support matrix); OpenAI's MCP Events developer page; FastMCP's
documentation at gofastmcp.com.
