# Hosted TaskParking

Run a shared TaskParking daemon with `[hosted].enabled = true`. Remote MCP
clients sign in over HTTPS. Laptop agents can use the same instance and run
a local relay for session resumes and desktop notifications. Parks are
scoped to the signed-in tenant and user.

To try the hosted endpoint without deploying, follow the
[loopback quick start](../README.md#hosted).

- [1. How it fits together](#1-how-it-fits-together)
- [2. Run it](#2-run-it)
- [3. TLS and the public URL](#3-tls-and-the-public-url)
- [4. Sign-in](#4-sign-in)
- [5. Companies (tenants)](#5-companies-tenants)
- [6. Wake targets](#6-wake-targets)
- [7. Laptops: remote front and relay](#7-laptops-remote-front-and-relay)
- [8. Connect cloud agents](#8-connect-cloud-agents)
- [9. Security](#9-security)
- [10. Storage and active watcher](#10-storage-and-active-watcher)
- [11. Operations](#11-operations)
- [Provisioning accounts with the admin API](#provisioning-accounts-with-the-admin-api)
- [Stored wake targets and notification routes](#stored-wake-targets-and-notification-routes)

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

On the server, from a checkout, create a state directory owned by the account
that will run the daemon. This example uses a directory under that account's home:

```bash
uv sync --frozen
export TASKPARKING_HOME="$HOME/.taskparking-hosted"
install -d -m 700 "$TASKPARKING_HOME"
if [ ! -e "$TASKPARKING_HOME/config.toml" ]; then
  cp deploy/hosted/config.toml "$TASKPARKING_HOME/config.toml"
fi
```

In that config, set `host = "127.0.0.1"`, `auth = "tokens"`, and `public_url`
to your HTTPS origin. Remove the `[hosted.oidc]` section for this deployment.
Then create a user token and start the daemon:

```bash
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

From the repository root, copy the templates:

```bash
CONTAINER_CONFIG="$HOME/.taskparking-container"
mkdir -p "$CONTAINER_CONFIG"
cp -n deploy/hosted/config.toml "$CONTAINER_CONFIG/config.toml"
cp -n deploy/hosted/taskparking.env.example "$CONTAINER_CONFIG/taskparking.env"
chmod 600 "$CONTAINER_CONFIG/taskparking.env"
```

In the copied config, set `public_url` to your public HTTPS origin. For
token-only sign-in, set `auth = "tokens"` and remove `[hosted.oidc]`.
Otherwise, fill in the OIDC settings and the environment variables they use.
Then build and start the container:

```bash
docker build -f deploy/hosted/Dockerfile -t taskparking .
docker run -d --name taskparking -p 127.0.0.1:8000:8000 \
  -v taskparking-data:/data -v "$CONTAINER_CONFIG/config.toml:/data/config.toml:ro" \
  --env-file "$CONTAINER_CONFIG/taskparking.env" taskparking
docker exec -it taskparking taskparking token create --user alex@example.com --email alex@example.com
```

### 2.3 The settings

```toml
[hosted]
enabled = true
host = "127.0.0.1"          # behind your TLS proxy ("0.0.0.0" inside a container)
port = 8000
public_url = "https://tp.example.com"
# internal_url = "http://taskparking:8787"  # a server on the same private network
mcp_path = "/mcp"
auth = "tokens+oidc"        # tokens | oidc | tokens+oidc | none (direct loopback development only)
default_tenant = "default"
allowed_tenants = []        # which companies may sign in (see §4.2)
ticket_upstreams = []       # upstreams signed-in callers may make the daemon poll (§9)
max_open_parks_per_user = 500
# max_park_hours = 24       # optional positive integer; omitted means no duration cap
# max_wake_targets = 1      # optional non-negative integer; omitted means no target cap
relay_job_timeout_hours = 24
stateless_http = true
```

## 3. TLS and the public URL

Terminate TLS in front of the daemon and bind it to 127.0.0.1. With Caddy
([`deploy/hosted/Caddyfile`](../deploy/hosted/Caddyfile)):

```caddyfile
tp.example.com {
	respond /admin* 404
	reverse_proxy 127.0.0.1:8000 {
		flush_interval -1
	}
}
```

Never put an `auth = "none"` listener behind a proxy or tunnel. Use `tokens`,
`oidc`, or `tokens+oidc` on a proxied deployment. If you use another public
proxy, block `/admin*` there too. With nginx, set `proxy_http_version 1.1`, `proxy_buffering off`,
`proxy_read_timeout 90s` (relay long-polls are 25 s; MCP calls up to 45 s),
and forward `X-Forwarded-*`.

`public_url` must be the exact HTTPS origin people use (no path). It's
used for webhook URLs, OAuth redirects (`{public_url}/auth/callback`) and
OAuth metadata. The MCP endpoint is `{public_url}{mcp_path}`.

`internal_url` is optional. Set it to the origin a server on the same
private network uses to reach this TaskParking, for example
`http://taskparking:8787`. A webhook park reply then adds
`callback.internal_callback_url`: the same `/webhook/<token>` path on that
origin. `callback_url` stays the public URL.

## 4. Sign-in

Every MCP call, `/api/rpc` call and relay poll is tied to one identity:
**(tenant, user)**. Tools only ever see and change that identity's parks;
other people's parks look exactly like missing ones.

### 4.1 API tokens (`auth = "tokens"`)

Made with `taskparking token create --user <id> [--tenant <company>] [--email ...]`.
Stored as SHA-256 hashes in the configured SQLite or Postgres store. Existing
`tokens.json` files in `TASKPARKING_HOME` are imported once per database, without
changing the file or replacing token IDs. After import, create, list, and
revoke tokens against the store; editing the old file has no effect. Revoked
tokens and suspended users get HTTP 403. Used by:

- laptops (`[remote].token`, the relay);
- Copilot Studio's **API key** authentication (header `Authorization`,
  value `Bearer tp_…`). Note: an API key is one identity. If several people
  share an agent whose connection uses one token, they share one park list.
  Use OAuth for per-person parks.
- scripts and tests.

Our own routes (`/api/rpc`, `/relay/*`) accept API tokens only, regardless
of the MCP auth mode. The laptop's JSON client connects to the configured
HTTPS origin and rejects HTTP redirects. Use the final origin in `[remote].url`.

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

A tenant identifies the company: Entra's directory ID or the `--tenant` of
an API token. To configure per-company contacts and wakes, add these files
under `$TASKPARKING_HOME/tenants/` (`~/.taskparking/tenants/` if the home
is unset, or `[hosted].tenants_dir` if configured):

```
<tenant id>/contacts.yaml   contacts (replaces the main contacts file)
<tenant id>/wakers.toml     [notify] defaults, events and routes, plus [targets.*]
```

The main config is shared by everyone (keep company-specific URLs and
secrets in the tenant folders). Files are re-read when they change.
`taskparking contacts check --tenant <id>` validates one.

Admin views over the local socket on the server:

```bash
taskparking list --tenant <id> [--user <id>]
taskparking notify-test --tenant <id> log
```

The `log` contact checks notification handling on the server. To test
desktop delivery to a user, have that user create a short timer park with
`notify: ["me"]` from their connected laptop, then check that the relay
displays the toast.

## 6. Wake targets

A wake target starts an agent run or sends a webhook when a park finishes.
Define targets in `[targets.<name>]` in the shared config, in a tenant's
`wakers.toml`, or through the [Admin API](#provisioning-accounts-with-the-admin-api).
A park selects a target by name with `waker = "<name>"`. See `parking_status`
for the available names.

### 6.1 Copilot Studio (through Power Automate)

1. Power Automate → new cloud flow → trigger **When an HTTP request is
   received** (anyone with the URL can trigger it; the URL is the secret).
   Request body schema:

   ```json
   {"type": "object", "properties": {"event": {"type": "string"},
    "park_id": {"type": "string"}, "outcome": {"type": "string"},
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
`Idempotency-Key`. For an operator-configured static target, TaskParking can store
the returned `conversation_url` on the park (`wake_link`), which notifications include.
The key is based on the park ID and outcome; separate `input_required` rounds
for one park are not assigned distinct keys.

### 6.3 Any HTTP endpoint

```toml
[targets.ci]
type = "webhook"
url = "https://ci.example.com/hooks/taskparking"
secret = "${CI_HOOK_SECRET}"
```

Same signed body as the `webhook` waker.

HTTP destinations do not follow redirects. Configure the final endpoint.
Static destinations retry connection errors and HTTP 408, 425, 429, 500, 502,
503 and 504. Managed destinations make one attempt and discard the response
body, so they don't return conversation details or a `wake_link`. A target
failure puts the park in `wake_failed`; the user can resume by hand or an
operator can run `taskparking retry-wake P-…`.

New parks bind to the selected destination revision when created. If
the target changes or a scoped override is removed, an existing park
won't send its result to a replacement or fallback. Retrieve the result
with `resume`; select the new target when creating subsequent parks.
Notification recipients and routes are checked against their original
bindings too. Parks created before destination bindings were introduced
still resolve by name.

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
then claims jobs from `/relay/jobs`. It also
claims at startup and every `[relay].sweep_seconds` (60), so a missed event
is picked up on a subsequent sweep. If the event stream is down, the relay
long-polls `/relay/jobs` instead and tries the stream again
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

If that service offers its own resume tool, pass `resume_instruction` on
`/api/rpc` `park`. It is plain text, at most 500 characters, with newlines
collapsed. When set, the wake prompt uses that sentence instead of the
instruction to call TaskParking's `resume` tool, and the park ID is left
out of the prompt text. The result preview stays labelled UNTRUSTED.
Structured waker fields such as `park_id` are unchanged.

## 9. Security

- **Application access.** MCP, RPC, and relay calls require sign-in by default.
  `/healthz` and receiver discovery are public, and `/webhook/<token>` uses a
  per-park 192-bit capability. Each
  webhook park also has its own `whsec_` secret: deliveries in the MCP
  Events format must carry a valid Standard Webhooks signature and be
  under 5 minutes old. `[webhook_receiver].require_signature = true`
  refuses unsigned POSTs for such parks; `[webhook_receiver].secret`
  requires an HMAC on the other (plain) POSTs. These settings apply to the
  hosted route too. `auth = "none"` is for local MCP development only: bind
  to `127.0.0.1`, `::1`, or `localhost`, and leave `public_url` unset.
  Requests must come directly from loopback with a loopback Host and no
  proxy forwarding headers or non-loopback Origin. All local MCP callers
  in this mode share one anonymous identity.
- **Per-user isolation.** Every tool, `/api/rpc` method and relay call is
  scoped to (tenant, user) from the token. Identity is never taken from a
  request body. Tenant ids are restricted to safe characters (they name
  folders); `local` is reserved.
- **Trust model for upstreams.** Keep `[hosted].ticket_upstreams` empty
  unless every hosted caller is trusted with the configured upstream
  account's access. An entry delegates the daemon's credentials at server
  granularity, including caller-selected tools and upstream object IDs.
  TaskParking's per-user park isolation does not scope the upstream
  account's permissions. Prefer webhooks and timers on shared deployments.
- **No commands on the server from callers.** The `command` waker isn't
  available to signed-in callers; laptop wakes go to the relay, which runs
  only its own local templates, in allowed directories.
- **Notifications can only reach configured contacts**, and carry pointers,
  not results.
- **Limits:** [per-account park and wake target quotas](#per-account-quotas),
  MCP, RPC, relay report, webhook and admin request bodies (`max_body_bytes`,
  1 MB), `wait` capped at 45 s, relay polls at 55 s. Relay jobs are
  isolated by account; machine names are routing labels, not device credentials.
- **Secrets** stay `${VAR}` references in operator-edited config. API tokens
  are hashed and managed destination credentials are encrypted. Protect the
  daemon home, any legacy token file, and the secret key separately from backups.
- **Results are stored in plain text** in the park store. Protect the
  database and its backups; use disk encryption.

## 10. Storage and active watcher

SQLite is the default. Use Postgres if you want a managed database or backups:

```toml
[store]
backend = "postgres"
dsn = "${TASKPARKING_PG_DSN}"     # postgresql://taskparking:...@db:5432/taskparking
```

Install with `uv sync --package taskparking --extra postgres`. Tables are
created on first start. Schema upgrades apply in place. Switching between
SQLite and PostgreSQL does not transfer data; start with an empty store
after finishing or exporting any parks you need.

Set `[store].retention_days` to a positive integer to prune done, failed,
expired, and cancelled parks and their notification records and park-linked
relay jobs. The daemon checks on its first tick and then daily. Age is
measured from finalization (or the wake/creation timestamp on older records).
Open parks and retryable wake failures are kept. Default `0` keeps everything.

Run **one active daemon/watcher per store**, including when using Postgres.
Stop the old daemon before starting its replacement. On startup, recovery
cannot distinguish an abandoned wake from one another daemon is still
delivering. Active replicas sharing a store can cause duplicate delivery.
Database sharing and `stateless_http = true` do not make active replication safe.

## 11. Operations

| task | command |
|---|---|
| health | `curl https://tp.example.com/healthz`; `taskparking status` on the server |
| tokens | `taskparking token create / list / revoke` |
| a user's parks | `taskparking list --tenant <t> --user <u>` |
| why didn't X hear about P-…? | `taskparking notifications P-…` |
| retry a failed wake | `taskparking retry-wake P-…` |
| logs | stderr (container / journal), `TASKPARKING_LOG=DEBUG` for more |
| backup | the SQLite database (use a consistent backup) or your Postgres backups, plus `tenants/` and config; store the destination encryption key separately |

## Provisioning accounts with the admin API

The JSON API is off by default. It runs on the hosted listener and is not
available as an MCP tool. Reach it over loopback or a protected internal
network (use TLS for remote callers). The public proxy must return 404 for
`/admin*`; don't publish the backend port. `allow_from` checks the actual
connecting peer, not `X-Forwarded-For`, and disallowed peers get 404.

Run `uv run taskparking admin-token create` to get an admin token and its
SHA-256 hash. Keep the token with the internal caller; set only the hash on
the daemon. Set `[hosted.admin].token_hash` in TOML **or** set
`TASKPARKING_ADMIN_TOKEN_HASH` in the daemon's environment (the environment
takes precedence). For managed destination secrets, generate and persist a
Fernet key in `TASKPARKING_SECRETS_KEY`. Restart the daemon after changing
configuration or its environment.

```toml
[hosted.admin]
enabled = true
allow_from = ["127.0.0.1/32", "::1/128"]
```

Send `Authorization: Bearer <admin token>`. Requests are audited without
logging headers, paths, or bodies; the API limits authenticated requests to
120 per minute per daemon. These are operator credentials, not user tokens.

OIDC creates a local account on the first authorized MCP request. Existing
OIDC park owners without a local account are registered on their next
authorized request; they don't need a TaskParking API token. Use a stable
OIDC user claim that fits in one URL path segment for these admin routes.

- `POST /admin/users` accepts `tenant`, `user_id`, `email`, and optional
  `max_open_parks`, `max_park_hours`, and `max_wake_targets`. It returns
  the user, a token ID and the plaintext token once.
  Duplicate accounts get 409.
- `GET /admin/users/{tenant}/{user_id}` returns the account, counts, and
  token metadata. `PATCH` accepts `email`, any of the three limit fields,
  and/or `status` (`active` or `suspended`). Omitted fields are left unchanged.
  Suspension blocks sign-in; it does not cancel already parked work.
- `POST /admin/users/{tenant}/{user_id}/tokens` issues another token
  (optional `label`). Rotate by issuing a replacement, switching the client,
  then calling `DELETE /admin/tokens/{token_id}`.
- Under `/admin/users/{tenant}/{user_id}`, `GET /targets` lists stored
  destinations; `PUT /targets/{name}` replaces one, `DELETE /targets/{name}`
  removes it, and `POST /targets/{name}/test` delivers a synthetic event.
- `GET /admin/users/{tenant}/{user_id}/export` includes park data, delivery
  history, relay data, and token and destination metadata. It omits server
  credentials and park webhook capabilities. Treat handoffs and results as
  user data, which may contain anything the caller or upstream supplied.
- `DELETE /admin/users/{tenant}/{user_id}` removes the account, its
  credentials, all its parks, targets, notification history and relay
  state. It attempts to cancel active upstream tasks and unsubscribe event
  parks; if the upstream is unavailable, the subscription lapses at its TTL.
  This purges TaskParking data; it does not revoke the identity provider's
  credentials. A caller still authorized by the IdP can sign in and create a
  new local account. Remove their external access before purging if they
  must not be able to return.
- `GET /admin/stats` returns `users`, `open_parks`, and `wakes_last_24h`
  (parks with a recorded wake in that window).

### Per-account quotas

The user payload returns the stored overrides, not the effective limits.
On creation an omitted limit is equivalent to `null`; on update, send
`null` to restore inheritance. Non-null values must be JSON integers, at
most 2,147,483,647.

- `max_open_parks`: non-negative; inherits `[hosted].max_open_parks_per_user`
  (500 by default). At the limit, new parks are refused.
- `max_park_hours`: positive; inherits `[hosted].max_park_hours`, which is
  uncapped when omitted. On a capped account, an omitted or zero
  `expires_in_hours` uses the daemon's default expiry, bounded by the account's
  duration limit.
  If the daemon's expiry is disabled, the cap still applies. An explicit
  positive expiry can use the full allowed duration. Non-finite or over-cap expiry
  requests and timer wakes are refused. Timers may be scheduled exactly at the
  cap; the usual timer expiry padding never extends that deadline.
- `max_wake_targets`: non-negative, `-1` for explicitly unlimited, or `null`
  to inherit `[hosted].max_wake_targets` (unlimited when omitted). Only
  per-account stored destinations of kind `target` count, not `notify_route`,
  built-in wakers, or operator-configured destinations. Creating a target or
  converting a notification route into a target returns 409 at the cap.
  Lowering the limit leaves existing targets usable and editable, including
  for existing parks. They still count toward the quota. Replacing a target
  still invalidates earlier parks' bindings to that destination.

Duration changes apply to new hosted parks (MCP and `/api/rpc`, including
upstream calls that park automatically), not to existing parks or the local
socket. Results arriving at or after a capped park's expiry cannot complete the
wait, and pending upstream input cannot restart it. Delivery of a result already
accepted can still finish later (for example, when a laptop relay reconnects).
The park deadline does not guarantee that the upstream service stops its own work.

### Try it on loopback

For a one-command check with no webhook service, run this from the repo root:

```bash
uv run pytest -q packages/taskparking/tests/test_admin.py packages/taskparking-server/tests/test_public_https.py
```

These tests start a loopback listener, exercise account and destination
management, and simulate webhook delivery. They don't make a public webhook call.

#### Try the API with curl

Use Bash for the commands below. The curl examples require curl 7.82 or
later; the optional webhook step also uses `jq`. From the repository root,
in terminal 1:

```bash
uv sync
export TASKPARKING_HOME="$(mktemp -d)"
export TASKPARKING_CONFIG="$TASKPARKING_HOME/config.toml"
cp deploy/hosted/loopback.toml "$TASKPARKING_CONFIG"
cat >> "$TASKPARKING_CONFIG" <<'TOML'

[hosted.admin]
enabled = true
allow_from = ["127.0.0.1/32", "::1/128"]
TOML
uv run taskparking admin-token create
read -rsp 'Paste the printed hash (after =): ' TASKPARKING_ADMIN_TOKEN_HASH; printf '\n'
export TASKPARKING_ADMIN_TOKEN_HASH
export TASKPARKING_SECRETS_KEY="$(uv run python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"
uv run taskparking daemon --foreground
```

In terminal 2, create and inspect a demo account. These calls don't need a
webhook:

```bash
read -rsp 'Paste the admin token from terminal 1: ' ADMIN_TOKEN; printf '\n'
admin() {
  curl -fsS -H @<(printf 'Authorization: Bearer %s\n' "$ADMIN_TOKEN") "$@" || return
  printf '\n'
}
BASE=http://127.0.0.1:8000/admin
USER_URL="$BASE/users/demo/alex"
admin --json '{"tenant":"demo","user_id":"alex","email":"alex@example.org"}' "$BASE/users"
admin "$USER_URL"
```

#### Optional: send a real test wake

Skip this step if you don't already have a receiver. It requires a public
HTTPS webhook you control that accepts JSON POSTs and responds with 2xx.
TaskParking intentionally refuses localhost and private-network URLs for
stored destinations, even when the daemon itself runs on loopback.

```bash
read -rsp 'Public HTTPS webhook URL: ' WEBHOOK_URL; printf '\n'
printf '%s' "$WEBHOOK_URL" |
  jq -Rs '{kind:"target",type:"webhook",spec:{url:.}}' |
  admin -X PUT --json @- "$USER_URL/targets/on-complete"
admin -X POST "$USER_URL/targets/on-complete/test"
```

The test returns `{"ok":true,"status":…}` when the receiver accepts the
synthetic wake. Check the receiver for the sample message; a 2xx does not
prove that any downstream work ran.

#### Clean up

```bash
admin -X DELETE "$USER_URL"
unset ADMIN_TOKEN WEBHOOK_URL
```

Stop the foreground daemon with Ctrl+C in terminal 1.

## Stored wake targets and notification routes

Wake targets and routes resolve by name: user-level store entry, tenant-level
store entry, tenant `wakers.toml`, then main config. `parking_status` exposes
the merged names, not credentials. A stored notification route can be named
directly in `notify` or used as a contact method. Existing contact and waker
files still work.

- `kind: "target"` accepts `type: "webhook"` or `"power_automate"` with
  `spec: {"url": "https://…"}`. Webhooks optionally accept `secret` for
  signing. For `type: "chatgpt"`, set `spec.trigger_id`, optionally
  `spec.conversation` (`"park"` or `"none"`) or `spec.api_base`, and put
  the access token in the top-level `secret`.
- `kind: "notify_route"` accepts only `type: "webhook"`, a URL in `spec.url`,
  and an optional signing `secret`. A stored route does not inherit the
  daemon's file-configured signing secret.
- Explicit secrets and URL paths/queries that may contain credentials are
  encrypted at rest. The API returns `"set": true` when encrypted data is
  present, never the secret or destination URL. Omit `secret` on updates to
  retain it for the same kind/type; set `secret: null` to clear it where
  optional. Pass the desired URL on each update. Store and back up the
  encryption key securely; losing it makes existing encrypted destinations
  unusable. Stored values are literal and do not expand environment references.
- Stored URLs must use HTTPS. TaskParking checks the hostname on save and
  checks it again at delivery, rejecting any non-public DNS answer (including
  private, loopback, link-local, and metadata endpoints). Delivery connects
  directly to the checked address, retains the original TLS name and Host
  header, ignores proxy environment variables, follows no redirects, and
  uses a short timeout. These restrictions apply to stored destinations only.

To restrict destinations further, set exact DNS names per destination type;
an omitted type or an empty list allows any otherwise valid public HTTPS host.

```toml
[hosted.targets]
allowed_hosts = { power_automate = [], chatgpt = [], webhook = ["hooks.example.org"] }
```
