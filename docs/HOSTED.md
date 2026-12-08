# Hosted TaskParking

One TaskParking instance on a server, reachable over HTTPS, used at the
same time by:

- **Copilot Studio agents** and **ChatGPT workspace agents** (and any
  other MCP client), through an MCP connector with sign-in;
- **laptop agents** (Claude Code, Codex, OpenCode), whose local
  TaskParking front forwards to the hosted instance, with a small
  **relay** on the laptop for wakes and desktop toasts.

Every person sees one list of their own parks, whichever agent created
them. A park can be resumed in the same chat, in a new chat ("what's
waiting for me?"), or automatically (the hosted instance starts a new
agent run when the result arrives).

It is the same daemon as the local profile, with `[hosted] enabled = true`.

- [1. How it fits together](#1-how-it-fits-together)
- [2. Run it](#2-run-it)
- [3. TLS and the public URL](#3-tls-and-the-public-url)
- [4. Sign-in](#4-sign-in)
- [5. Companies (tenants)](#5-companies-tenants)
- [6. Wake targets](#6-wake-targets)
- [7. Laptops: remote front and relay](#7-laptops-remote-front-and-relay)
- [8. Connect cloud agents](#8-connect-cloud-agents)
- [9. Security](#9-security)
- [10. Storage and several instances](#10-storage-and-several-instances)
- [11. Operations](#11-operations)
- [12. First run: what to verify](#12-first-run-what-to-verify)

## 1. How it fits together

```
 Copilot Studio agent ──MCP (OAuth or API key)──┐
 ChatGPT workspace agent ──MCP (OAuth)──────────┤
                                               ▼
                                  https://tp.example.com
                                  ├─ /mcp              MCP tools (park, resume, list_parked, ...)
                                  │                    + MCP Events: taskparking.relay_job (for relays)
                                  ├─ /webhook/<token>  services POST results here (plain JSON, or
                                  │                    signed MCP Events deliveries)
                                  ├─ /api/rpc          laptop fronts (API token)
                                  ├─ /relay/jobs       laptop relays claim jobs (API token)
                                  ├─ /.well-known/mcp-webhook-receiver.json
                                  └─ /healthz
                                               ▲
 laptop: Claude Code ─stdio─ taskparking front ─┘ (with [remote])
 laptop: taskparking relay ── outbound event stream + claims ── runs `claude --resume ...` locally
```

What happens when a park finishes:

1. The result arrives (a service POSTs to the park's `webhook_url`, or a
   timer fires).
2. TaskParking tries the park's **waker**: a [wake target](#6-wake-targets)
   that starts a new Copilot or ChatGPT run, the laptop **relay** that
   resumes a local session, or `notify` (start nothing).
3. Whatever happened, the park's contacts are **notified**
   ([NOTIFICATIONS.md](NOTIFICATIONS.md)); for a signed-in user, `me` is
   that user.
4. The park stays resumable by hand: "resume P-…" in any chat with the
   connector, or `list_parked`.

## 2. Run it

### 2.1 Single company, tokens only (simplest start)

On the server (any Linux VM), from a checkout:

```bash
uv sync --package taskparking
export TASKPARKING_HOME=/srv/taskparking
mkdir -p $TASKPARKING_HOME
cp deploy/hosted/config.toml $TASKPARKING_HOME/config.toml
# edit: public_url, and set auth = "tokens" and delete the [hosted.oidc] block for now
uv run taskparking token create --user alex@example.com --email alex@example.com --label "alex laptop"
uv run taskparking daemon --foreground
```

`token create` prints the token once. Keep it in a secret manager; give
it to the person (or put it in a connector). `taskparking token list`
shows ids and labels; `taskparking token revoke T-…` disables one
immediately.

The default tenant (company id) for tokens is `[hosted].default_tenant`
(`"default"`). Pass `--tenant` to put a token in another company.

### 2.2 As a service or a container

- **systemd:** on the server, `uv run taskparking install-service` installs
  a user service (with `loginctl enable-linger <user>` so it runs without a
  login session), or write a system unit that runs
  `taskparking daemon --foreground` with `TASKPARKING_HOME` set.
- **Docker:** [`deploy/hosted/Dockerfile`](../deploy/hosted/Dockerfile),
  with state in a volume at `/data` and the config mounted from
  [`deploy/hosted/config.toml`](../deploy/hosted/config.toml); secrets from
  an env file ([`taskparking.env.example`](../deploy/hosted/taskparking.env.example)).

```bash
docker build -f deploy/hosted/Dockerfile -t taskparking .
docker run -d --name taskparking -p 127.0.0.1:8000:8000 \
  -v taskparking-data:/data -v $PWD/my-config.toml:/data/config.toml:ro \
  --env-file taskparking.env taskparking
docker exec -it taskparking taskparking token create --user alex@example.com --email alex@example.com
```

### 2.3 The settings

```toml
[hosted]
enabled = true
host = "127.0.0.1"          # behind your TLS proxy ("0.0.0.0" inside a container)
port = 8000
public_url = "https://tp.example.com"
mcp_path = "/mcp"
auth = "tokens+oidc"        # tokens | oidc | tokens+oidc | none (127.0.0.1 only; tests)
default_tenant = "default"
allowed_tenants = []        # which companies may sign in (see §4.2)
ticket_upstreams = []       # upstreams signed-in callers may make the daemon poll (§9)
max_open_parks_per_user = 500
relay_job_timeout_hours = 24
stateless_http = true
```

## 3. TLS and the public URL

Terminate TLS in front of the daemon and bind it to 127.0.0.1. With Caddy
([`deploy/hosted/Caddyfile`](../deploy/hosted/Caddyfile)):

```
tp.example.com {
	reverse_proxy 127.0.0.1:8000 {
		flush_interval -1
	}
}
```

With nginx: `proxy_http_version 1.1`, `proxy_buffering off`,
`proxy_read_timeout 90s` (relay long-polls are 25 s; MCP calls up to 45 s),
and forward `X-Forwarded-*`.

`public_url` must be the exact HTTPS origin people use (no path). It's
used for webhook URLs, OAuth redirects (`{public_url}/auth/callback`) and
OAuth metadata. The MCP endpoint is `{public_url}{mcp_path}`.

## 4. Sign-in

Every MCP call, `/api/rpc` call and relay poll is tied to one identity:
**(tenant, user)**. Tools only ever see and change that identity's parks;
other people's parks look exactly like missing ones.

### 4.1 API tokens (`auth = "tokens"`)

Made with `taskparking token create --user <id> [--tenant <company>] [--email ...]`.
Stored hashed in `~/.taskparking/tokens.json` (mode 600), re-read on every
check so revocation is immediate. Used by:

- laptops (`[remote].token`, the relay);
- Copilot Studio's **API key** authentication (header `Authorization`,
  value `Bearer tp_…`). Note: an API key is one identity. If several people
  share an agent whose connection uses one token, they share one park list.
  Use OAuth for per-person parks.
- scripts and tests.

Our own routes (`/api/rpc`, `/relay/*`) accept API tokens only.

### 4.2 Company sign-in (`auth = "oidc"`)

Uses FastMCP's OAuth support. TaskParking acts as an OAuth protected
resource; people sign in with the company identity provider. Clients that
register themselves (Copilot Studio "Dynamic discovery", ChatGPT) are
handled by FastMCP's proxy, because most company identity providers
(Entra ID included) don't support self-registration.

**Microsoft Entra ID** (`provider = "azure"`):

1. Entra admin center → App registrations → New registration. Name
   "TaskParking". Single tenant for one company (or multi-tenant if you
   host for several; then set `allowed_tenants`).
2. Redirect URI (Web): `https://tp.example.com/auth/callback`.
3. Certificates & secrets → new client secret.
4. Expose an API → set the Application ID URI (default `api://<client id>`)
   and add a scope, e.g. `taskparking`.
5. Config:

```toml
[hosted]
auth = "tokens+oidc"
allowed_tenants = ["<your directory (tenant) id>"]

[hosted.oidc]
provider = "azure"
client_id = "${ENTRA_CLIENT_ID}"
client_secret = "${ENTRA_CLIENT_SECRET}"
tenant_id = "${ENTRA_TENANT_ID}"        # or "organizations" for multi-tenant
required_scopes = ["taskparking"]
jwt_signing_key = "${TASKPARKING_JWT_KEY}"   # signs the tokens FastMCP issues; keep it stable
```

The identity is read from the sign-in token's claims: tenant `tid`, user
`oid`, email `preferred_username`, name `name` (change with
`tenant_claim`, `user_claim`, `email_claim`, `name_claim`).

**Other OpenID Connect providers** (Okta, Auth0, Google Workspace, ...):

```toml
[hosted.oidc]
provider = "oidc"
config_url = "https://login.example.com/.well-known/openid-configuration"
client_id = "${OIDC_CLIENT_ID}"
client_secret = "${OIDC_CLIENT_SECRET}"
jwt_signing_key = "${TASKPARKING_JWT_KEY}"
```

Set `tenant_claim` to a claim your provider puts in tokens, or leave it
and every user lands in `default_tenant`.

**Providers that support client registration themselves** (e.g. WorkOS
AuthKit): `provider = "remote"` with `jwks_uri`, `issuer`, `audience`,
`authorization_servers`.

Every key other than `provider` is passed to the FastMCP provider as is,
so its other options work too (see FastMCP's docs for `AzureProvider`,
`OIDCProxy`, `RemoteAuthProvider`).

### 4.3 Both (`auth = "tokens+oidc"`, recommended)

People sign in with the company; laptops and automations use API tokens.
For tokens in this mode, `--tenant` should match the company's `tid` so
both kinds of sign-in see the same park list (and `--user` the person's
`oid`, or they'll be two lists).

## 5. Companies (tenants)

A tenant is whatever identifies the company: Entra's directory id, or the
`--tenant` of an API token. One company needs no setup. To serve several
companies from one instance, give each a folder:

```
~/.taskparking/tenants/<tenant id>/contacts.yaml   who to notify (replaces the main contacts file)
~/.taskparking/tenants/<tenant id>/wakers.toml     [notify] default / on / routes, and [targets.*]
```

The main config is shared by everyone (keep company-specific URLs and
secrets in the tenant folders). Files are re-read when they change.
`taskparking contacts check --tenant <id>` validates one.

Admin views over the local socket on the server:

```bash
taskparking list --tenant <id> [--user <id>]
taskparking notify-test --tenant <id> me
```

## 6. Wake targets

A target starts a new agent run when a park finishes (experience 3:
"automatically"). Define them in `[targets.<name>]` (shared) or a tenant's
`wakers.toml`; a park names one with `waker = "<name>"`. Cloud agents see
the available names in `parking_status`.

### 6.1 Copilot Studio (through Power Automate)

1. Power Automate → new cloud flow → trigger **When an HTTP request is
   received** (anyone with the URL can trigger it; the URL is the secret).
   Request body schema:

   ```json
   {"type": "object", "properties": {"park_id": {"type": "string"}, "outcome": {"type": "string"},
    "label": {"type": "string"}, "message": {"type": "string"}, "user": {"type": "string"},
    "email": {"type": "string"}, "tenant": {"type": "string"}}}
   ```

2. Action: **Microsoft Copilot Studio → Execute Agent** (agent: yours;
   message: `message` from the trigger).
3. Optional: **Response** returning `{"conversationId": <the action's ConversationId>}`
   so TaskParking records it.
4. Save, copy the HTTP URL into the config:

```toml
[targets.sales-copilot]
type = "power_automate"
url = "${SALES_COPILOT_FLOW_URL}"
```

The agent's instructions should say to pass `waker = "sales-copilot"` when
parking (see [§8](#8-connect-cloud-agents)).

### 6.2 ChatGPT workspace agents

1. In the workspace agent builder, add an **API channel**; copy its trigger
   id (`agtch_…`).
2. ChatGPT Admin → Access tokens → create a token with the **Workspace
   Agents** scope.
3. Config:

```toml
[targets.research-gpt]
type = "chatgpt"
trigger_id = "agtch_..."
token = "${CHATGPT_AGENT_TOKEN}"
# conversation = "park"   # default: one conversation per park (re-wakes continue it); "none" for a new one each time
```

TaskParking POSTs `{"input": <wake prompt>, "conversation_key": "taskparking-<park id>"}`
to `https://api.chatgpt.com/v1/workspace_agents/<id>/trigger` with an
`Idempotency-Key`, and stores the returned `conversation_url` on the park
(`wake_link`), which notifications include.

### 6.3 Any HTTP endpoint

```toml
[targets.ci]
type = "webhook"
url = "https://ci.example.com/hooks/taskparking"
secret = "${CI_HOOK_SECRET}"
```

Same signed body as the `webhook` waker.

A target failure (after retries: connection errors, 429, 5xx) puts the park
in `wake_failed`; the user is notified and can resume by hand, or an admin
runs `taskparking retry-wake P-…`.

## 7. Laptops: remote front and relay

A laptop agent can park on the hosted instance, so its parks join the
same list as the person's Copilot and ChatGPT parks.

On the laptop:

```toml
# ~/.taskparking/config.toml
[remote]
url = "https://tp.example.com"
token = "${TASKPARKING_TOKEN}"     # from `taskparking token create` on the server
# machine = "alex-laptop"          # default: the hostname

[wakers]
default = "command"                # resume the agent session automatically, through the relay
```

```bash
export TASKPARKING_TOKEN=tp_...
taskparking relay --once --wait 1        # check the token and connection
taskparking install-service --relay      # keep the relay running (systemd --user / launchd)
```

Nothing else changes for the agent: it still launches `taskparking` as a
stdio server. With `[remote]` set, the front forwards every call to the
hosted instance instead of the local daemon.

**The relay** only makes outbound connections (no inbound port, works
behind NAT). It subscribes to the hosted connector's MCP Events stream
(`taskparking.relay_job` on `/mcp`, push, or poll if push isn't available)
with its API token. Each event means "a job is queued for you"; the relay
then claims jobs from `/relay/jobs`, where each is handed out once. It also
claims at startup and every `[relay].sweep_seconds` (60), so a missed event
costs at most a minute. If the event stream is down, or fastmcp-events isn't
installed, it long-polls `/relay/jobs` instead and tries the stream again
later; `[relay].transport = "longpoll"` skips the stream. On the server,
`[hosted].relay_event_poll_ms` (5000) is how often an open stream checks
for new jobs. It runs:

- **wakes:** the hosted instance sends data (agent, session id, directory,
  prompt); the relay runs **its own** `[wakers.command]` template, exactly
  like the local command waker. The directory must be under
  `[relay].allowed_cwd_prefixes` (default: your home directory).
- **desktop toasts** for the `me` contact.

The park stays `waking` while the wake is queued and while the relay's
command runs; the handoff and result are already available through `resume`.
The relay reports success only after a zero exit. A nonzero exit, command
timeout, or no report within `relay_job_timeout_hours` (24 h) leaves the
park `wake_failed` and still resumable. A wake is handed out once: if the
relay dies between starting the agent and reporting back, the wake times
out instead of launching the agent a second time. Desktop toasts can be
handed out again after 2 minutes. Upgrade the hosted daemon and laptop
relays together so the server receives final command results.

Slow services that only the laptop can reach (a stdio server on the
laptop, something on its VPN) can't be polled by the hosted instance. For
those, keep using the local TaskParking (without `[remote]`), or use a
webhook park if the service can call back.

## 8. Connect cloud agents

### 8.1 Copilot Studio

1. Agent → Tools → Add a tool → **Model Context Protocol** (the onboarding
   wizard).
2. Server URL: `https://tp.example.com/mcp`.
3. Authentication:
   - **OAuth 2.0 → Dynamic discovery** with `auth = "oidc"` or
     `"tokens+oidc"` (per-person parks; each user signs in once), or
   - **API key** → header `Authorization`, and the connection value
     `Bearer tp_…` (one shared identity; see §4.1).
4. Paste the instructions block from
   [`examples/agent_guide/cloud/INSTRUCTIONS.md`](../examples/agent_guide/cloud/INSTRUCTIONS.md)
   into the agent's instructions, with the wake target name if you made one.
5. For automatic resume, add the Power Automate flow (§6.1).

### 8.2 ChatGPT (Business / Enterprise)

1. Workspace settings → enable developer mode / custom connectors (an
   admin may need to allow it).
2. Add a connector: URL `https://tp.example.com/mcp`, authentication
   **OAuth** (needs `auth` with `oidc`).
3. Add the connector to your workspace agent and paste the instructions
   block. For automatic resume, add an API channel and a `chatgpt` target
   (§6.2).

### 8.3 Any MCP client

`https://tp.example.com/mcp` with `Authorization: Bearer tp_…`.

### 8.4 One connector with another service

A service that is itself an MCP server (one that hands out tickets) can
include TaskParking's tools in its own endpoint and park on the caller's
behalf, so customers add one connector. Use the same tool names and the
instructions block so agents behave the same either way.

## 9. Security

- **Sign-in on everything** except `/healthz`, the receiver document and
  `/webhook/<token>` (the token is a per-park 192-bit capability). Each
  webhook park also has its own `whsec_` secret: deliveries in the MCP
  Events format must carry a valid Standard Webhooks signature and be
  under 5 minutes old. `[webhook_receiver].require_signature = true`
  refuses unsigned POSTs for such parks; `[webhook_receiver].secret`
  requires an HMAC on the other (plain) POSTs. These settings apply to the
  hosted route too. `auth = "none"` is refused unless bound to 127.0.0.1.
- **Per-user isolation.** Every tool, `/api/rpc` method and relay call is
  scoped to (tenant, user) from the token. Identity is never taken from a
  request body. Tenant ids are restricted to safe characters (they name
  folders); `local` is reserved.
- **Signed-in callers can't use the server's credentials.** Polling a
  ticket or calling a tool on an upstream means the daemon calls it with
  *its* credentials, so it's refused unless the upstream is listed in
  `[hosted].ticket_upstreams`. Hosted parks normally use webhooks: the
  service pushes the result.
- **No commands on the server from callers.** The `command` waker isn't
  available to signed-in callers; laptop wakes go to the relay, which runs
  only its own local templates, in allowed directories.
- **Notifications can only reach configured contacts**, and carry pointers,
  not results.
- **Limits:** `max_open_parks_per_user` (500), request bodies
  (`max_body_bytes`, 1 MB), `wait` capped at 45 s, relay polls at 55 s.
- **Secrets** stay `${VAR}` references in config; API tokens are stored
  hashed; `tokens.json` and the home folder are mode 600/700.
- **Results are stored in plain text** in the park store. Protect the
  database and its backups; use disk encryption.

## 10. Storage and several instances

SQLite (default) is fine for one instance. For managed backups, or several
instances behind a load balancer, use Postgres:

```toml
[store]
backend = "postgres"
dsn = "${TASKPARKING_PG_DSN}"     # postgresql://taskparking:...@db:5432/taskparking
```

Install with `uv sync --package taskparking --extra postgres`. Tables are
created on first start; v0.1 SQLite stores migrate in place, but there's no
SQLite → Postgres copy tool yet (start fresh, or finish old parks first).

With several instances: every instance runs the watcher; compare-and-swap
transitions keep each park to exactly one wake. Keep `stateless_http = true`.
FastMCP's OAuth proxy keeps client registrations and tokens in its own
storage (an encrypted disk store by default), which is per instance; for
several instances with `oidc`, configure FastMCP's `client_storage` to a
shared backend, or run one instance with OAuth (VERIFY against FastMCP's
docs for your version).

## 11. Operations

| task | command |
|---|---|
| health | `curl https://tp.example.com/healthz`; `taskparking status` on the server |
| tokens | `taskparking token create / list / revoke` |
| a user's parks | `taskparking list --tenant <t> --user <u>` |
| why didn't X hear about P-…? | `taskparking notifications P-…` |
| retry a failed wake | `taskparking retry-wake P-…` |
| logs | stderr (container / journal), `TASKPARKING_LOG=DEBUG` for more |
| backup | the SQLite file (`parked.sqlite`, with `-wal`) or your Postgres backups, plus `tokens.json`, `tenants/`, config |

## 12. First run: what to verify

These parts are written against vendor documentation (December 2026) but
couldn't be exercised where they were written. [TESTING.md, part 2](TESTING.md#part-2-v02-features)
walks through each.

| # | what | how you'll know |
|---|---|---|
| H1 | FastMCP 4 auth glue: our token verifier, `get_access_token().claims` in tools, `MultiAuth(server=, verifiers=)` | `test_hosted_mcp.py` passes; `parking_status` shows your user |
| H2 | Our routes mounted next to FastMCP's app (`Mount("")`) and FastMCP's lifespan | `/healthz` and `/mcp` both answer on one port |
| H3 | `AzureProvider` / `OIDCProxy` arguments and the Entra flow | sign-in from Copilot Studio "Dynamic discovery" or the MCP Inspector |
| H4 | Copilot Studio API-key auth with `Bearer tp_…` | the wizard connects; tools list |
| H5 | ChatGPT connector OAuth | ChatGPT connects; `parking_status` shows your Entra user |
| H6 | Power Automate flow → Execute Agent, and the response's `conversationId` | the agent runs with the wake message |
| H7 | ChatGPT trigger API body, `Idempotency-Key`, `conversation_url` | a run appears; the park's `wake_link` is set |
| H8 | Postgres store (psycopg 3) | `TASKPARKING_TEST_PG_DSN=... uv run pytest -k store` |
| H9 | Dockerfile (`uv sync --package taskparking --extra postgres`) | the image builds and `/healthz` answers |
| H10 | Several instances + OAuth client storage | only if you run more than one instance |
| H11 | fastmcp-events on the hosted connector: `EventsExtension` added to the FastMCP app, a reader calling `get_access_token()`, push over our `stateless_http` setting | `test_hosted_mcp.py::test_relay_job_events_are_signed_in_and_scoped` passes; `taskparking relay` logs "listening for taskparking.relay_job events" |
| H12 | The relay's FastMCP client: `Client(url, auth=<token>, extensions=[EventsClientExtension()])` and `subscribe_events` | queue a wake; the relay claims it within seconds, not at the next sweep |
