# Channel layer

## Overview

The Channel layer is the user interface. It connects to a Session socket and streams the reply over SSE. It comes in three forms:

- **CLI** sends one message, prints the reply and exits.
- **REPL** keeps an interactive conversation going.
- **Telegram** runs a bot with file transfer and streamed edits.

## Layout

```
channel/
├── _types.py          # FileChunk, TextChunk, ReasoningChunk, InputChunk, OutputChunk
├── _errors.py         # ChannelError base (transport, protocol, session and attachment download errors)
├── _markers.py        # [RECV:] markers, encode_input, stateful SendMarkerScanner; [SEND:] decoding re-exported from `psi_agent/_send_markers.py`
├── _stream.py         # SSE parsing iter_sse_events (with IDLE ticks) and the interval buffer StreamBuffer (transport-agnostic)
├── _file_bytes.py     # fetch_file_bytes: fetch outbound file bytes across containers (GET {source}/files)
├── _core.py           # ChannelCore: connection management and post() orchestration
├── _event_defs.py     # loads the agent pack's channel_events/<channel>/ (EVENT.yaml + map.py|produce.py) and its change fingerprint
├── _event_shapes.py   # event payload to plain data (plainify) and shape / field-path inference
├── cli/               # ChannelCli and the one-shot thin client
├── repl/              # ChannelRepl and the interactive thin client
└── telegram/          # ChannelTelegram, bot handlers, streaming, file transfer
```

Channel clients never handle HTTP, SSE parsing or error formatting themselves. All of it goes through `ChannelCore`.

## ChannelCore

- It is an async context manager that owns an aiohttp `ClientSession`. `__aexit__` closes it inside `anyio.CancelScope(shield=True)`.
- `post(list[InputChunk]) -> AsyncGenerator[OutputChunk]` turns InputChunks into a string, POSTs it, parses the SSE stream and yields OutputChunks. The return type is `AsyncGenerator`, not `AsyncIterator`, so that `aclosing` type-checks. Every client consumes it with `async with aclosing(core.post(...))`, and `post()` consumes `iter_sse_events` the same way.
- `_session` and `_endpoint` are deliberately not dataclass fields. They are assigned in `__aenter__` and used unconditionally in `post()`. Declaring them `X | None` would force an assert or `# ty: ignore` in `post()`.
- `post_event(envelope)` sends `POST /events` on the same socket. Event definitions live in the **agent pack** under `channel_events/<channel>/`, never in `src/psi_agent/channel`.

### File markers

- An input FileChunk is encoded as `[RECV:/path]`, and the Session reads the file.
- An output `[SEND:/path]` is decoded into a FileChunk, always through `iter_send_paths()`. It is defined in `psi_agent/_send_markers.py`, and the Session's Gateway projection reuses the same function. It drops empty paths: a bare `[SEND:]` is a model typo, and letting it through would start an upload with an empty path. Only content is scanned, never reasoning.
- The Session's `OutboundSendGate` drops a `[SEND:]` outside the workspace before it reaches the Channel. The Channel only decodes and makes no authorization decision. `[RECV:]` and `[SEND:]` do not grant file access; the Session's upload ledger does.
- The `source` of an outbound FileChunk is the normalized prefix of `session_socket` when that is `http(s)://`, and empty otherwise. When it is set, the bytes are fetched from `GET {source}/files?path=...` (see `session/AGENTS.md`). `source` is stamped in the scan loop of `post()`, not in `SendMarkerScanner`, because the scanner is a pure decoder and should not know the transport address.

### Stream parsing and buffering

- `delta.reasoning` yields a `ReasoningChunk` that carries `delta.kind` through, and `content` yields a `TextChunk`. They interleave in arrival order. Chunks of the same slot with different `kind` are not merged.
- Content is merged within an interval window (1 s by default). CLI and REPL set `interval=0`.
- The JSON guards in `iter_sse_events` match `ai_client.py`. Bad JSON, a non-list `choices` and a non-dict `choice` are skipped with a WARNING. `[DONE]` and zero-choice heartbeats are logged at DEBUG. A missing or `null` `delta` becomes `{}`. `data:` lines go through `parse_sse_data()`, and `finish_reason` is compared against the `FINISH_REASON_*` constants.

### `idle_drain`: flush the buffered tail when upstream goes quiet

