# Notifications: telling people about parks

Whenever TaskParking tries to wake a parked agent, it also tells the
people who should know, whatever the waker and whether or not the wake
worked. It also tells them when a park needs a human (`input_required`,
`blocked_auth`). The park always stays resumable by hand, so a person who
gets the message can continue the work themselves.

Messages are **pointers, never results**:

```
TaskParking: Contract review from Legal (P-7f3a2c9e) is done
Park Contract review from Legal (P-7f3a2c9e) is done.
To continue, tell your agent: resume P-7f3a2c9e
Or run: taskparking resume P-7f3a2c9e
```

The result and the handoff note stay behind TaskParking (and its sign-in,
when hosted).

- [1. Defaults](#1-defaults)
- [2. The contacts file](#2-the-contacts-file)
- [3. [notify] settings](#3-notify-settings)
- [4. Methods and routes](#4-methods-and-routes)
- [5. Choosing contacts per park](#5-choosing-contacts-per-park)
- [6. Hosted and several companies](#6-hosted-and-several-companies)
- [7. Checking it works](#7-checking-it-works)

## 1. Defaults

With no configuration:

- every park notifies `me`, which locally is a **desktop toast**;
- for these events: `done`, `failed`, `expired`, `input_required`,
  `wake_failed`, `blocked_auth`.

`log` is the other built-in contact: it only writes to the daemon log.

## 2. The contacts file

A small YAML file, one method per entry. Point the config at it:

```toml
# ~/.taskparking/config.toml
[notify]
contacts_file = "contacts.yaml"   # relative to the config file
```

```yaml
# ~/.taskparking/contacts.yaml
contacts:
  - id: alex-desktop
    name: Alex
    method: desktop
  - id: alex-email
    name: Alex
    method: email
    address: alex@example.com
  - id: research-slack
    name: Research team
    method: slack
    address: ${SLACK_RESEARCH_WEBHOOK}

groups:
  me: [alex-desktop, alex-email]         # replaces the built-in `me`
  research: [me, research-slack]
```

- `id`: letters, digits, `. _ -`; what parks refer to.
- `method`: see [§4](#4-methods-and-routes).
- `address`: required except for `desktop` and `log`. `${VAR}` is
  expanded when a message is sent and never stored expanded.
- `groups`: named lists of contact or group ids (nesting allowed, no
  cycles).

`taskparking contacts example` prints an annotated example;
`taskparking contacts check` validates yours (and your routes) and shows
what it loaded.

## 3. [notify] settings

```toml
[notify]
contacts_file = "contacts.yaml"
default = ["me"]                  # who hears about a park that doesn't name its own contacts
on = ["done", "failed", "expired", "input_required", "wake_failed", "blocked_auth"]   # add "cancelled" if wanted
webhook_secret = "${TASKPARKING_NOTIFY_SECRET}"   # signs webhook contacts and webhook routes
```

The old `[wakers.notify]` section (desktop/Slack/SMTP) no longer exists;
the daemon refuses to start with it and says so.

## 4. Methods and routes

TaskParking delivers four methods itself:

| method | address | what happens |
|---|---|---|
| `log` | none | a line in the daemon log |
| `desktop` | none | a toast on this machine (macOS, Linux, Windows, WSL2). Hosted: a toast on the user's laptop through their [relay](HOSTED.md#7-laptops-remote-front-and-relay) |
| `slack` | a Slack incoming-webhook URL | a short message in that channel |
| `webhook` | any URL | a signed POST (see below) |

**It does not send email, Teams messages or SMS itself.** For any other
method, add a route. A route is either an MCP tool you already have, or a
webhook (Power Automate, Zapier, n8n, your own service):

```toml
# Email through an MCP server's send tool (the server must be in your agent configs or [upstreams])
[notify.routes.email]
mcp = { server = "mail", tool = "send_email", args = { to = "{address}", subject = "{title}", body = "{body}" } }

# Teams through a Power Automate flow ("When an HTTP request is received" -> "Post message in a chat or channel")
[notify.routes.teams]
webhook = "${TEAMS_FLOW_URL}"
# secret = "${TEAMS_FLOW_SECRET}"   # optional; defaults to [notify].webhook_secret
```

In `mcp` args, these placeholders are filled in: `{address}` `{name}`
`{title}` `{body}` `{park_id}` `{event}` `{label}` `{link}`. Nothing else
is interpreted. If `args` is left out, TaskParking sends
`{to, subject, body}`.

A contact whose method has neither a built-in delivery nor a route is an
error when the contacts file is loaded, so you find out at setup time, not
when a park finishes.

**Webhook body** (for `webhook` contacts and webhook routes):

```json
{"event": "taskparking.park.done", "park_id": "P-7f3a2c9e", "status": "done",
 "label": "Contract review from Legal", "title": "...", "body": "...", "link": "",
 "method": "email", "address": "alex@example.com", "name": "Alex", "sent_at": 1765000000.0}
```

With a secret configured, it carries `X-TaskParking-Signature: sha256=<hex
HMAC-SHA256 of the raw body>`. HTTP deliveries retry connection errors,
429 and 5xx (`[wakers].retries`, `retry_backoff_s`).

## 5. Choosing contacts per park

`park` takes an optional `notify` list of contact or group ids, and an
optional `label` (a few words shown in messages):

```json
{"handoff": "...", "wait_on": {"kind": "webhook"}, "label": "Q3 forecast", "notify": ["me", "research"]}
```

Unknown ids are rejected with the list of known ones. A model can't send
your results to an address it read in a document: it can only pick from
your file. Labels are cleaned to one line of plain text (no mentions or
markup).

## 6. Hosted and several companies

On a hosted instance, the built-in `me` is **the signed-in user**:

- an email to their address (from their sign-in token, or the API token's
  `--email`), if an `email` route is configured;
- a desktop toast on their laptop if they run `taskparking relay`;
- a log line.

So for hosted users, configure an `email` (or `teams`) route; otherwise
`me` is only a log line plus, for relay users, a toast.

A hosted instance serving several companies reads per-company settings
from `~/.taskparking/tenants/<tenant id>/`:

- `contacts.yaml` replaces the main contacts file for that company;
- `wakers.toml` with `[notify]` (`default`, `on`, `routes`) and
  `[targets.*]`, merged over the main config (the company's entries win).

Anything in the main config is shared by every company, so keep
company-specific URLs and secrets in the tenant folders. Files are re-read
when they change. See [HOSTED.md §5](HOSTED.md#5-companies-tenants).

## 7. Checking it works

```bash
uv run taskparking contacts check          # what was loaded; errors if a method has no route
uv run taskparking notify-test             # send a sample to [notify].default
uv run taskparking notify-test research    # or to specific ids
uv run taskparking notifications P-7f3a2c9e   # every attempt for a park: who, how, delivered or why not
```

Notification failures never change a park's status.
