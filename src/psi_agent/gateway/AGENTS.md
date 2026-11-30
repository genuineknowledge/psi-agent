# Gateway layer

The Gateway is a standalone aiohttp process. REST manages AIs, Routers, Sessions and their titles, summaries, history and todos; the web UI gets chat SSE. AI, Session and Router run as in-process anyio tasks. Instance registries are in `psi_agent.runtime` (`runtime/AGENTS.md`).

## Architecture

- **Skeleton** (top level): `__init__.py`, `_core_entry.py`, `server.py`, `_defaults.py`, `_state.py`, `_openapi.py`, `_openapi_core.py`, `_secret_store.py`, `_secret_migration.py`.
- **`desktop/`**: the desktop product line (tray, webview, login, drive letters, SPA assets) and its route assembly `desktop/_routes.py`. Its middleware serves only the static frontend and `/health` to non-local callers; every other route needs a loopback peer, a loopback `Host` and no foreign `Origin`, which also stops DNS rebinding and cross-site requests.

Ownership follows which concepts the code knows, not who calls it. A module with no product words whose consumers are all on one product line lives with them until a second line needs it.

### Dependency direction

**One way: product package → skeleton.** These files never import the product package:

```bash
git grep -nE "^\s*(from|import)\s+.*gateway\.desktop" -- \
    src/psi_agent/gateway/server.py src/psi_agent/gateway/_defaults.py \
    src/psi_agent/gateway/_state.py src/psi_agent/gateway/_core_entry.py \
    src/psi_agent/gateway/_secret_store.py src/psi_agent/gateway/_secret_migration.py \
    src/psi_agent/gateway/_openapi_core.py            # must print nothing
```

Exceptions: `_openapi.py` imports product path fragments (dict data only), and `__init__.py` imports `DesktopGateway` lazily. `cli.py` is the aggregate CLI, not skeleton.

`desktop/entry.py`'s `register` callback calls `register_desktop_routes()` on the app from `create_core_app()`. The assembly stays in the product package; in `server.py` the skeleton would have to import `AttentionHub`, `AuthManager` and `UIPrefs`. gateway → runtime is one-way too (root `AGENTS.md` "Layout").

## Modules

| File | Notes |
|------|------|
| `__init__.py` | Shim for `psi-agent gateway --gateway desktop`; imports `DesktopGateway` lazily, because a top-level import pulls PIL in through `_tray` on every `psi_agent.gateway.*` import |
| `_core_entry.py` | `GatewayCore` + `run_core_gateway`, the whole lifecycle. Callbacks `register`, `pre_restore`, `extra_persist`, `serve`; also language values, `free_sentinel`, optional `guarded_id_prefix` / `guarded_workspace_root` |
| `desktop/entry.py` | `DesktopGateway` / `gateway-desktop`: nests `GatewayCore`, sets up auth, SPA, `/ui/*`, `/workspace/*`, tray, webview |
| `_defaults.py` | Brand literals and `resolve_default_*` / `read_install_language`; mechanics are in `psi_agent._workspace_paths` |
| `_state.py` | `GatewayState`: `{appdata}/state/latest.json`, rotated to `.prev`, plus timestamped snapshots. Read order `latest.json` → `.prev` → cwd `state/latest.json` → snapshots, newest first |
| `_secret_store.py` | Secrets in the OS keychain, else owner-only plain `{appdata}/secrets.json`; snapshots hold references |
| `_secret_migration.py` | Moves plain `api_key` into `SecretStore` as `api_key_ref`; rerunnable; writes the store before deleting plain text |
| `server.py` | `create_core_app()` and core handlers; paths share a source with `_openapi_core.py` |
| `_openapi*.py`, `desktop/_openapi.py` | `build_openapi_spec(desktop=)` lists only paths this process registered (`app["openapi_desktop"]`) |
| `desktop/_auth_manager.py` | Forwards to the cloud account service and holds login state; no vendor keys, no authorization decisions. `tempToken` never leaves the process. `bearer_token()` is the only token reader and never feeds a response |
| `desktop/_auth_store.py` | `{appdata}/auth.enc.json` + `device_key`; token in `SecretStore` as `token_ref`. On failed migration `credentialEncrypted` stays false. Windows `chmod(0o600)` leaves the ACL; the user-directory ACL protects it |
| `desktop/_ui_prefs.py` | `{appdata}/ui-prefs.json`, not `localStorage`: without `--listen` the port, and so the origin, changes each launch. Per machine, since auth can be off |
| `desktop/_spa_shell.py` | `inject_app_name()` replaces `__GATEWAY_APP_NAME__` (escaped) in `index.html`; the template must contain it |
| `desktop/_spa_assets.py` | Copies `spa-v2/dist` to `{appdata}/web/spa-v2/<index hash>/` and serves it, because a onefile unpack directory can vanish. Cleanup spares the last hour's writes and the newest old version so open tabs still load chunks. Unbuilt checkouts get `source="unbuilt"` and a build page |
| `desktop/_console_focus.py` | Re-launch or tray recall focuses a window titled with `app_name`; opens a page only if none matches. Do not revert to always opening one |
| `desktop/_webview.py` | pywebview; close reaches the loop through a `threading.Event` |
| `desktop/_attention.py` | `POST /ui/attention` → best-effort notice on a daemon thread. **Never** wait on the tray in a handler; pystray can block the loop |

