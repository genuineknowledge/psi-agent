# Session layer

Workspace resolution, the agent loop, tools, schedules, and HTTP/SSE to the Channel. Cross-layer rules are in the root `AGENTS.md`. Tests named by file alone are in `tests/psi_agent/session/`.

## Workspace and agent paths

| Field | CLI | Purpose |
|---|---|---|
| `Session.workspace` | `--workspace` | User's directory for relative IO; empty = `Path.cwd()`; `schedules/` loads here |
| `Session.agent` | `--agent` | Pack (tools, triggers, `systems/`, skills); empty = workspace |
| `Session.appdata` | `--appdata` / `PSI_APPDATA` | State root (root "History is JSONL") |

### Scope of `runtime_context` (deliberately narrow)

ContextVars serve workspace tools only; `SessionAgent`, registries, Gateway and Channel never read these getters.

- Writers: `SessionAgent.run`, `SessionAgent.handle_event`, `ScheduleRegistry._fire_tool`, all via `runtime_scope`. Unbound, tools fall back to the pack dir.
- Background tasks copy them, so `get_session_id()` works after the turn.
- `current_tool_ai_socket()` is set only while a tool is awaited (for `run_method` Step Sessions); no key or provider.
- `get_surface()` / `get_sender_id()` read only the leading block (`_leading_context_block`), so user text cannot impersonate it. Empty `user_key` takes the sender; a conflicting one is refused.
- Never in a ContextVar: AppData root, API keys, providers, Gateway config.

## Startup and SystemPrompt hooks

`Session.run()`: `setup_logging` → resolve paths → `SessionAgent.create()` → `agent.start_all(tg)` and `serve_session(...)` in one task group.

- Session id = `Conversation.session_id`; in module names only a registry key.
- Order: `system_before_turn` → `system_prompt_builder` → loop → `system_after_turn`. A positional parameter receives `user_message`.
- `system_before_turn`: exception, non-dict or timeout → `{}`; cancel propagates; prompt-only; skipped for `schedule.*`.
- `system_after_turn` runs after the final commit; exceptions log WARNING. Deliberate: after `start_all` it is a sibling task, not holding the chat SSE (Stop would stay lit). Without `start_all` it runs before `run()` returns.
- `SystemPrompt.ensure()`: empty history builds, checker True rebuilds, else unchanged.
- `_load_module()` finds the six hooks by `getattr`; a typo silently uses the default. Pinned by `EXPECTED` in `test_workspace_hook_contract.py`. Required: `system_prompt_builder`, `compact_history`.
- `PromptBudget.render()` is the prompt; non-zero `residual` logs WARNING. Workspace code logs with loguru; stdlib `logging` reaches no sink.

## Volatile per-turn context (turn context)
<!-- Cited as "每回合易变上下文" by agents/desktop/systems/system.py. -->

See root pitfall 22. `SystemPrompt.turn_context()` is stored on this turn's user row (`history_display.TURN_CONTEXT_KEY`) and folded after `content` only by `project_history_for_wire()`.

- In `_DISPLAY_ONLY_KEYS`: persisted, not in `/history`; old turns replay byte-identical.
- Missing builder, exception (ERROR), non-`str` or blank → no block; multimodal `content` is left unchanged.
- `turn_context_fn` / `compaction_fn` default to `None` (exception to pitfall 8): `None` means no hook.
- `USER.md` / `HEARTBEAT.md` stay in the prompt.

Tests: `test_turn_context.py`.

## Agent loop

`run()` needs no server. Steps: `_open_turn`, then per round `_assemble_request` / `_stream_reply` / `_dispatch_tools`, then one `_commit_*`. Every tool call passes `_admit_tool_call` before it runs. Tests: `test_turn.py`.

1. `handle_request()` → `ChannelAdapter.parse_request()` → `user_message` + `extra_params` (root principle 10).
2. `turn_lock()` is FIFO (`test_turn_lock_fifo.py`); `response.prepare()` is inside it.
3. `run()`: `ensure()` → turn context → yield pending schedule responses, `clear_pending()` only after all succeed → append and `commit()` the user row.
4. `AiClient.stream()` sends `history + tools + extra_params`.
5. `tool_calls` → `ToolCallConvergence.refusal_for()` → run → append, `commit()` → 4. At most `DEFAULT_MAX_TOOL_ROUNDS`.
6. `stop` → add missing `[SEND:]` → assistant `commit()` → refresh schedules → `_request_compaction()`; compaction runs after the lock.
7. `error` or several choices → `AgentError`, no assistant row. Zero choices = heartbeat.

