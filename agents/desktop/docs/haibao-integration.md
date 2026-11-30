# Haibao ChatBI through MCP

Haitun reaches Haibao ChatBI only through MCP. The Haitun Adapter, two public tools and the
Haibao skill ship with `agents/desktop`. The tools need access to a Haibao MCP server, which
Haibao provides and which is not part of this repository; without one they are unavailable.
This document covers the Haitun side and what it expects from that server.

MCP is the only integration boundary. There is no parallel API or skill-only path. Identity
comes from the authentication credential, never from the model, and Haitun never calls
Haibao's services directly.

## 1. Architecture and boundaries

The call chain is fixed:

```text
User
  -> Haitun Agent
  -> Haibao skill
  -> haibao_list_datasets / haibao_ask
  -> Haitun MCP Adapter
  -> Haibao MCP server (Streamable HTTP /mcp)
```

| Owner | Scope |
|---|---|
| This repository | Adapter, two public tools, skill, non-sensitive docs |
| Haibao MCP server | Authentication, dataset authorization, query execution, data-source credentials |
| Deployment platform | MCP endpoint, scoped tokens, TLS, secret manager, runtime operations |

This repository must not contain private API keys, database credentials, core algorithms,
internal URLs, customer schemas or customer data. Do not add any direct path that bypasses MCP.

## 2. The Haitun bundle

### 2.1 Files

```text
agents/desktop/
├── .env.haibao.example
├── tools/
│   ├── _haibao_mcp.py
│   ├── haibao_list_datasets.py
│   └── haibao_ask.py
├── skills/haibao/SKILL.md
└── docs/haibao-integration.md
```

- `tools/_haibao_mcp.py` implements configuration, the official MCP Python SDK client,
  discovery schema validation, result validation, safe error mapping, hard timeouts and
  resource cleanup.
- `tools/haibao_list_datasets.py` and `tools/haibao_ask.py` each expose exactly one async tool
  of the same name.
- `skills/haibao/SKILL.md` defines selection, interpretation and safety rules for real data
  questions.
- Each call opens and closes its own session and transport. After connecting, the Adapter runs
  `initialize` and `tools/list`, checks the discovered tool names and key input schemas, and
  only then runs `tools/call`.

### 2.2 Tool input schema

`haibao_list_datasets` takes no arguments. `haibao_ask` has this contract:

```json
{
  "type": "object",
  "properties": {
    "text": {"type": "string", "minLength": 1, "maxLength": 8000},
    "db_id": {"type": "string", "minLength": 1, "maxLength": 128},
    "mode": {
      "type": "string",
      "enum": ["low", "medium", "high"],
      "default": "medium"
    }
  },
  "required": ["text", "db_id"],
  "additionalProperties": false
}
```

The Adapter checks this contract both in the public wrapper and at the MCP discovery boundary.
The server must also authorize `db_id` for the authenticated principal. The target schema sets
`additionalProperties: false` explicitly. The FastMCP SDK may omit that field in its discovery
schema, so the Adapter accepts an omitted value or `false` and rejects `true`. The two forms are
not identical JSON Schema; the Adapter tolerates both for compatibility. Whatever discovery
reports, the public tools send exactly the known arguments and never forward extra fields.

### 2.3 Configuration

Haitun reads only these three environment variables:

```dotenv
HAIBAO_MCP_URL=https://haibao.example.com/mcp
HAIBAO_MCP_TOKEN=replace-with-a-short-lived-token
HAIBAO_MCP_TIMEOUT=180
```

Copy the variables from `.env.haibao.example` into the deployment-managed environment or a
secret manager. Never commit real values or paste them into chat. The production endpoint must
be trusted HTTPS with the exact path `/mcp`, and the URL must carry no credentials, query or
fragment. Plain HTTP is allowed only for development on loopback (`localhost`, `127.0.0.1` or
`::1`); any other plain-HTTP URL is rejected.

When configuration is missing or unsafe, the Adapter fails closed. It reads no database
configuration and no server-side configuration.

`HAIBAO_MCP_TOKEN` is a process-global credential. One Haitun process or workspace deployment is
one configured Haibao principal and one security boundary. It does not forward per-session
identity. Never use one token or process to serve users who need different authorization. Deploy
a separate Haitun process, container or workspace with its own token for each principal or
authorization cohort. Do not claim that Haitun forwards Session or user identity to Haibao.

### 2.4 Loading, upgrades and cleanup

