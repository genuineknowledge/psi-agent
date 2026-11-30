# psi-agent reference

> [中文](reference.md)

This page covers commands, addresses, environment variables, debug logs, where conversation history is stored, the Gateway interface, and how to check an installer. If this is your first time, start with the Quick Start in the [README](../README_en.md).

## CLI overview

The subcommands listed by `psi-agent --help`:

```
psi-agent
├── run                       # Launch components from a YAML config (psi-agent run config.yml)
├── ai                        # Unified AI backend, forwards to any LLM provider
├── session                   # Session layer entry point and orchestration
├── channel                   # User interface channels
│   ├── repl                  # Interactive REPL
│   ├── cli                   # One-shot message
│   └── telegram              # Telegram bot
├── gateway                   # Deprecated; use gateway-desktop
├── gateway-desktop           # Desktop Gateway: REST core, spa-v2, tray and webview, login
├── router                    # Run one explicitly selected Router mode behind a shared entry point
└── logs                      # Delete zero-byte psi-debug-*.log files that never got any content
```

`gateway` is kept only so old launch commands keep working. New deployments should use `gateway-desktop` directly.

## Running the components separately

To watch one component on its own, start each in its own terminal. These addresses are for macOS and Linux:

```bash
# terminal 1
uv run psi-agent ai \
  --provider openai \
  --model gpt-4o-mini \
  --base-url https://api.openai.com/v1 \
  --session-socket ./ai.sock

# terminal 2
uv run psi-agent session \
  --workspace ./examples/a-simple-bash-only \
  --channel-socket ./channel.sock \
  --ai-socket ./ai.sock

# terminal 3
uv run psi-agent channel repl --session-socket ./channel.sock
```

Terminal 1 reads the key from `PSI_AI_API_KEY`, or you can pass `--api-key`. To send a single message, replace terminal 3 with `psi-agent channel cli --session-socket ./channel.sock --message "..."`.

In Windows PowerShell, lines continue with a backtick and the addresses are named pipes:

```powershell
uv run psi-agent ai --provider openai --model gpt-4o-mini `
  --base-url https://api.openai.com/v1 --session-socket '\\.\pipe\psi-ai'
uv run psi-agent session --workspace ./examples/a-simple-windows `
  --channel-socket '\\.\pipe\psi-chan' --ai-socket '\\.\pipe\psi-ai'
uv run psi-agent channel repl --session-socket '\\.\pipe\psi-chan'
```

