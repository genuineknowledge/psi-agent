# AI layer

## Overview

The AI layer is a stateless multi-provider LLM client that serves OpenAI-compatible HTTP/SSE. It accepts Chat Completions requests, forwards them to the upstream provider through [any-llm-sdk](https://github.com/mozilla-ai/any-llm), and writes the streamed response back as SSE. Every provider any-llm supports works. any-llm also converts Anthropic events to the OpenAI shape (`thinking_delta` to `reasoning`, `input_json_delta` to `tool_calls`).

```
Session ── POST /chat/completions ──► AI ── any_llm.acompletion() ──► OpenAI / Anthropic / Gemini / ...
```

Entry point: `psi-agent ai --provider <name> --model <name> --api-key <key> --base-url <url>`.

## Modules

| File | Responsibility |
|------|------|
| `__init__.py` | `Ai` dataclass, `run()`, `serve_ai()`, `_build_http_client()` |
| `server.py` | `handle_chat_completions()`: request handling, turn markers, compaction signal |

## Configuration

| Field | CLI | Environment variable | Meaning |
|------|-----|----------|------|
| `provider` | `--provider` | `PSI_AI_PROVIDER` | any-llm-sdk provider key |
| `model` | `--model` | `PSI_AI_MODEL` | Model name |
| `api_key` | `--api-key` | `PSI_AI_API_KEY` | Upstream API key |
| `base_url` | `--base-url` | `PSI_AI_BASE_URL` | Upstream base URL |
| `max_context_tokens` | `--max-context-tokens` | `PSI_MAX_CONTEXT_TOKENS` | Prompt size above which a compaction signal is sent. Defaults to `psi_agent.protocol.DEFAULT_MAX_CONTEXT_TOKENS`; `0` disables it. The Gateway can also set it per backend through `POST /ais` |

All fields are optional, and the CLI wins over the environment. The startup config always overrides the request's `model`.

## Request pass-through

- `model` is overridden, `messages` is extracted, and `stream` is removed because `stream=True` is always forced. `provider`, `api_key`, `api_base` and `routing` are stripped defensively. Every other field (`tools`, `temperature`, `max_tokens` and so on) passes through as `**body`.
- `reasoning_effort` is the only field that gets a default: `"medium"` when the caller omits it, and **only for providers in `_REASONING_EFFORT_DEFAULT_PROVIDERS`** (currently just `deepseek`). Do not extend it to every provider. Forcing a value on other providers changes their thinking default, and process narration leaks into `content`. The comment next to the constant in `ai/server.py` and the `reasoning_effort` cases in `tests/psi_agent/ai/test_server.py` explain why.

## httpx client with its own TLS context

`_build_http_client(provider)` builds an `httpx.AsyncClient(verify=psi_agent._tls.client_ssl_context())` and hands it to the provider's client constructor through `acompletion(client_args={"http_client": ...})`. Putting it in `**body` would only turn it into a JSON field sent upstream.

- Only providers whose SDK accepts `http_client` get one (the OpenAI and Anthropic families). Gemini, Mistral and others get `None`; passing a client raises `TypeError` immediately.
- The client is built once per process and closed with `aclose()` on exit. It sets no timeout; the caller owns timeouts.
- The handler reads `request.app.get("http_client")`, not `[...]`, because apps not assembled by `serve_ai` use the same handler.

## Errors

- Before `response.prepare()`: an OpenAI-shaped `{"error": {...}}` with HTTP 4xx/5xx.
- After it: `make_error_chunk()` (`psi_agent/protocol.py`) builds a `finish_reason="error"` frame. This layer adds the `[Upstream Error]: ` prefix.
- The upstream stream is closed with `aclose()` inside `anyio.CancelScope(shield=True)` in `finally`, so a client disconnect or cancel does not leak the upstream connection.

## Turn markers: the authoritative model timing

The INFO lines around `handle_chat_completions` are the only authoritative source of model wall time. Batch mode pins stderr at INFO, so they cannot be DEBUG.

| Marker | When |
|---|---|
| `ai-turn open` | The request body parsed and is about to be forwarded |
| `ai-turn close elapsed_ms=<N> outcome=<outcome>` | On every return path, including the early return when `response.prepare` fails. `outcome` is one of `ok`, `upstream_error`, `client_disconnect`, `prepare_failed` |
| `ai-turn rejected` | The request body did not parse. It has no matching open and is not counted |

- Open and close counts must match. A new return path must log a close too. The cases are under "turn markers" in `tests/psi_agent/ai/test_server.py`.
- Do not add paired markers in `agent.py`. Every upstream call goes through this handler, so control flow guarantees the pairing here. `"Sending request to AI via AiClient"` only marks the start of a call and is not used for timing.
- The session id column comes from the request body's `routing.session_id`, because the AI layer runs in another process and the ContextVar does not cross it.

## Context compaction

The AI layer forces `stream_options={"include_usage": True}`. When `chunk.usage.prompt_tokens > max_context_tokens`, it sends one extra SSE frame after the upstream stream ends, built with `make_compaction_signal(prompt_tokens=…, threshold=…)`. The shape is in the root `AGENTS.md` "Wire protocol". Both numbers are required, because the Session uses them for the compaction cooldown.

Providers that strip `stream_options` (Groq, Mistral, Ollama and others) return no usage, so compaction never triggers. Set the threshold well below the model's real context window: compaction itself sends a request, and it cannot shrink the system prompt.

## Dependencies

`any-llm-sdk` (the upstream client, built on httpx), `aiohttp` (this layer uses only `aiohttp.web` as a server), `anyio`.