## Gateway startup

`_core_entry.run_core_gateway()` owns the sequence; product lines do not copy it. ★ is a callback.

```
 1. Product-side argument checks first (no port, no state on failure): --browser excludes --webview; --webview and --tray need --icon
 2. Product side reads ui-prefs and installer language
 3. setup_logging(verbose)
 4. random_port() if --listen is empty; resolve default_agent / default_workspace / appdata
 5. AppData instance lock, else ValueError
 6. resolve_default_language; set PSI_APPDATA and HAITUN_LANG
 7. GatewayState, SecretStore, migrate_snapshot_secrets, then state.load()
 8. async with anyio.create_task_group()
 9. Build the managers
10. ★ pre_restore. desktop: AuthManager, aim._resolve_key, bind_cloud_tools, nudge_warm()
11. Restore AI → Router → Session → titles / summaries; skip_workspace_guard=True; failures only warn
12. start_soon(schedm.watch_loop)
13. create_core_app(...)
14. app["_persist"] = placeholder forwarder
15. ★ register. desktop: AttentionHub, register_desktop_routes; /auth/* only with authm
16. schedm.ensure(...) per restored workspace
17. Define _do_persist (managers + ★ extra_persist → state.save), fill the forwarder, persist once
18. runner.setup(), site.start()
19. ★ serve, default sleep_forever. desktop: webview / browser / tray
20. finally: shielded runner.cleanup(), cancel the group
```

- **`pre_restore` precedes AI restore.** An `Ai` key is fixed when its socket is built; a late `AuthManager` leaves restored free models on the sentinel and the first chat gets 401.
- **`AuthManager` stays on the side:** not in Sessions, ContextVars or snapshots.
- **The `_persist` placeholder breaks a cycle.** `register` reads it, while `_do_persist` needs what `register` builds. Without it `register` raises `KeyError`, which route-only tests never see.
- A snapshot agent that no longer exists is kept (warning only); only an empty one gets the default.

### Running two Gateways side by side

One AppData root allows one Gateway. `AppDataInstanceLock` (`psi_agent/_gateway_instance_lock.py`, an OS lock on `{appdata}/gateway.instance.lock`) raises `ValueError` when held, so two processes never overwrite each other's `state/latest.json`. Identity is the resolved AppData path, not the port. Give each instance its own `--appdata` and `--socket-path`; a shared socket prefix makes AI and Session addresses collide. Test: `tests/psi_agent/test_gateway_instance_lock.py`.

## Default agent, workspace and AppData

```text
Caller ── GET /defaults, POST /sessions { workspace?, agent? }
    ▼
SessionManager (fills defaults, injects appdata)
    ▼
Session: tools / system from agent, schedules from workspace
AppData: todos/, histories/, state/  (legacy {workspace}/.psi/todos/, {workspace}/histories/, cwd state/ still read)
```

New writes always go to AppData. `psi_agent._appdata` holds the helpers, outside the package to avoid import cycles. `PSI_APPDATA` reaches only this process and its children; siblings pass `--appdata` or ask `GET /defaults` (root `AGENTS.md` pitfall 24).