With [Nix](https://nixos.org/) and flakes enabled, you can start a headless Gateway without installing Python or Node:

```bash
nix run github:genuineknowledge/psi-agent -- gateway-desktop --listen http://127.0.0.1:8080
```

`nix develop` enters a shell with Python, `uv` and `node`.

Without `--listen`, the Gateway listens on a random port on `127.0.0.1` and logs the address. `--listen` needs the `http://` prefix. From a source checkout without a built frontend, the browser shows a page with build instructions. `--tray`, `--browser`, `--webview` and `--socket-path` are described in the [Gateway layer design doc](../src/psi_agent/gateway/AGENTS.md#cli-integration).

In batch mode `psi-agent run` fixes the log level at INFO and ignores `verbose` in the YAML. For DEBUG logs from selected modules, use `PSI_DEBUG_MODULES` below.

## Transports

All components detect the transport from the address prefix:

| Address format | Transport |
|----------|------|
| `./ai.sock`, a filesystem path, relative or absolute | Unix socket, POSIX only |
| `http://127.0.0.1:8080` | TCP |
| `\\.\pipe\name` | Named pipe, Windows only |

The AI and Session components do not need to know which connection is used; `_sockets.py` handles it in one place.

A named pipe is the name the three processes use to find each other on Windows; it is not a file on disk. The address the program must receive is always this string, starting with exactly two backslashes:

```text
\\.\pipe\psi-ai
```

`\\.\pipe\` is the prefix Windows requires, and `psi-ai` is the name chosen for this example. Between Session and REPL, use another name, `\\.\pipe\psi-chan`, with the same prefix. With one backslash too few it becomes `\.\pipe\psi-ai`, which the program does not accept and rejects with `ValueError`.

The same address has to be written differently in different places: some places turn every two backslashes into one, so you write twice as many, and after that the program still receives the string above. Every row below was checked on Windows. The code column can be copied whole, but only into the place named in that row:

| Environment | Spelling | Notes |
|------|------|------|
| cmd | `psi-agent ai --session-socket \\.\pipe\psi-ai ...` | Write it literally |
| PowerShell | `psi-agent ai --session-socket '\\.\pipe\psi-ai' ...` | Single quotes or no quotes both pass it literally |
| Git Bash / MSYS | `psi-agent ai --session-socket '\\\\.\\pipe\\psi-ai' ...` | Even inside single quotes, write every backslash twice; the shell removes one layer. The REPL also has to be started with `winpty` |
| YAML (`psi-agent run`) | `session_socket: \\.\pipe\psi-ai` | Unquoted or single-quoted is literal; inside double quotes write `"\\\\.\\pipe\\psi-ai"` |

> **Windows note**: Windows has no Unix sockets, and asyncio there has no `create_unix_connection`. So a filesystem path on Windows is **rejected outright with a clear `ValueError`** instead of falling back to a Unix socket and failing deep inside aiohttp with a context-free `NotImplementedError`. On Windows use a named-pipe address `\\.\pipe\name`; the spelling for each environment is in the table above.

> **POSIX note**: Conversely, named pipes only work on Windows, because they need asyncio's `ProactorEventLoop`, a class that does not exist on other platforms. So passing `\\.\pipe\name` on Linux/macOS is also **rejected outright with a clear `ValueError`** instead of letting aiohttp's internal platform check fail with a context-free `AttributeError`. On POSIX use a filesystem path or a TCP address.

Protocol errors between components take two forms.

The first is at the HTTP level, outside the stream. When request parsing fails, the response is an HTTP error status with a JSON body like this:

```json
{
  "error": {
    "message": "...",
    "type": "...",
    "param": null,
    "code": 400
  }
}
```

The second is at the SSE level. An error after HTTP 200 has been returned is sent down the stream as a ChatCompletionChunk. `finish_reason` set to `error` is a psi-agent extension that appears only on the sockets between components; the stream the Gateway sends to the browser does not have it. The Gateway always sends `[DONE]`, the Session sends it only on success, and the AI never sends it: the end of the stream is the end of the response.

```text
data: {"id": "error", "choices": [{
  "index": 0,
  "delta": {"content": "[Upstream Error]: ..."},
  "finish_reason": "error"
}]}
```

## Environment variables

| Variable | Purpose |
|------|------|
| `PSI_AI_PROVIDER` | AI provider, for example openai, anthropic, gemini |
| `PSI_AI_MODEL` | Model name |
| `PSI_AI_API_KEY` | API key |
| `PSI_AI_BASE_URL` | Upstream base URL |
| `PSI_MAX_CONTEXT_TOKENS` | Prompt-token threshold that triggers context compaction. Unset means 200000; `0` disables compaction |
| `PSI_TOOL_PERMISSIONS` | Per-tool rules when `--tool-permissions` is not given, such as `bash=ask,delete_*=deny`. Unset allows every tool |
| `PSI_CONTENT_ROOTS` | Extra roots whose `tools/` load below the pack's, as `name=path` entries separated by the OS path separator. A later entry wins over an earlier one on a same-named tool, and the pack wins over all of them. Unset means only the pack's `tools/` |
| `PSI_APPDATA` | AppData root, holding history, todos and Gateway state. Unset uses `Haitun/` under the user data directory |
| `PSI_TELEGRAM_BOT_TOKEN` | Telegram bot token |
| `PSI_TELEGRAM_PROXY` | SOCKS5 proxy for Telegram |
| `PSI_DEBUG_MODULES` | Modules that write DEBUG logs, comma- or semicolon-separated. Unset means no debug log file is created |
| `PSI_DEBUG_LOG_PATH` | Debug log path, may contain `{pid}`. Unset means it is derived from `PSI_APPDATA` |

CLI arguments take precedence over environment variables. The AI arguments provider, model, api_key and base_url, and the channel auth arguments, are optional and fall back to environment variables when omitted. The socket path arguments `--session-socket`, `--channel-socket` and `--ai-socket` are required.

## Where the targeted DEBUG log is written and what it holds

The file exists only when `PSI_DEBUG_MODULES` is set; it is off by default. For example, set `PSI_DEBUG_MODULES=psi_agent.ai.server,psi_agent.channel._core`. The stderr level does not change.

The location is chosen in this order. `PSI_DEBUG_LOG_PATH` wins when set, and it may contain `{pid}`. Otherwise the file is `<PSI_APPDATA>/logs/psi-debug-<pid>.log`. When neither is set, it goes to `logs/` under the system user data directory, which `platformdirs` picks for the app name `Haitun`. Each process gets one file, rotated at 20 MB, with 10 files kept and gzip-compressed, so a process uses at most about 200 MB of disk. A process with nothing to log creates no file.

The file holds only DEBUG records from the modules you list; unlisted modules still log WARNING and above. With `psi_agent.ai.server` listed, the file holds **the requests sent to the model and the raw stream the model returns**, which means **real conversation text, tool output, file contents and user identifiers**, and it is **not redacted**.

The log is off by default; turn it off again when you are done. Do not copy the file off the machine or paste it into tickets or chat. To clean up, delete `psi-debug-*.log*` in that directory. `psi-agent logs` only removes empty 0-byte files.

## Conversation history persistence

The Session persists conversation history to `{appdata}/histories/{session_id}.jsonl`. `{appdata}` is **not under the workspace**; it resolves in this order:

| Priority | Source | Value |
|--------|------|------|
| 1 | `--appdata` CLI flag | That path |
| 2 | `PSI_APPDATA` environment variable | That path |
| 3 | Default (both empty) | `Haitun/` under the OS user data directory |

The default comes from `platformdirs`. On Windows it is `%LOCALAPPDATA%\Haitun`, that is `C:\Users\<user>\AppData\Local\Haitun`; on macOS `~/Library/Application Support/Haitun`; on Linux `~/.local/share/Haitun`. The directory is created on first write, with a `.gitignore` inside it.

Reads look in `{appdata}/histories/` first and fall back to the legacy path `{workspace}/histories/{session_id}.jsonl`. **New writes always go to AppData.** The legacy path is read-only and exists only for history files written before the move to AppData.

To keep history inside the workspace, for example to package or mount it with the project, set `--appdata` or `PSI_APPDATA` explicitly, such as `--appdata ./workspace/.psi/appdata`.

Without `--session-id` a UUID is generated. Pass your own ID to continue an earlier session; it may contain only `[a-zA-Z0-9_-]`.

History files are JSONL, one message per line, written atomically: a temp file is written and then moved into place with `anyio.Path.replace`.

History is **committed per turn**. The user message is written immediately as the crash baseline, and tool rounds and the final answer are committed at their own checkpoints. What a model error, a user stop and a client disconnect each leave on disk and in the UI is in the "Session outcome table and state ownership" section of the [Session layer design doc](../src/psi_agent/session/AGENTS.md).

Starting again with the same `--session-id` continues the previous history. The address follows the platform:

```bash
# macOS / Linux
uv run psi-agent session --session-id mychat --channel-socket ./channel.sock --ai-socket ./ai.sock
```

```powershell
# Windows. ./channel.sock is rejected outright here
uv run psi-agent session --session-id mychat --channel-socket '\\.\pipe\psi-chan' --ai-socket '\\.\pipe\psi-ai'
```

## Schedules

A schedule is `schedules/<name>/TASK.md` in the workspace. The header has `name` and `cron`, and the body is sent to the model as a message when it fires.

A schedule fires only when two conditions hold. First, it has an approval record. The record lives in AppData and binds the task's content, the workspace and the capability pack; a change to any of them needs a new approval. Only the `schedule_manage` tool writes that record, when an agent creates the schedule, so a `TASK.md` written by hand or shipped inside a project is listed but never fires. Second, the Session running it has activated it.

Every Session reads every schedule in the workspace but fires only the ones it activated. `--active-schedules a,b` activates those two, and `--active-schedules '*'` activates all of them, including ones created after startup. `--deactive-schedules x` removes names from that set, and removal wins. By default nothing is activated. "Everything except these" is `'*'` plus a deactivation list, because an enumerated list cannot cover schedules created later.

Each schedule must be activated by exactly one Session, or one reminder fires once per open session. The Gateway keeps exactly one scheduler Session per workspace that activates everything. `psi-agent gateway-desktop --scheduler-ai-id` chooses its AI; when it is empty, no scheduler Session starts.

Each schedule loads and runs on its own. A read error, a YAML error or an invalid cron skips only that schedule. Edited task files are hot-reloaded. A firing schedule takes the session lock, so schedules in one Session run one at a time.

## Turn context and prompt caching

`turn_context_builder` runs every turn, and its output is appended to this turn's user message rather than to the system prompt. There are two reasons. Rebuilding the system prompt every turn would rescan the whole capability pack. And providers cache by request prefix: the system prompt is the front of the request, so changing it every turn, even only its last line, means the cache can never hit. Volatile content at the end of the request changes only that turn and keeps the prefix stable, which is what caching needs. The framework does not turn caching on for you; for example, Anthropic's [prompt caching](https://docs.anthropic.com/en/docs/build-with-claude/prompt-caching) needs an explicit `cache_control` in the request.

Without `turn_context_builder`, anything in the prompt that describes "now" stays as of the last build, and the prompt is rebuilt in full only when `system_prompt_rebuild_checker` returns True. If `turn_context_builder` raises, returns a non-string or returns an empty string, the turn has no such block.

## Gateway REST API

The Gateway exposes the following REST endpoints. This table is the only list of API endpoints; SPA page routes and the legacy redirects `/spa*` and `/spa-v2*` are not listed. The `/auth/*` routes are registered only when a cloud account service is configured with `PSI_AUTH_ENDPOINT`; without it none of them exist. Contracts such as status codes, fields and error codes are in the [REST API section of the Gateway layer design doc](../src/psi_agent/gateway/AGENTS.md#rest-api).

| Method | Endpoint | Description |
|--------|----------|------|
| POST | `/ais` | Create an AI instance |
| DELETE | `/ais/{ai_id}` | Delete an AI |
| GET | `/ais` | List all AIs |
| POST | `/routers` | Create and start a Router |
| DELETE | `/routers/{router_id}` | Stop and delete a Router |
| GET | `/routers` | List all Routers |
| POST | `/sessions` | Create a Session |
| DELETE | `/sessions/{session_id}` | Delete a Session |
| GET | `/sessions` | List all Sessions |
| POST | `/sessions/{session_id}/relocate` | Move to a new workspace or agent: create a new Session, then delete the old one |
| POST | `/sessions/{session_id}/chat` | Web UI chat, streamed as SSE |
| GET | `/sessions/{session_id}/history` | Get the session history |
| GET | `/sessions/{session_id}/todos` | Get the session todo list |
| GET | `/sessions/{session_id}/todo-segments` | List todo sub-task segments |
| GET | `/sessions/{session_id}/todo-segments/{segment_id}` | Get one segment and its todos |
| POST | `/sessions/{session_id}/todo-segments/{segment_id}` | Set a segment's title |
| GET | `/sessions/{session_id}/recipients` | List which model recipients this session's conversation goes to; hostnames only, no keys |
| POST | `/sessions/{session_id}/approvals/{request_id}` | Answer one `ask` tool approval |
| GET | `/titles` | Get all session titles |
| POST | `/titles` | Set a session title |
| POST | `/titles/generate` | Generate a title with AI |
| GET | `/summaries` | Get all task summaries |
| POST | `/summaries` | Set a task summary |
| POST | `/summaries/generate` | Generate a task summary with AI |
| GET | `/defaults` | Default agent, workspace and appdata |
| GET | `/workspace/cwd` | Get the working directory |
| GET | `/workspace/places` | Shortcut locations and drive letters for the directory picker |
| GET | `/workspace/browse` | Browse a directory given by `?path=...` |
| GET | `/workspace/file` | Read a file by path, returned as base64 |
| POST | `/workspace/reveal` | Show the path in the local file manager |
| POST | `/ui/attention` | Alert the tray or window when a background turn finishes |
| GET | `/ui/prefs/survey` | Kept for older clients; the current UI does not call it |
| POST | `/ui/prefs/survey` | Kept for older clients; the current UI does not call it |
| GET | `/ui/prefs/language` | Read the UI language |
| POST | `/ui/prefs/language` | Save the UI language |
| GET | `/auth/status` | Current login state, without the token |
| POST | `/auth/send-code` | Send a verification code |
| POST | `/auth/verify` | Check a verification code |
| POST | `/auth/complete` | Finish registration for a new user |
| POST | `/auth/bind` | Bind a phone number or email |
| DELETE | `/auth/identities/{provider}` | Unbind one login method |
| GET | `/auth/me` | Current account |
| POST | `/auth/logout` | Log out and clear the local credential |
| GET | `/auth/devices` | Logged-in devices |
| DELETE | `/auth/devices/{device_id}` | Sign out one device |
| GET | `/health` | Whether the process is answering, and whether the frontend page is readable |
| GET | `/` | 302 redirect to the desktop Web Console |
| GET | `/openapi.json` | OpenAPI schema |
| GET | `/favicon.ico` | Favicon; available only when `--icon` is set, otherwise 404 |

### Web Console chat protocol

`POST /sessions/{session_id}/chat` accepts a list of Chunks and returns an SSE stream.

Request:
```json
{
  "chunks": [
    {"type": "text", "text": "Hello!"},
    {"type": "blob", "name": "image.png", "data": "base64..."}
  ]
}
```

Response (SSE):
```
data: {"type": "reasoning", "text": "Let me think..."}
data: {"type": "text", "text": "Hello! "}
data: {"type": "blob", "name": "generated.png", "data": "base64..."}
data: {"type": "error", "error": "..."}
data: [DONE]
```

**Recipient guard.** When a session has history, the Gateway sends the conversation only to recipients the user approved. A request may carry `expected_recipients`, the recipient-list revision it expects, or `approve_recipients`, the revision the user saw and approved. If the current list differs from the approved one, including when nothing was ever approved, the Gateway returns `409 recipients_changed` and forwards nothing. The list and its revision come from `GET /sessions/{session_id}/recipients`.

## Packaging and official installers

This repository publishes source. Desktop installers are not built here, and not signed or notarized here.

The Windows installer, built with Inno Setup, and the macOS dmg are made by the publisher outside this repository, and signing and notarization happen there too. The [`pyinstaller.yml`](../.github/workflows/pyinstaller.yml) and [`nuitka.yml`](../.github/workflows/nuitka.yml) workflows in this repository's CI only produce a runnable `psi-agent` executable; they are not official installers.

Readers can check three things in this repository: the source itself, the capability pack `agents/desktop`, and which files an unpacked installer should contain. [`packaging/expected-contents.toml`](../packaging/expected-contents.toml) lists those files, and [`scripts/check_bundle_contents.py`](../scripts/check_bundle_contents.py) checks a directory that has already been unpacked:

```bash
# Check all three groups
uv run python scripts/check_bundle_contents.py <unpacked-directory>

# Check the executable only
uv run python scripts/check_bundle_contents.py pyinstaller-dist --group kernel
```

For the official installer, its digital signature, or its notarization record, ask the publisher. The product introduction and downloads are on the [product page](https://www.genuineknowledge.cn/haitun/).
