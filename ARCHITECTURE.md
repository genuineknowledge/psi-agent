# Architecture

This is a tour of psi-agent for people who want to read or change the code. The rules an agent must follow when editing are in [AGENTS.md](AGENTS.md); each layer has its own `AGENTS.md` next to the code.

## Components

psi-agent splits an agent into processes that talk over sockets:

```mermaid
flowchart LR
    U([User]) --> C[Channel<br/>REPL / CLI / Telegram]
    B([Browser]) --> G[Gateway<br/>REST + Web Console]
    C -- channel socket --> S[Session]
    G -- channel socket --> S
    S -- AI socket --> R[Router<br/>optional]
    R --> A[AI]
    S -- AI socket --> A
    A -- HTTPS --> P[(LLM provider)]
```

| Component | Code | Role |
| --- | --- | --- |
| AI | `src/psi_agent/ai/` | Stateless forwarder to any LLM provider through [any-llm](https://github.com/mozilla-ai/any-llm). Several Sessions can share one AI. |
| Session | `src/psi_agent/session/` | The agent loop. Owns the conversation history, loads tools and the system prompt from the capability pack, runs tool calls, fires schedules, and compacts context. |
| Channel | `src/psi_agent/channel/` | A UI client. `repl` and `cli` for terminals, `telegram` for a bot. Keeps no history. |
| Router | `src/psi_agent/router/` | Optional, between Session and AI: routing, fallback, or aggregation across several models. |
| Runtime | `src/psi_agent/runtime/` | Registries and lifecycles for AI, Session and Router instances, used by the Gateway. Knows only the kernel. |
| Gateway | `src/psi_agent/gateway/` | One aiohttp process that serves a REST API and the Web Console SPA (`gateway/desktop/spa-v2/`), and runs AI, Session and Router as in-process tasks through Runtime. |

Started one by one (`psi-agent ai`, `psi-agent session`, `psi-agent channel repl`) the components are separate processes. `psi-agent run config.yml` starts a set from YAML as tasks in one process. `psi-agent gateway-desktop` starts the Gateway.

## Wire protocol

Every socket speaks [OpenAI Chat Completions](https://platform.openai.com/docs/api-reference/chat/streaming): a `POST /chat/completions` answered with a server-sent event stream of `chat.completion.chunk` objects, ending with `data: [DONE]`. The Session is a server on its channel socket and a client on its AI socket. Any request field other than `messages` passes through to the AI layer.

psi-agent adds a few fields, all defined in `src/psi_agent/protocol.py`:

- `delta.reasoning` carries model thinking and tool progress, tagged by `delta.kind`.
- `finish_reason: "error"` reports an upstream error after the stream has started.
- `finish_reason: "compaction_needed"` tells the Session the prompt is over its token threshold.

The transport is chosen by the address prefix in `src/psi_agent/_sockets.py`:

| Address | Transport |
| --- | --- |
| `./ai.sock` (a path) | Unix socket, POSIX only |
| `http://127.0.0.1:8080` | TCP |
| `\\.\pipe\psi-ai` | Named pipe, Windows only |

The Gateway's browser stream is a separate, simpler format (`{"type": "text", "text": ...}` frames). It is documented in [docs/reference_en.md](docs/reference_en.md#web-console-chat-protocol).

## Capability packs and tools

A capability pack is a directory. The Session loads it with `--agent` (or uses `--workspace` when `--agent` is omitted):

```
pack/
├── tools/*.py         # every public async def is a tool
├── systems/system.py  # optional hooks
└── skills/*/SKILL.md  # read by the pack's own prompt builder
```

`ToolRegistry` (`session/tool_registry.py`) loads each top-level `tools/*.py` whose name does not start with `_`. Every public `async def` becomes a tool; its signature and Google-style docstring become the JSON schema. Before each turn the registry hashes the files and reloads the changed ones, so editing a tool needs no restart. Files are compiled and executed from source, not imported, so a stale `.pyc` can never shadow an edit.

`SystemPrompt` (`session/system_prompt.py`) looks up six optional hooks in `systems/system.py`: `system_prompt_builder`, `system_prompt_rebuild_checker`, `turn_context_builder`, `system_before_turn`, `system_after_turn` and `compact_history`. A pack that omits `compact_history` gets the kernel's default summarizer. A seventh, `tool_permission`, gates tool calls. [`examples/a-all-hooks`](examples/a-all-hooks/) implements all of them.

The kernel never imports a pack. `agents/desktop` uses the same loading rules as the small examples.

## MCP servers

`McpConnections` (`session/mcp.py`) connects each configured server over stdio or streamable HTTP, lists its tools and adds them to the `ToolRegistry` as an entry with no file behind it, so a refresh before each turn keeps them. The connection runs in a task of its own because an MCP transport must close in the task that opened it; tool calls reach the open `ClientSession` from their own tasks.

## In-process use

`psi_agent.Agent` (`_agent_api.py`) builds the same `SessionAgent` from Python objects instead of a directory: `@tool` functions go into a `ToolRegistry`, and the system prompt and `Hooks` go into a `SystemPrompt`. The AI forwarder app from `ai/__init__.py` listens on a private loopback port inside the same process, so a Python user runs exactly the turn loop, tool dispatch and compaction that the socket deployment runs, with no second code path to keep in sync.

## Tool permissions

`ToolPermissions` (`session/tool_permissions.py`) holds ordered glob rules plus the pack's `tool_permission` hook. `SessionAgent._dispatch_tools` decides every call in a batch before any of them starts. An `allow` runs and a `deny` becomes a refusal row. An `ask` either calls an in-process `approver` or yields a chunk of kind `approval_request` and waits for `POST /approvals/{id}` on the Session socket. The Gateway forwards its own `/sessions/{id}/approvals/{request_id}` route there. A request still waiting when the turn ends is dropped, so nothing runs without an explicit yes.

## Schedules

A schedule is `schedules/<name>/TASK.md` in the workspace: a YAML header with `name` and `cron`, and a body sent as a message when it fires. `ScheduleRegistry` (`session/schedule_registry.py`) loads every entry, but a Session fires only the entries it was told to activate, and only those with an approval record in AppData (`session/schedule_approval.py`). The record is written when an agent creates the schedule through the `schedule_manage` tool, so a `TASK.md` copied in from elsewhere never runs on its own. Under the Gateway, `SchedulerManager` (`runtime/_scheduler_manager.py`) keeps one scheduler Session per workspace.

## Where state lives

There are three roots:

| Root | Holds | Set by |
| --- | --- | --- |
| Capability pack | tools, skills, system prompt | `--agent` |
| Workspace | the user's files, `schedules/` | `--workspace` |
| AppData | history, todos, schedule approvals, metrics, Gateway state | `--appdata`, `PSI_APPDATA`, or the OS user data directory (`Haitun/`) |

History is one JSONL file per session at `{appdata}/histories/{session_id}.jsonl`, committed turn by turn. Passing the same `--session-id` resumes it. Gateway state is `{appdata}/state/latest.json`; API keys go to the OS keychain through `gateway/_secret_store.py`.

## Where to start reading

| To understand | Read |
| --- | --- |
| The CLI and how components start | `src/psi_agent/cli.py`, `src/psi_agent/_run.py` |
| The protocol | `src/psi_agent/protocol.py` |
| The agent loop | `src/psi_agent/session/agent.py` (`SessionAgent.run` and its steps), `src/psi_agent/session/turn.py` |
| Tool loading | `src/psi_agent/session/tool_registry.py`, `src/psi_agent/session/mcp.py` |
| The Python API | `src/psi_agent/_agent_api.py` |
| Prompt hooks | `src/psi_agent/session/system_prompt.py` |
| Forwarding to a provider | `src/psi_agent/ai/server.py` |
| The Gateway | `src/psi_agent/gateway/_core_entry.py`, `src/psi_agent/gateway/server.py` |
| A full pack | `agents/desktop/README.md` |

Tests mirror the source tree under `tests/psi_agent/`; cross-process tests are in `tests/integration/`.