| CLI | Meaning |
|-----|------|
| `--default-agent` | Pack for new Sessions. Non-empty: the value as a directory, then `agents/<value>`, else `FileNotFoundError` listing packs; never reverse the order. Empty: `cwd/agents/<default>`, then cwd with `tools/` + `skills/`, then `agent=""` |
| `--default-workspace` | Empty: `{Desktop}/<default name>`; created in `SessionManager.create` |
| `--appdata` | Empty → `PSI_APPDATA` → `platformdirs`. **Never** hard-code `%AppData%` |
| `--scheduler-ai-id` | Scheduler AI; falls back to the entry's default AI, else only warns |
| `--auth-endpoint` | Empty → `PSI_AUTH_ENDPOINT` → `PSI_OFFICIAL_CLOUD_ORIGIN` / official build default (none in source). Unset everywhere = auth off. Prefix `PSI_AUTH_PREFIX` |

A Session whose recorded agent directory is gone is **not** moved to the default pack: `SessionInfo.agent_missing` is set, and chat returns `409` with recovery steps.

### Workspace path mechanics and literals are separate

`psi_agent/_workspace_paths.py` has the mechanics (`resolve_user_workspace`, `ensure_workspace_dir`, `resolve_agent_package`) and no brand words. `gateway/_defaults.py` has the literals (`DEFAULT_USER_WORKSPACE_NAME`, `DEFAULT_AGENT_REPO_CANDIDATE`, `DEFAULT_AGENT_SHORT_NAME_ROOT`). Test: `tests/psi_agent/test_workspace_paths.py`. Monkeypatch `psi_agent._workspace_paths.platformdirs`, not `_defaults`.

Callers never create scheduler Sessions: `POST /sessions` rejects `active_schedules`, `deactive_schedules`, `scheduler`.

## SchedulerManager

Invariant: root `AGENTS.md` pitfall 18; Session contract: `session/AGENTS.md` "Schedule flow"; code: `runtime/_scheduler_manager.py`.

- `ensure(workspace)` runs after `POST /sessions`, from product routes and at startup; `watch_loop` (every 30 s) catches the first `TASK.md`.
- `ensure` swallows errors and returns `""`, so it never breaks session creation.
- `list_all()` hides scheduler Sessions from `GET /sessions` and snapshots.

## System tray

- Left click shows the webview, else focuses an existing console, else opens a browser. `打开 {app_name}` does the same. Quit sets a `threading.Event`; `tray.stop()` is in the outer `finally`.
- pystray runs on a daemon thread; icon errors only warn.
- With a tray, closing the window hides it; without one, it exits.
- **The tray language is fixed at startup** from `UIPrefs.effective_language()`; pystray cannot change menus thread-safely. Its strings live in `_tray.py` because the menu exists before any page.

## AIManager key resolution

`AIManager._spawn` is the only key resolver, shared by `create` and `refresh_where`. Pass `max_context_tokens` explicitly (`-1` default, `0` off). Deleting an AI leaves its Sessions.

### Free-model key replacement

`desktop/_free_model.py`. The SPA sends the sentinel `haitun-default`; `_spawn` swaps in the login token only when **`base_url` has the auth service's origin** (scheme, host, port), so an edited snapshot cannot ship the credential elsewhere. The token lives only in `Ai`; `AiInfo.api_key` stays the sentinel. Signed out, the socket starts with an empty key and the SPA login gate is the backstop. `refresh_where` rebuilds matching sockets on login changes, since the dedup key cannot see the token. The sentinel must match in `desktop/_free_model.py` and `desktop/spa-v2/src/services/bootstrapAi.ts`.

### Desktop cloud tool credentials

`desktop/_cloud_tools.py` binds per pack path and reads `AuthManager.bearer_token` per request. No redirects, fixed cloud paths only, never a silent fallback to a local key. `SEARCH_MODE=byok` / `VISION_MODE=byok` connect directly.

## RouterManager wiring

Upstreams reference registered backends by `backend_type + backend_id + description`. `routing`: `router_ai_id` is the Selector and may be a candidate. `aggregation`: a dedicated Aggregator. `fallback`: `None`. Dependencies cannot change in place; deleting a referenced Router raises `RouterDependencyError` (409). Old `ai_id` entries migrate to `backend_type="ai"`.

## SessionManager wiring

`AIManager.get_socket` returns a path even for an unregistered AI (needed by restore); `RouterManager.get_socket` raises. `DELETE /sessions/{id}` also removes history, todos, segments, approval, title and summary. Todo segments come only from the `todo` tool's `merge` flag, not from user messages.

## AuthManager connection reuse

