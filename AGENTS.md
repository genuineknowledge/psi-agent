# AGENTS.md

Every `AGENTS.md` stays under 20,000 characters (Python `len(text)`). Long rules go in the layer they belong to; this file keeps one line pointing there.

This guide is for agents and people changing psi-agent. It holds the cross-layer rules. Each layer has its own `AGENTS.md` for the details; the table at the end says which one to read. For a human-oriented tour, read [ARCHITECTURE.md](ARCHITECTURE.md).

## Names

Each name means one thing. Do not use them interchangeably.

| Name | Means |
| --- | --- |
| Haitun (海豚) | The desktop product |
| psi-agent | The kernel, the command, the PyPI package, and the GitHub repository `genuineknowledge/psi-agent` |
| `psi_agent` | The kernel's import name |
| `agents/desktop` | The official desktop capability pack; its persona is Haitun |

Strings that have already shipped stay as they are: the `psi-agent` command, `import psi_agent`, the `--app-name` default `Haitun Agent`, the AppData directory `Haitun/`, the default workspace name `haitun交付`, and the free-model sentinel `haitun-default`.

## Design principles

The numbers are cited from code and tests. Do not renumber.

1. **Small core.** The kernel provides the wire protocol, component composition, and the loaders for tools and schedules.
2. **Behavior lives in the pack.** Tools and the system prompt load from the **agent** directory (`Session.agent`; when empty it is the workspace). The **workspace** is the directory the user opened, used for relative file IO; `schedules/` is the one thing loaded from it. **AppData** holds process state (todos, history, Gateway state).
3. **Stateless components.** The AI layer keeps no state. The Session keeps history in memory and persists it to AppData. The Channel keeps no history.
4. **Composition over inheritance.** Components join over sockets. The socket participants are AI, Session, Channel, and the Router between Session and AI. Runtime is a registry and Gateway is assembly; neither sits on a socket.
5. **Async everywhere.** All IO uses `anyio`. Avoid raw `asyncio` APIs and `pathlib` disk IO in async functions; where `anyio` cannot do the job, say why at the call site. `pathlib.Path` is a path value only; disk operations go through `anyio.Path`.
6. **No blanket suppressions.** `pyproject.toml` has no `per-file-ignores`. Every `# noqa` carries its reason on the same or the previous line. `# ty: ignore` has a budget (see "Lint and types").
7. **Exactly one choice per chunk.** Between Session and AI, every SSE chunk has one choice. More than one is an error; zero is a heartbeat and is skipped.
8. **No `sys.exit`.** Every `run()` must embed in any event loop. Errors are raised.
9. **`setup_logging` first.** A long-running component's `async def run(self)` calls `setup_logging(verbose=self.verbose)` before it creates sockets, restores state, or listens. The Gateway validates arguments first so a bad argument never leaves a port bound.
10. **Pass-through parameters.** Any request field from the Channel other than `messages` passes through to the AI layer.
11. **Precise types.** No bare `tuple` or `dict`; write `tuple[X, Y]` or the concrete type.
12. **Keyword style.** `__init__` parameter order matches assignment order. Connectors take explicit keywords (`path=`, `ssl=`).
13. **Cancellable.** Every `run()` can be cancelled from outside and cleans up in `finally`.

## Architecture decisions

**Three address forms.** `_sockets.py` picks the transport by prefix: `http(s)://host:port` is TCP, a bare path is a Unix socket (POSIX only), and `\\.\pipe\name` is a named pipe (Windows only). Default local addresses come from `runtime/_manager.py` and are scoped per project. A platform and address mismatch raises `ValueError` (pitfall 17).

**AI is the server, Session the client.** The AI layer is stateless, so several Sessions can share one AI backend.

**History is JSONL** at `{appdata}/histories/{session_id}.jsonl`, with a read-only fallback to the legacy `{workspace}/histories/`. `Conversation` gives turn-level `add / commit / rollback`. What each turn outcome leaves on disk is defined in `src/psi_agent/session/AGENTS.md`.

**Agent, workspace, AppData.** One pack can serve many workspaces. Todos, history and Gateway `state/` live in AppData (`platformdirs`, `--appdata`, `PSI_APPDATA`), never in the user's project. Path helpers are `psi_agent._appdata` and `psi_agent._workspace_paths`; both sit outside the gateway package, and brand defaults are passed in from `gateway/_defaults.py`.