### Adding missing `[SEND:]` (`send_delivery.py`)

Before `stop` is persisted, a path that passes a gate and is not in the reply gets a plain `[SEND:]` line.

- Name gate: `FILE_CREATE_TOOLS` (extend via `PSI_DELIVERY_FILE_CREATE_TOOLS`) returned `[OK] … to <path>` or JSON `ok: true` with a top-level path. Not `edit` / `bash` / `python_run`.
- Suffix gate: same shapes, suffix in `DELIVERABLE_SUFFIXES`; JSON with non-empty `text` is skipped.
- Both skip `tools/ skills/ schedules/ systems/ histories/ channel_events/ triggers/` segments.

Tests: `test_send_delivery.py`.

### Side-effect ledger and receipts (`side_effects.py`)

Reports only; no rollback or turn retry (a rerun repeats effects).

- New tools go in `TOOL_KINDS` (`classify_tool()`) or `test_side_effect_classification.py` fails; unregistered = `UNKNOWN`, never a read.
- Receipts and `turn_effects` show no argument or result text (deliberate): file name, link scheme and host, id key and length, exception type; commands show only the tool name.
- Receipts only on failure. The title line is the Channel's strip anchor (`_turn_receipt.py`).

### Unconfirmed-action reminder (`effect_reminder.py`, deliberate)
<!-- Cited as "未确认操作的提醒" by tests/psi_agent/session/test_turn_outcome_history.py. -->

After an `uncertain` effect, each request of the next interactive chat turn carries a one-time reminder. Calls are not blocked.

- Opens on an uncertain `turn_effects` entry; `pending_reminder(history)` reads raw JSONL.
- Closes when a reminded turn ends with `stop`: `receipt_delivered` goes on its user row in the same `commit()` as `turn_effects`. Never one too few: if that `commit()` fails, `finally` restores the key.
- Schedule, trigger, event, resumed and cloud turns (`cloud_reminder_enabled=False`) neither carry nor close it.
- Inbound `turn_effects` / `retry_draft` / `receipt_delivered` are stripped.
- Injected via `RequestAssembler.build(..., reminder=...)`, budgeted, never persisted or put in `turn_context`.

Tests: `test_effect_reminder.py`, `test_effect_reminder_turns.py`, `test_request_assembly.py`.

## Adapters and run outcomes

- `AiClient`: no timeout; `delta` may be `null`.
- `ChannelAdapter`: stateless; `write()` takes `_ChunkStream`, never imports `AgentRun` (cycle).

`run_streamed()` returns `AgentRun`; read `run.result` after exhaustion. `AgentRunResult` and `AgentError` are exclusive; break, cancel or disconnect → `None`. `stop_cause` and `model_finish_reason` are separate. Only `AGENT_TURN_LIMIT` yields user text (`MAX_ROUNDS_NOTICE`).

## Session outcome table and state ownership
<!-- Cited as "Session 层结果表与状态归属" by tests/psi_agent/session/test_turn_outcome_history.py. -->

Other docs link here.

### 1. Turn outcomes

| Case | `status` / `stop_cause` | Raw JSONL | `/history` | Markers |
|---|---|---|---|---|
| Completed | `COMPLETED` / `MODEL_COMPLETED` | user + tools + assistant | user + assistant | none |
| `length` etc. | `INCOMPLETE` / `MODEL_STOPPED` | user + assistant | same | `turn_effects` / `retry_draft` |
| Round limit | `INCOMPLETE` / `AGENT_TURN_LIMIT` | user + assistant + notice | user + assistant | same |
| No terminal marker | `INCOMPLETE` / `INVALID_MODEL_STREAM` | user + assistant if text | same | same |
| User stop | `INCOMPLETE` / `USER_STOPPED` | user + done tools + partial | `stopped: true` | `turn_stopped`, `turn_effects` / `retry_draft` |
| Error before tools | raises | user | user | `retry_draft`, empty `turn_effects` |
| Error after tools | raises | user + committed tools | user | `turn_effects` / `retry_draft` |
| Disconnect | raises | **turn removed** | nothing | logs |