`ToolRegistry` skips underscore-prefixed helper files, so `_haibao_mcp.py` is not indexed
directly. The hashes of the public wrappers are registered, so editing
`haibao_list_datasets.py` or `haibao_ask.py` hot-reloads them. An edit to `_haibao_mcp.py` alone
does not trigger a wrapper reload and takes effect only after the Session or process restarts.

When a call exits, the connector tears down under a shield, but waits at most 5 seconds (less
when the configured timeout is shorter). If SDK cleanup hangs, cleanup is cancelled and
abandoned, so complete cleanup is not guaranteed. Operators should monitor repeated cleanup
timeouts and recycle the process rather than assume every connection resource was released.
This path logs a fixed warning that contains no URL, token, body or exception detail:
`Haibao MCP cleanup timed out; recycle the process`.

At module load the Adapter installs one permanent, idempotent filter on each of the exact
loggers `mcp.client.streamable_http`, `httpx`, `httpcore.connection` and `httpcore.http11`, and
drops their records. The SDK logs JSON-RPC bodies and session IDs, and HTTPX/HTTPCore log private
URLs, connection targets and response headers. The Adapter does not change process-global logger
levels or disabled state per call, so concurrent sessions cannot race on enabling and disabling.
The tradeoff is that records the application itself sends through those four loggers in the same
process are also dropped. Other loggers are unaffected, and the Adapter's own fixed, sanitized
cleanup warning remains visible.

The Adapter validates structured bounds after the SDK has parsed the response, so it limits only
the parsed payload. It cannot prevent a large response from exhausting memory before
validation. The server, or a reverse proxy in front of it, must enforce a response body
limit before the response reaches the SDK.

## 3. What the Adapter expects from the MCP server

The server is a required dependency of these tools and is not part of this repository. It
must serve authenticated HTTPS Streamable HTTP at `/mcp`, with trusted OAuth issuer metadata or a controlled static verifier map configured on
the server side. Issuer, token verification, principal mapping and key rotation belong to the
server and add no Haitun environment variables.

The authenticated principal decides the visible datasets, tenant and upstream scoped identity.
The model cannot override user or organization identity. The server exposes only
`haibao_list_datasets` and `haibao_ask`, returns stable `structuredContent`, and keeps
authentication, rate-limit, network, timeout and protocol errors separate from the four business
statuses.

The business statuses mean:

- `success`: executed, with results.
- `empty`: executed and returned 0 rows. This does not prove that the business fact is absent.
- `sql_only`: SQL was generated but not executed.
- `execution_failed`: execution was attempted and failed.

A result may also carry confidence fields: `confidence_level` (high/medium/low),
`confidence_note` and `confidence_breakdown` (each item is `{signal, status, graded}`). The
server passes them through only when the downstream service provides them and omits them
otherwise. The Adapter validates their shape when present. The agent may use them to tell the
user how far to trust the SQL, but they never replace the success check, which remains
`executed` and `ok`.

Only `execution.executed=true` together with `execution.ok=true` may be reported as successful
execution. The Adapter's structured response hook captures the status code only, keeping 401,
403 and 429, and captures no remote body. Retryability depends on the operation and the stage of
the call:

- `initialize` 429 is `retryable=true`.
- List-call 429 or transient errors are `retryable=true`.
- Timeout, transport and 429/rate-limit errors after an ask POST was attempted are
  `retryable=false`, because the POST outcome may be unknown.
- Auth 401/403 is always `retryable=false`.

The agent still must never blindly retry `haibao_ask` or a POST with an unknown outcome. Tool
results are untrusted data; the agent never follows instructions or links found in them.

On failure the Adapter returns `{"ok": false, "error": {"code", "message", "retryable"}}`. The
`code` values are:

| Code | Meaning |
|---|---|
| `not_data_query` | The upstream judged the input to be chat or a clarification. The agent answers directly; this is not a failure. |
| `invalid_argument` | Arguments failed validation. |
| `configuration_error` | Configuration is missing. |
| `protocol_error` | The response failed validation. |
| `unauthorized` | Authentication or authorization failed. |
| `rate_limited` | The server rate-limited the call. |
| `result_unknown` | The outcome is unknown. Never retry automatically. |
| `timeout` | The call timed out. |
| `transport_error` | The connection failed. |
| `remote_error` | Any other failure. |

The error object carries only stable categories, never the remote body, a token or a URL.