**Socket files are not unlinked by the listener.** asyncio removes stale files before bind and unlinks on stop. Hot swap works because the address stays the same and `AiClient` opens a new connection per request.

**Method** is a pack feature, not a kernel one. See `agents/desktop/AGENTS.md`.

## Stack

| Area | Tool |
| --- | --- |
| Async | `anyio` |
| HTTP | `aiohttp` (Unix socket, TCP, named pipe) |
| CLI | `tyro` |
| REPL | `prompt-toolkit`, `rich` |
| Logging | `loguru` |
| Lint and format | `ruff` |
| Types | `ty` |
| Tests | `pytest`, `pytest-asyncio` (`asyncio_mode = "auto"`), `@pytest.mark.anyio` |
| Build | `uv`, `hatchling`, `hatch-vcs` |
| Python | >= 3.12; CI covers 3.12 and 3.14 |

## Commands

```bash
uv run ruff check .
uv run ruff format --check .
uv run ty check
uv run pytest
uv run psi-agent --help
uv build
```

## Layout

```
src/psi_agent/
├── cli.py                  # tyro entry point
├── _run.py                 # psi-agent run config.yml
├── protocol.py             # the only definition of the cross-component SSE protocol
├── _sockets.py             # transport by address prefix
├── _appdata.py             # AppData paths
├── _workspace_paths.py     # agent/workspace path mechanics; knows no brand names
├── _logging.py             # loguru setup
├── metrics.py              # jsonl metrics sink
├── ai/  session/  router/  channel/  runtime/  gateway/
```

Dependencies point one way:

- `runtime/` does not import `gateway/`.
- The gateway skeleton does not import `gateway/desktop/`; the product line attaches its routes through `register_desktop_routes()`. Ownership follows which concepts the code knows, not who calls it today.

`scripts/` holds repository tools; each script's docstring is its manual. After editing docs, run `uv run python scripts/check_doc_references.py`: every path and command named in the READMEs, `docs/`, `CONTRIBUTING.md`, every `AGENTS.md` and the pack README must exist.

`.gitattributes` pins text files to LF because the sdist inventory hashes them.

## Wire protocol

