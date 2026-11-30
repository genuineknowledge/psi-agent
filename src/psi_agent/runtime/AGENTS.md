# Runtime layer

## Overview

Runtime owns the **registries and lifecycles of AI, Session and Router instances**. It also holds the managers that project what those instances write to disk into structures the frontend can render (title, summary, history, todo).

This layer knows only the kernel: `psi_agent.session`, `psi_agent.ai`, `psi_agent.router`, `psi_agent.protocol` and `psi_agent.channel._core`. It knows **no** surface: no web UI, no chat platform, no desktop tray, no login.

## Dependency direction

```
gateway/  ──→  runtime/  ──→  session/ ai/ router/ protocol/ channel._core
```

The direction is one-way. The gateway assembles these managers and wires them to REST and the web UI (`gateway/server.py`, `gateway/_core_entry.py`); runtime knows nothing about the gateway. After changing this package, this command must print nothing:

```bash
git grep -n "from psi_agent.gateway" -- src/psi_agent/runtime/
```

The shared helpers outside the package (`psi_agent._appdata`, `psi_agent._workspace_paths`, `psi_agent._sockets`) sit outside both gateway and runtime on purpose, so this package never imports a product package to get a path. Brand literals (the default workspace name `haitun交付`, the candidate pack directory names) stay in `gateway/_defaults.py` and are passed in by the caller as arguments.

`psi_agent.runtime` (this package, instance registration and lifecycle) and `psi_agent.session.runtime_context` (ContextVar scope within one agent run) only share a name and do not shadow each other. Always import them by fully qualified name.

## Modules

| File | Responsibility |
|------|------|
| `_manager.py` | Shared helpers (`_new_uuid`, `_noop`, `_socket_path`, `_ensure_socket_dir`, `_remove_socket`, `_wait_socket`) |
| `_ai_manager.py` | `AIManager`: AI instance registry, lifecycle and `AiInfo`. `effective_base_url` exists only at runtime; it is not snapshotted and not sent to the SPA (see `gateway/AGENTS.md` "Recipient guard"). `_resolve_key` is injected by the caller and returns the key unchanged by default |
| `_router_manager.py` | `RouterManager`: Router instance registry, typed AI/Router dependency resolution, lifecycle |
| `_session_manager.py` | `SessionManager`: Session instance registry, lifecycle and `SessionInfo`. `agent_missing`, `attentions` / `attention` and `method_resume` are recomputed in `list_all` and not snapshotted. `agent_id` is taken directly from `Session.resolved_agent_path` (the resolution the Session made when loading tools); the Gateway does not resolve it again |
| `_scheduler_manager.py` | `SchedulerManager`: exactly one fully active (`active_schedules=("*",)`) scheduler Session per workspace, hidden from the SPA and the state snapshot. Created on demand; the rule is root `AGENTS.md` pitfall 18 |
| `_title_manager.py` | Session title CRUD and AI generation |
| `_summary_manager.py` | Task summary CRUD and AI generation, persisted alongside titles |
| `_chat_manager.py` | SSE chat management (reuses `ChannelCore`); uploads and their ledger are described below |
| `_history_manager.py` | Reads JSONL history (`{appdata}/histories/{session_id}.jsonl`, with the legacy `{workspace}/histories/` also read; delete clears both). `read_approval` / `write_approval` / `copy_approval` store the recipient list the user approved (`{appdata}/approvals/{session_id}.json`, one lock per session) |
| `_todo_manager.py` | Reads session todos (`{appdata}/todos/{session_id}.json`, with the legacy `{workspace}/.psi/todos/` also read) |
| `_session_relocate.py` | Copies a session's history and todos inside AppData on `POST /sessions/{id}/relocate` |

### Socket paths and readiness

- `_socket_path()` builds a local address per platform: POSIX `/tmp/{prefix}/{kind}/{id}.sock`, Windows `\\.\pipe\{prefix}\{kind}\{id}`, where `kind` is `ais`, `channels` or `routers`. The platform branch is required (root `AGENTS.md` pitfall 17). Tests must not hard-code `.sock` (pitfall 20).
- `_wait_socket` polls `GET http://localhost/` for at most `_SOCKET_READY_TIMEOUT_SECONDS` and raises `TimeoutError`. `create()` catches it and rolls back (pop the entry, cancel the scope, remove the socket, `_persist`). The bound is required: without it a service that never starts hangs the REST request and the rollback never runs. Keep it generous so a slow machine's cold start is not killed.

A scheduler Session id looks like `scheduler-<first 16 hex chars of the workspace sha256>`.

### An upload and its ledger row live and die together

In `_chat_manager.py`, an uploaded file and its ledger row either both exist or neither does:

- If the ledger write fails or is cancelled before it lands, delete the file just written and its `{date}/{upload_id}/` directory, yield one `error` frame to this request and stop. Do not run the turn with an attachment that cannot be opened.
- Each append runs entirely inside `CancelScope(shield=True)` and writes the whole line in one `write` (binary, ending in `\n`). Check the returned byte count and treat a short write as a failure.
- Before appending, under a per-path lock, truncate any fragment after the last `\n`. The reader (`_appdata._terminated_lines`) ignores a final line without a newline and skips only the offending line on invalid UTF-8.
- No session or no AppData means "not recorded", not a failure; the file is kept.

## Workspace guard in `SessionManager.create`

The fallback at the end of `create()`, `workspace.strip() or self._default_workspace or os.getcwd()`, is right for a single-user desktop. If a Gateway is shared, a caller that forgets the workspace would write into the shared root. The guard therefore sits in `create()`, which every session-creating path goes through:

- `_guarded_id_prefix` and `_guarded_workspace_root`: both fields are injected by the caller (`run_core_gateway(guarded_id_prefix=..., guarded_workspace_root=...)`); this package knows no product prefix. When they are empty the guard is off.
- The guard runs before the fallback. Once the fallback applies, a missing workspace can no longer be told apart.
- If the id has the prefix and no workspace was given, or the workspace is not strictly under the root (the root itself does not count), raise `ValueError` and derive no default. Use `_workspace_paths.is_strictly_under`, not a bare `startswith`, and do not resolve symlinks.
- `skip_workspace_guard=True` is only for state restore, so a restart never silently rewrites an existing session's workspace.

Cases: `tests/psi_agent/gateway/test_session_workspace_guard.py`.

## Tests

The tests live in `tests/psi_agent/gateway/` (`test_manager.py`, `test_session_manager.py`, `test_router_manager.py`, `test_scheduler_manager.py`, `test_history_manager.py`, `test_todo_manager.py`, `test_summary_manager.py`, `test_chat_manager.py`), because most of them assert through REST via `create_core_app()`. To run only this subtree, put `-o testpaths=` before the path:

```bash
uv run pytest -o testpaths= tests/psi_agent/gateway -q --no-cov
```