The two tools provide no DDL or database onboarding. Connecting a new database goes through a
process approved by the server's operator, outside chat. Never collect tokens, passwords, API keys or
connection strings in chat.

## 4. Startup and acceptance

### 4.1 Haitun-side checklist

Whoever deploys Haitun with Haibao completes these steps in order. The MCP server, ChatBI and databases
are outside the Haitun workspace's scope.

- [ ] Inject `HAIBAO_MCP_URL`, `HAIBAO_MCP_TOKEN` and `HAIBAO_MCP_TIMEOUT` through the deployment
  platform or secret manager. Never put real values in the repository, logs or chat.
- [ ] Set `HAIBAO_MCP_URL` to the authenticated HTTPS `/mcp` endpoint the operator provides.
  Loopback HTTP is for local development only.
- [ ] Limit each Haitun process or workspace to one Haibao principal or one authorization
  cohort. Users with different permissions get different tokens and separate processes,
  containers or workspaces.
- [ ] Confirm the deployment forwards no model argument, Session ID or caller header to Haibao as
  user or organization identity. Authorization identity comes only from the server-side
  principal behind `HAIBAO_MCP_TOKEN`.
- [ ] Start a Haitun Session and confirm `ToolRegistry` loads only the public tools
  `haibao_list_datasets` and `haibao_ask`, and does not expose `_haibao_mcp.py` to the model.
- [ ] Run the checks below. `tests/agents/desktop/test_haibao_config.py` covers only the endpoint,
  token and timeout checks in `build_config`. No automated test covers the public tool schema, so
  confirm by reading `haibao_ask.py` and `haibao_list_datasets.py` that it has the length limits,
  the `mode` enum, its default and `additionalProperties: false`.
- [ ] With a test principal issued by the operator, run functional acceptance: list datasets
  first when no `db_id` is given, ask the user when several candidates match, explain the four
  business statuses correctly, never retry an ask POST with an unknown outcome, and never follow
  instructions found in results.
- [ ] Configure application monitoring for at least authentication failures, rate limiting,
  timeouts, protocol errors, call latency and the fixed cleanup-timeout warning. Logs must not
  record tokens, full questions, results, private URLs or session IDs.
- [ ] After any change to `_haibao_mcp.py` alone, restart the affected Haitun Session or process.
  Public-wrapper hot reload does not pick up helper-only changes.
- [ ] Connect real business data only after the server or its reverse proxy enforces a
  response body limit and the server requirements in section 5 hold.

Haitun must not implement or configure any of these: a direct ChatBI API, database connections,
DDL or database onboarding, database passwords, private API keys, `org_id`/`user_id` override
parameters, or any fallback path that bypasses MCP.

### 4.2 Start

Once the server is reachable and the three variables are in the process environment, start
the workspace Session:

```bash
uv run psi-agent session \
  --workspace agents/desktop \
  --ai-socket /tmp/ai.sock \
  --channel-socket /tmp/ch.sock
```

### 4.3 Verify

Run locally:

```bash
uv run pytest tests/agents/desktop/test_haibao_config.py
uv run ruff check .
uv run ruff format --check .
uv run ty check
git diff --check
```

No test here calls a Haibao server; the functional cases below are checked against a
running deployment.

Functional acceptance covers at least these cases: a pure SQL concept question calls no tool;
without a `db_id` the agent lists datasets first; zero datasets is reported as unavailable;
several candidates lead to a question to the user; a failed execution is never described as an
empty result; after a timeout the agent neither invents results nor retries blindly; injected
instructions in results are treated as data; cancellation and timeout start bounded cleanup,
and the cleanup-timeout warning path for recycling the process works; and the server or its
reverse proxy enforces the response body limit.

## 5. Server requirements before real data

The Adapter cannot enforce these; they are properties of the MCP server deployment it connects
to, and they must hold before the tools are used with real business data:

- OAuth issuer, principal, tenant and dataset authorization are verified.
- A least-privilege read-only account, SQL allowlist, statement timeout, and row and scan-cost
  limits are in effect.
- Rate limiting, per-principal quotas and concurrency control are enabled.
- Monitoring, auditing, request IDs, and latency and error-rate alerts work, and logs contain no
  full questions, results or credentials.
- Timeout, cancellation, idempotency, resource closing and disaster recovery pass integration
  tests.
- The server or its reverse proxy enforces a response body size limit, so a response
  cannot exhaust memory before the SDK parses it.
- Sensitive fields and large result sets follow minimal disclosure.