- `keepalive_timeout` outlasts the gaps between login steps but not the server's idle timeout; `ssl` uses `psi_agent._tls.client_ssl_context()`.
- `nudge_warm()` sends `GET /me` **without a token**: an expired token would 401 and clear credentials. `_warm()` swallows `Exception`, because one escaping `start_soon` tears down the task group.
- **Only idempotent GETs retry**, only on `ServerDisconnectedError`. A retried POST spends a verification code twice; a retried DELETE 404s. Do not widen to `ClientOSError`.

Cases: `tests/psi_agent/gateway/test_auth_connection.py`.

## REST API

The endpoint table is `docs/reference_en.md` "Gateway REST API" (twin `docs/reference.md`). Errors are `{"error": "message"}`.

- **`GET /sessions`:** `agent_missing`, `agent_id`, `method_resume` and `attentions` are computed per call and not snapshotted.
- **`GET /sessions/{id}/history`:** the user-visible projection, per `session/AGENTS.md` "History display allowlist" and "Session outcome table and state ownership". It strips `[SEND:]` / `[RECV:]` on this projection only; paths go in `sends` / `recvs`.
- **`/auth/*`:** never returns the token or `tempToken`; a new user gets `{registrationRequired: true, isNewUser: true}` from `verify`. `bind` returns 409 `identity_taken`, unbinding the last identity 409 `last_identity`. `logout` clears local state even when the cloud is unreachable. `devices` is always `{"devices": [...]}`.
- **Delete:** a Router still referenced returns 409.
- **`/workspace/browse`:** `path` is unrestricted by design (PathPicker).
- **`/workspace/file`:** only within the session's workspace; no `session_id` is 403. Upload-ledger files are checked by size + sha256 (409 `upload_changed`, 404 `upload_missing`, 413 `upload_too_large`, 403 `upload_unverifiable`).
- **`/health`:** `ok` means only that the process answers. **`/openapi.json`** is not every route.

## Recipient guard

The Gateway checks approval and forwards in the same request, never in the browser: backends can change between steps, and browser state dies with the random port.

- `GET /sessions/{id}/recipients` expands nested Routers and keeps rows for deleted AIs. It returns only the bare `host`, never the URL or `api_key`.
- `{appdata}/approvals/{session_id}.json` stores `{revision, recipients}`. Each row's private `_dest` comes from `AiInfo.effective_base_url` and is stripped by `_public_recipients`. A malformed record means not approved.
- One lock per session (`HistoryManager.approval_lock`); atomic rename; existence checked after locking so a deleted session's approval never returns.
- `_check_recipients` guards chat (before command hooks), `/summaries/generate` and `/titles/generate`. It returns 409 `recipients_changed` with `{revision, recipients, history_messages, backend}` before any forwarding when the backend is gone, `expected_recipients` differs from the current revision, or there is history but no matching approval. `approve_recipients` is written only when it equals the current revision. No history approves on the spot.
- REPL, CLI and Telegram clients on the channel socket bypass it.

Cases: `tests/psi_agent/gateway/test_session_recipients.py`, `tests/integration/test_model_switch_recipients.py`.

## Web UI chat protocol

`POST /sessions/{session_id}/chat` returns SSE frames `text`, `reasoning` (with `kind`), `blob`, `error`, `silent`, ending in `data: [DONE]`. Never wrap `agen.__anext__()` in `fail_after` for keepalive (pitfall 23). A failed keepalive write must propagate, or the Session finishes a turn the user stopped.

## Web console routes

The `GET /spa-v2/` redirect must be registered before `add_static(..., show_index=False)`, or it answers 403. Restart after `npm run build`. Tests: `tests/psi_agent/gateway/test_spa_routes.py`, `test_spa_assets.py`. Frontend: `desktop/spa-v2/AGENTS.md`.

## CLI integration

Keep `conf.arg(name="")` on the nested `GatewayCore`; without it tyro renders `--core.socket-path`. `--listen` needs a scheme: `127.0.0.1:18080` is read as a Unix socket path.

### The kernel does not know the product line

Skeleton imports must not pull product dependencies; `__init__.py` runs on every `psi_agent.gateway.*` import. Verify in a fresh subprocess via `sys.modules`. `scripts/check_repo_boundaries.py` (`kernel-literal`) also scans the gateway top level.

#### Gateway and agent are independent

The entry point picks HTTP surfaces; `--default-agent` picks the pack. They combine freely.

## Tests

`tests/psi_agent/gateway/` mirrors this directory. Integration tests drive Gateway, mock AI and a real Session over REST with `read_sse()`. See root `AGENTS.md` pitfalls 19 to 21.