- A stop keeps finished work for "continue". A disconnect cuts the turn (`_abandon_incomplete_turn`).
- The desktop Stop button aborts (disconnect row); no HTTP route calls `request_stop()`.
- Tests: `test_turn_outcome_history.py`.

### 2. State ownership

| State | Where |
|---|---|
| `messages` | memory + `{appdata}/histories/{id}.jsonl` |
| `committed_count`, exposure, activations | memory |
| `side_effects` | turn ContextVar; `turn_effects` on the user row |
| todos | `{appdata}/todos/{id}.json` |
| schedules | `{workspace}/schedules` |
| triggers, skills, tools, systems | `{agent}/…` |

### 3. What reaches the model

| Content | Sent |
|---|---|
| system prompt, turn context, tool schema (`EXPOSED.txt` + activation) | yes |
| reminder | this request only |
| `_DISPLAY_ONLY_KEYS` (`kind`, `created_at`, `thinking_ms`, markers) | no |
| `[SEND:]` / `[RECV:]` / elision handles | yes; stripped for users |

The pack's `AGENTS.md` / `TOOLS.md` are not sent (`agents/desktop/AGENTS.md`).

### 4. JSONL append and rewrite

Append only if history grew and file size matches; otherwise rewrite via a per-write temp file + `os.replace`. Every write takes a sequence number when called and publishes under one thread lock only if no later write landed, so a write abandoned by Stop cannot overwrite a newer one. Split on `\n`, never `splitlines()`. Rollback never undoes tool effects.

## Server routes

`POST /chat/completions`, `/events`, `/clear`, `/new`; `GET /files`.

- `GET /files` serves `[SEND:]` bytes. `file_serving.resolve_within_root()` resolves, then checks containment before existence; outside root, empty `workspace_path` or any `.private/` directory (never served, whatever the configuration) → 403. `MAX_FILE_BYTES` is mirrored in `channel/_file_bytes.py` (`tests/psi_agent/channel/test__file_bytes.py`).
- Known gap: no auth on any route. Any peer that can reach the port can drive the agent, so the boundary is who can reach it, or auth on every route. `tools/read.py` does not contain absolute paths.
- `/clear` and `/new` return JSON and refuse when busy: `Lock.acquire_nowait()` (raises `anyio.WouldBlock`) + `_compaction_in_flight` → 409 `busy_turn` / `busy_compaction`.
- `/clear`: `truncate_to(0)` + `commit`, clears `_pending_compaction`, keeps `peek_pending`, cooldown and memory; a failed write still returns `cleared`. `test_agent_clear_context.py`.
- `/new`: busy check only; the Gateway's `SessionManager` spawns and reroutes after `ready`. `test_agent_new_session.py`.

## Tool loading

- Scans `{agent}/tools/*.py` (skips `_*`), or `load_content_roots` with `PSI_CONTENT_ROOTS`, where `refresh()` rescans only the top layer.
- Parameters: `str`, `int`, `float`, `bool`, `list[X]`, `X | None`; Google-style docstrings; else skipped. Use `typing.get_type_hints()`.
- Last same-name tool wins. Exec in file-name order, not `glob` order, so `sys.path` preambles run first. Layers by `Layer.priority`.
- `_module_cache` keys `(layer_id, file_hash)`, built only in `_cache_key()`. Without `layer_id` workspaces share private modules (see `tool_layers.py`).
- Exposure (`tool_exposure.py`) narrows discovery, not capability: `ToolRegistry.get()` returns every tool (`test_tool_exposure_registry.py`). Each layer's `EXPOSED.txt` lists names; `tool_search` / `tool_describe` always present. `PSI_TOOL_EXPOSURE`: `layered` (default), `declared`, `off`; empty → full set. `tool_defs.py` renders after narrowing.
- Activation (`tool_activation.py`): a successful `tool_describe` appends a deep copy to `_activated_tools` after the frozen base. Add-only, not via `tool_search`, not persisted. `PSI_TOOL_ACTIVATION` (default on). `test_tool_activation.py`.