Components speak [OpenAI Chat Completions](https://platform.openai.com/docs/api-reference/chat/streaming) over HTTP/SSE:

- **AI socket:** the Session is the client and posts to `/chat/completions`, directly at an AI or at a Router.
- **Channel socket:** the Session is the server for `/chat/completions`.

The Gateway's browser SSE is a different format: frames carry `type` (`text`, `reasoning`, `error`), errors are `{"type": "error", "error": "..."}`, and the stream ends with `data: [DONE]`.

Extension fields:

- `delta.reasoning` carries model thinking and tool progress. `delta.kind` (`thinking`, `tool_call`, `tool_result`) is only valid on a frame that has `reasoning`.
- `delta.content` is the final answer text.
- `delta.tool_calls` accumulates tool call definitions.

Error and auxiliary frames:

1. Before `response.prepare()`: `{"error": {"message": "...", "type": "...", "param": null, "code": 400}}`.
2. After HTTP 200 is committed: a chunk with `finish_reason="error"` and `[Upstream Error]: ...` in `content`. This value is a psi-agent extension. The Session raises `AgentError` and does not write the turn to history.
3. Compaction: when prompt tokens exceed `max_context_tokens`, the AI layer appends a chunk with `finish_reason="compaction_needed"` and `psi_compaction: {needed, prompt_tokens, threshold}`. The two numbers are required; the Session uses them for the compaction cooldown.

### Protocol ownership

`psi_agent/protocol.py` is the only definition: the dataclasses, the `FINISH_REASON_*` constants, `AUXILIARY_FINISH_REASONS`, `is_terminal_finish()`, `parse_sse_data()`.

1. A new or changed `finish_reason` is a change to this one file. Add auxiliary frames to `AUXILIARY_FINISH_REASONS`; never hand-write `!= "compaction_needed"`.
2. An unknown `finish_reason` is terminal; `None` is neither terminal nor auxiliary. The Channel's end-of-stream rule is deliberately the opposite; see `channel/AGENTS.md`.
3. Parse every `data:` line with `parse_sse_data()`. The space after `data:` is optional, so `line[6:]` silently drops frames.

New code imports from `psi_agent.protocol`, not the re-exports in `session/protocol.py`.

## Logging

- Use `from loguru import logger`. Do not use `print()`; terminal output goes through `rich.console.Console`.
- INFO by default, DEBUG with `--verbose`. DEBUG logs every SSE chunk that crosses a protocol boundary. Tool timing is on the INFO result line (`elapsed_ms=N`); tools run concurrently, so do not infer timing from paired timestamps.
- Format: `time | level | session id | module:function:line - message`. An unbound session id prints `-`.
- `setup_logging` takes effect once. `psi-agent run` calls it first with `verbose=False`, so batch mode stays at INFO.
- The session id lives in a ContextVar in `_session_context.py` and is filled by a patcher, because `enqueue=True` sinks format in another process and cannot read ContextVars.
- Model wall time is measured only by `ai-turn open` / `ai-turn close` in `ai/server.py`; see `ai/AGENTS.md`.
- `PSI_DEBUG_MODULES` sends DEBUG for the listed modules to a rotating file; the location is in `docs/reference_en.md`. stderr is unaffected, unlisted modules still log WARNING and above to the file, and `_logging.py` must not import `_appdata.py`. The file holds real conversation content and is not redacted; turn it off when done and never copy it off the machine.
- `metrics.record(event, **fields)` appends to `{appdata}/metrics/{YYYY-MM-DD}.jsonl`. Callers supply every field, it swallows only `Exception`, and `PSI_METRICS=0` turns it off.

## Pitfalls

The numbers are cited from code and tests. Do not renumber.

1. **Stale socket files** are removed before bind. If removal fails, bind fails with `EADDRINUSE`. Windows uses named pipes and has no file.
2. **`anyio.Path` and `pathlib.Path` are not interchangeable.** Convert with `Path(str(p))` / `anyio.Path(str(p))`.
3. **Drain `subprocess.PIPE`** or the child hangs. Use `anyio.open_process`.
4. **No blocking APIs in async code:** use `anyio.open_process`, `anyio.run_process`, `anyio.sleep`, `anyio.Path().exists()`.
5. **System prompt errors are contained.** `system_prompt_builder()` may raise or return `None`; catch it on the first `run()`. A failing, non-`str` or empty `turn_context_builder()` means no block.
6. **Only `async def` loads as a tool.** Plain functions are skipped silently.
7. **Guard decoded JSON** with `isinstance` before `.get()` or indexing.
8. **Defaults over `None`.** Provide a default at construction, not a `None` check at every call site.
9. **Hash keys must match on load and lookup.** If load stores `file_path -> hash`, refresh must look up by file path.
10. **Log every chunk at DEBUG.** Raw lines are truncated at `_CHUNK_LOG_LIMIT`; `ai/server.py` also logs an untruncated field list.
11. **Inline a private method that has one caller.**
12. **A module function that serves one class becomes a `@staticmethod`.**
13. **Hot-reloaded tool and system files load with `read_text()` -> `compile` -> `exec`, never `importlib.util.exec_module`.** Its `.pyc` is validated by timestamp and size, so an edit that keeps the size reuses stale bytecode.
14. **Shield cleanup on startup failure too.** Protect `runner.cleanup()` with `CancelScope(shield=True)` in the `except` of `setup()` / `start()`, as `serve_ai` does.
15. **Parallel operations log in the same format** (build and rebuild both log `({len(sp)} chars)`).
16. **Consume async generators with `aclosing()`.** An early exit or cancel otherwise leaves `aclose()` to the GC. Wrappers must forward `aclose()`.
17. **Platform and address mismatch fails fast (deliberate).** `_sockets.py` raises `ValueError` for a bare path on Windows and for `\\.\pipe\...` elsewhere. From a POSIX shell, a pipe address is `'\\\\.\\pipe\\...'`.
18. **Schedules belong to the workspace; firing belongs to (session x schedule) (deliberate).** Every Session loads every entry and decides per entry: no whitelist fires nothing, `{"*"}` fires all, the blacklist subtracts. Each schedule must be active in exactly one Session or a reminder fires once per open session. Under the Gateway, `SchedulerManager` keeps one `("*",)` Session per workspace. A schedule also needs an approval record, written only by `schedule_manage create`.
19. **`tg.__aexit__(None, None, None)` does not cancel children.** It waits for resident servers and blocks forever. Call `tg.cancel_scope.cancel()` first.
20. **Do not hard-code socket path suffixes in tests.** `_socket_path()` has no `.sock` on Windows.
21. **Redirect the home directory by patching `Path.home()`.** Windows reads `USERPROFILE`, so `setenv("HOME")` alone writes into the real home. Add an assertion on where the file landed.
22. **Volatile content rides on the turn's user message, not the system prompt (deliberate).** The clock and similar blocks are rendered per turn and stored on the user row's `turn_context` key, then folded into `content` when projected for the model. This keeps the request prefix stable for prompt caching.
23. **A cancel scope cannot span a `yield`.** Put stream timeouts on a resumable reader or on the raw read, never on `__anext__` of an async generator, which ends the generator and silently truncates the stream. Test an early `break`.
24. **`os.environ` does not reach sibling processes.** A process that needs the Gateway's AppData root gets `--appdata` / `PSI_APPDATA` explicitly or asks `GET /defaults`.

## Tests

- Async tests use `@pytest.mark.anyio`.
- `tests/` mirrors `src/psi_agent/`; integration tests go in `tests/integration/`.
- Every directory under `tests/` has `__init__.py`; a missing one causes `import file mismatch`.
- `@pytest.mark.schedule` marks tests over 30 s.
- Tests never touch the system keychain: the root `conftest.py` forces the `keyring` fail backend.
- New socket tests use the `sock_dir` fixture, not `tmp_path` (macOS paths exceed the AF_UNIX limit).
- A socket file existing does not mean the server is ready; wait after `_wait_for_socket()`.

## Lint and types

- ruff selects `E, F, I, W, UP, ASYNC, SIM, C4, B, RUF, N, T20, PLC` with no per-file ignores.
- `ty check .` runs over the whole tree.
- Every file starts with `from __future__ import annotations`. Use `X | None`, `list[X]`, and `typing.Any`.

## Comments

- New code and comments are in English. When editing an existing file, keep its language consistent within the file.
- `刻意为之:` (deliberate) marks counter-intuitive behavior and is the repository-wide search term.
- Chinese comments avoid full-width `，（）：` (ruff RUF001-003).

## Definition of done

1. **Docs follow behavior.** A change to behavior, protocol, config or defaults updates the matching `AGENTS.md`, both READMEs and `docs/`. A protocol change updates `protocol.py`'s docstring and "Protocol ownership" above. An `AGENTS.md` rule is a constraint that types, names and tests cannot express, three to five lines, written once in the layer it belongs to. The reason behind it goes in the docstring of the test that pins it.
2. **Logging matches its neighbors.** SSE chunks at DEBUG, tool timing and lifecycle at INFO, recoverable errors at WARNING, unrecoverable at ERROR.
3. **Cancellation is safe.** Nothing leaks on cancel. Cleanup across `await` is shielded. Never swallow cancellation with `except BaseException`.
4. **Tests cover the change.** Unit tests for logic; integration tests for anything crossing a socket.

## What to read before changing what

Layer paths omit `src/psi_agent/`.

| Change | Read first |
| --- | --- |
| SSE protocol, `finish_reason` | `protocol.py` docstring; "Protocol ownership" above |
| AI forwarding, turn markers | `ai/AGENTS.md` |
| Agent loop, turn outcomes, compaction | `session/AGENTS.md` |
| Tool loading and hot reload | `session/AGENTS.md`; pitfalls 6 and 13 |
| Prompt hooks, volatile context | `session/AGENTS.md`; pitfall 22 |
| Schedules | pitfall 18; `session/AGENTS.md`; `gateway/AGENTS.md` |
| Router | `router/AGENTS.md` |
| Channels | `channel/AGENTS.md` |
| Instance registry, socket paths | `runtime/AGENTS.md` |
| Gateway REST, startup, routes | `gateway/AGENTS.md`; endpoint table in `docs/reference_en.md` |
| SPA | `src/psi_agent/gateway/desktop/spa-v2/AGENTS.md` |
| Desktop pack tools, skills, prompt | `agents/desktop/AGENTS.md` |
| Release checks | docstrings of `scripts/check_sensitive_content.py`, `scripts/check_license_exceptions.py`, `scripts/_inventory.py` |
| READMEs and reference | `CONTRIBUTING.md`. READMEs cover getting started; reference material is in `docs/reference.md` / `docs/reference_en.md`, kept section-for-section. Run `scripts/check_doc_references.py` and `scripts/readme_journey.py` afterwards |