`StreamBuffer` checks its interval window only on the next `append`, so when upstream pauses at the end of a reply the last piece sits in the buffer. `iter_sse_events(lines, idle_timeout)` yields `IDLE` (an `Enum` singleton, so the type narrows) after `idle_timeout` seconds of silence, and `post()` responds by calling `StreamBuffer.drain_if_idle()`. `idle_timeout=0` is the default. It is armed only when `interval>0`; batching channels such as Telegram expose it as `--idle-drain`, 5 s by default.

Two constraints follow from the root `AGENTS.md` pitfall on cancel scopes and `yield`:

- The timeout wraps the raw byte read, never `__anext__` of an async generator. So `idle_timeout>0` requires `lines` to be a resumable reader; production passes aiohttp's `resp.content`. A generator source must keep `idle_timeout=0`. `test__stream.py::test_sse_idle_timeout_truncates_a_generator_source` is a deliberate negative case.
- A cancel scope cannot contain a `yield`, so this layer uses no task group, and `ChannelError` is never wrapped in an `ExceptionGroup`. `test_post_early_break_after_idle_tick_unwinds_cleanly` covers an early break.

### End-of-stream rule

`StreamEnd` is the only positive evidence that upstream has finished. `[DONE]` yields `StreamEnd("done")` and stops. A standard `finish_reason` (`stop`, `tool_calls`, `length`, `content_filter`) yields `StreamEnd(<reason>)` and keeps reading, because auxiliary frames may follow. A natural EOF with neither yields nothing.

`post()` acts on three cases. If a marker was seen, it calls `flush()` as usual. If none was seen but content arrived, it logs an ERROR and appends the line `(与上游模型的连接中断, 以上内容可能不完整, 请重试)` to the end of the stream, leaving the content already sent untouched. If none was seen and nothing arrived, it raises `ChannelError`. `PSI_CHANNEL_STRICT_STREAM_END=0` turns the rule off for self-hosted or proxied upstreams. An invalid value logs a WARNING and keeps the strict behavior.

An unknown or auxiliary `finish_reason` does **not** end the stream here. This is deliberately the opposite of `protocol.is_terminal_finish`, which treats unknown as terminal. Mistaking a cut for an end silently truncates the reply, while mistaking an end for a cut costs at most one retryable notice. The table of turn outcomes is in `session/AGENTS.md`, "Session outcome table and state ownership".

## Terminal output

- Terminal output goes through `rich.console.Console(highlight=False)`, so Rich does not color the reply as code. Never use `print()` (see "Logging" in the root `AGENTS.md`).
- CLI and REPL render reasoning inline with `console.print(..., end="", style="dim")`. Telegram ignores it.
- Errors are printed as `console.print("[red]Error: ...[/red]")`. The REPL welcome screen is a `Panel`.

## REPL

- Input uses `prompt_toolkit`'s `PromptSession(multiline=True)`. `Enter` inserts a newline, `Alt+Enter` (Escape then Enter) sends, and `Ctrl+D` exits.
- PS1 is `> ` and PS2 is `. `, the same width so lines align.

## CLI

- It sends `--message`, streams the reply and exits. Each call carries a single user message and no history.
- `--message -` reads stdin with `await anyio.to_thread.run_sync(sys.stdin.read, abandon_on_cancel=True)`, which avoids the command-line length limit.
- On error it prints and re-raises instead of calling `sys.exit`.

## Telegram

- It long-polls with the async API of python-telegram-bot (initialize, start, start_polling). Every message type (`filters.ALL`, slash commands included) is forwarded to the agent.
- Streaming accumulates through `edit_text`, and the final message is rendered as Markdown. FileChunks are sent with `reply_photo` or `reply_document`.
- User files are downloaded to `platformdirs.user_downloads_dir()/.psi/<date>/`. Photos are saved as `{file_unique_id}.jpg`, and documents with an original name as `{original name}-{file_unique_id}{suffix}`.
- SOCKS5 proxy: `--proxy` takes precedence over `PSI_TELEGRAM_PROXY`. `--allowed-user-ids` is the allowlist, and `None` means no restriction.
- One process serves one private chat. The first private message writes the binding, one file per bot-token digest under AppData. Group messages and other chat ids are rejected. The allowlist applies before the binding. If the binding file is missing, the first private chat may claim it. If the file exists but cannot be read, the process does **not** rebind, because that would hand the previous conversation's history to the next private chat.