## Hot reload

Each `run()` calls `ToolRegistry.refresh()` by `FileEntry.file_hash` (pitfall 13). `ScheduleRegistry.refresh()` cancels old runners, swallows errors, and runs at turn start and after `stop`.

## Tool calls

- Accumulate by index: first non-empty `id` / `function.name`, concatenated `arguments`. Non-object `arguments` → error result.
- Tool-round reasoning goes back in full as `reasoning_content` (`history_display._rename_reasoning_for_wire`, projection only).
- `MAX_TOOL_RESULT_CHARS` (`truncate_tool_result()`) applies on persist and on projection, because an oversized request is rejected without a compaction signal. Idempotent (`_TRUNCATION_MARKER`), `role="tool"` strings only. `test_tool_result_truncation.py`.

### Turn convergence (`tool_convergence.py`, deliberate)

Over-limit calls are not sent; the replacement starts with `REFUSAL_PREFIX` and says what to do instead. Never empty, which reads as "still nothing".

- `UNPRODUCTIVE_LIMIT`: consecutive empty or failed calls per tool.
- `REPEAT_LIMIT`: per (tool, `sort_keys` args); above 1 because polling varies.
- `CALL_SURFACE_ERROR_LIMIT`: not found, empty name, bad JSON, wrong parameter; these must be `record`ed.
- Re-calls after information are counted (`retry_after_info_count`), not refused. Refusals do not count (`is_refusal_notice`). No carry-over between turns.

Tests: `test_tool_convergence.py`, `tests/agents/desktop/test_operative_claims.py`.

## Schedule flow

`_run_one()`: `anyio.sleep` → `_is_approved` and `HELD.json` → `turn_lock()` → `fire: tool` calls `ToolRegistry.get(tool)(**tool_args)` without the LLM, or `fire: prompt` runs `TASK.md` (`kind=schedule.silent`, `response_kind` from `visibility`).

- Activation: pitfall 18. Inactive entries load but get no runner.
- Croniter base is `datetime.now()` (with `TZ`), never a Unix timestamp (read as UTC).
- `run_once: true` deletes `TASK.md` on success; failure writes `HELD.json`. Tool exception = `uncertain`; missing tool or bad args = `failed`.
- `schedule_manage retry` writes `RETRY`; `uncertain` needs `confirm_uncertain` `true` / `"true"`. `test_schedule_registry.py`.
- `display` results come back via pending; `fire: prompt` never sends on its own.

## Stopping a turn (`SessionAgent.request_stop`)

Cancels `_turn_task` (set after the lock), since a tool blocked in `await` never checks a flag.

- Running chat turns only; else `False`. Cleared before `cancel()`.
- `run()` calls `_close_stopped_turn()`, returns `USER_STOPPED`, writes `[DONE]`.
- Roll back to `committed_count`, not `turn_start`: a dangling `tool_calls` row is invalid.

Tests: `test_stop_turn.py`.

## Resuming a turn (`live_agent.py`)

`resume_session_turn(session_id, content)` runs an ordinary turn when a detached task finishes.

- Indexed by session id; takes `turn_lock()`; must use a send tool to speak.
- `kind` defaults to `trigger.silent`; `chat` would show the instruction as a user message.
- No live agent → `False`; the caller notifies another way.
- It may cancel its own task via `TaskRegistry.forget_and_wait`.

## Event / Trigger protocol

`POST /events` → `SessionAgent.handle_event` → `TriggerRegistry` matches `triggers/*/TRIGGER.md` → `fire=tool|prompt`. New `event` or `source` values go in the pack's `channel_events/`; the kernel checks only `event_protocol._SOURCE_PATTERN` and owns the envelope shape.

- Envelope: `source`, `event`, `payload`, optional `raw_event` / `raw_payload`.
- Match `event` + `filter`, then `raw_event` + `raw_filter`. An empty filter matches nothing; use `{match: all}` (`MATCH_ALL`). `trigger_manage` rejects empty filters.
- `fire=tool` writes no history when `tool_result_is_noop`; a crash leaves no trace.
- Unset `event_payload_json` / `event_name` / `raw_event` / `event_source` come from `merge_event_tool_args`.

### History display allowlist (`history_display.py`)

| kind | Shown |
|---|---|
| `chat` | non-empty user / assistant |
| `schedule.display` / `trigger.display` | assistant |
| `*.silent`, `compacted`, legacy `chat_type=schedule` | no |

- User-facing projections strip `[SEND:]` / `[RECV:]` and handles via `strip_elision_handles`; requests keep handles. `ELISION_HANDLE_PREFIX` / `ELISION_HANDLE_TEMPLATE` are defined once.
- The Gateway imports these via `session/__init__.py`. `[SEND:]` decoding: `psi_agent/_send_markers.py`.

## History persistence

- `async with self._conversation` snapshots on first write; `commit()` saves; `__aexit__` rolls back. Checkpoints: user row, each tool batch, `stop`, unexpected `finish_reason`, round limit.
- Reasoning-only assistant rows are not written.
- A `tool_calls` row without its tool rows makes every later request 400. `_repair_dangling_tool_calls` inserts `MISSING_TOOL_RESULT_CONTENT` in the projection only, never on disk, and logs WARNING. `test_wire_toolcall_repair.py`.

## Context compaction

`psi_compaction` → `_request_compaction()` after `stop` → `drain_pending_compaction()` after the lock → `_maybe_compact()`: cooldown → snapshot (`covers=len(snapshot)`) → `compact_history` → hijack check → relock, write `role="compacted"`, `commit()`; watermark only on success. Projection drops what the last `compacted` row covers and merges its summary into the system prompt.

- All four entry points (`handle_request`, `handle_event`, schedule fire, `live_agent`) use `turn_lock()`, which compacts after release; miss one and that path never compacts.
- Cut by `covers`, never by row index. Failure writes nothing. `_compaction_in_flight` blocks a second drain. `test_compaction_off_lock.py`.
- `psi_agent.compaction` (`session/_compaction.py`) must be re-exported from `systems/system.py`. A custom one that ignores the incoming `compacted` row loses history each time.
- Hijack check (`_summary_looks_hijacked`, deliberate): the transcript is fenced in `<transcript>`; a hijacked summary is retried once, then not written. `MIN_SUMMARY_CHARS` needs `MIN_SOURCE_CHARS`; `HIJACK_ECHO_PREFIXES` is prefix-only. `test_compaction_prompt_injection.py`.
- Cooldown (`COMPACTION_COOLDOWN_FRACTION`, deliberate): the next compaction needs `prompt_tokens` growth of `threshold * COMPACTION_COOLDOWN_FRACTION`. Missing numbers fail open; negative growth always passes. `test_compaction_cooldown.py`.

### Request assembly (`request_assembly.py`)

`RequestAssembler.build()` is the only assembly point. Elision gives correctness; compaction gives quality.

- Shrink to `SHRINK_TARGET_FRACTION` at once; `_reapply_sticky_elisions` keeps earlier elisions.
- Replace `content`, never rows. This turn's rows are exempt (`begin_turn` / `end_turn`, cleared in `finally`). `test_turn_elision_watermark.py`.
- `render_sent_files_note` lists basenames without `[` `]`, never a `[SEND:…]` that would resend.
- Budget in characters, calibrated from `prompt_tokens`; default `protocol.DEFAULT_MAX_CONTEXT_TOKENS`.
- Over-budget floor still sends: `within_budget=False`, `reason="floor_exceeds"`, ERROR, `budget_overrun`. `tests/agents/desktop/test_operative_claims.py::test_floor_exceeded_is_reported_not_hidden`.

## Metrics (`psi_agent.metrics`)

- `event="turn"`: only in `SessionAgent._run_turn()`'s `finally` after `end_turn()`, under `CancelScope(shield=True)`. Capture per-delta data as it passes in `_stream_reply()`; it returns at `tool_calls`.
- `outcome` is separate from `stop_cause`. User stop: `user_stopped`, `cancelled`.
- Missing tokens → `None` (`AiClient._opt_int`), not 0.
- `event="compaction"`: in `_maybe_compact()`'s `finally`, after its early `return`s.
