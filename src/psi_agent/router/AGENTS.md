# Router layer

The Router is a stateless composition layer over Chat Completions and SSE. Changes here also follow the root `AGENTS.md`, in particular AnyIO only, exactly one choice per event, `aclosing()`, socket platform checks, zero suppressions, and `setup_logging` as the first call.

## Module boundaries

```text
router/
├── entry.py          # the single Router facade; assembles a strategy from an explicit mode
├── client.py         # socket-aware HTTP/SSE client
├── request.py        # typed copy of target requests and the private routing scope
├── privacy.py        # redacts private sockets from error summaries
├── models.py         # shared mode, target, scope and completion types
├── server.py         # public HTTP/SSE boundary, no mode branches
├── routing/          # a Selector picks one target; sticky across a tool chain
├── aggregation/      # broadcast to every target concurrently, then a dedicated Aggregator synthesizes
└── fallback/         # try targets in order to completion, replay the first success
```

Shared transport, request copying, error redaction and models live in the root package. Mode-specific logic stays in the subpackage of the same name. A strategy never inspects the mode of a neighboring Router, and `server.py` knows nothing about Selectors, Aggregators or fallback.

## Socket ownership

- `session_socket` is the address the Router listens on for the Session.
- `router_socket` is the dedicated control AI of the facade: the Selector for routing and the Aggregator for aggregation. For fallback it must be `None`.
- Target sockets exist only in local configuration. They never appear in a prompt, in logged feedback or in outbound request metadata.
- The aggregation Aggregator must be dedicated and cannot also be a target. In routing the Selector may also be a candidate.
- Each target marks its edge explicitly with `backend_type="ai"` or `backend_type="router"`. Never guess the downstream type from the socket string.

Every address is resolved through `psi_agent._sockets`. Failing fast on a bare path on Windows and on a named pipe elsewhere is deliberate and must not be bypassed.

## Request copying

The control AI always gets `copy_public_request_body()`. Strategy targets get `copy_target_request_body()`, which:

1. Deep-copies the input and never mutates the caller's dict.
2. Drops `model` on every edge, and drops `routing` on AI and control-AI edges.
3. On Router edges, normalizes `routing` and appends the current candidate ID to `routing.path`.
4. Allows only stable candidate IDs in `routing.path`, which must come with a non-empty `routing.session_id`.
5. Forces `stream=True` and passes every other field through, unknown extensions included.

Local request budgets come from three explicit override layers. The control model uses `selector_request_overrides` or `aggregator_request_overrides` from the mode config. All targets use `target_request_overrides`, and a single target adds `candidate_request_overrides`. Overrides are a shallow top-level merge, but inputs and values are deep-copied. `messages`, `model`, `routing` and `stream` are protected and no layer may rewrite them. Fallback has no control model, so a non-empty `control_request_overrides` fails fast. A non-empty `RouterTarget.timeout` takes precedence over the shared `target_timeout` of the mode config.

The Selector prompt is the exception. It receives only candidate numbers and descriptions, a compressed conversation and a tool summary, never a private socket or the full original request.

## SSE rules

- Every valid event carries exactly one choice. Zero choices are skipped silently; more than one raises.
- Terminal and auxiliary frames are decided only by `psi_agent.protocol.is_terminal_finish()` and `is_auxiliary_finish()`. Never hand-write `!= "compaction_needed"` in `client.py` or a strategy (see "Protocol ownership" in the root `AGENTS.md`).
- `finish_reason="error"` becomes a Router error. Error frames sent downstream use `make_error_chunk()`, and this layer adds the `[Router Error]: ` prefix.
- Every chunk entering or leaving the Router is logged at DEBUG. Async generators are consumed with `aclosing()`. Cleanup of aiohttp sessions, responses and runners across an `await` runs in a shielded CancelScope (see the root `AGENTS.md` pitfalls on chunk logging, shielded cleanup and `aclosing()`).

## Routing invariants

- The Selector is called again on every ordinary user turn.
- The Selector may return only a strict `{"candidate_id":"..."}`. The socket is then resolved from the local mapping.
- The sticky key is `(routing.session_id, routing.path)`, so different composition paths in the same Session stay isolated.
- Only `finish_reason="tool_calls"` keeps the sticky choice. A normal finish, an error, a disconnect or a new user turn clears it.

## Aggregation invariants

- Each turn sends the same public request to every target concurrently. There is no planner, no subtask split and no candidate subset.
- Preallocated slots keep feedback in configuration order, never completion order.
- Ordinary branch exceptions are isolated. Cancellation must propagate and cancel the whole task group.
- The Aggregator runs only if at least one branch succeeded. If all fail, `AggregationError` is raised.
- `require_all_targets=False` keeps the degraded deployment behavior above. Strict experiments can set it to `True`, which requires every branch to succeed and finish completely with `stop` or `tool_calls` before the Aggregator runs.
- Branch reasoning never enters the feedback. Branch tool calls are material only.
- Only the Aggregator's content, reasoning and tool calls are returned to the Session.
- `discard()` and `clear()` are explicit stateless no-ops. A tool-result turn broadcasts to every target again.
- Failure summaries replace private sockets in raw, repr and escaped form, and are truncated to 512 characters.
- Compression of dynamic material is deterministic and reproducible, and never depends on async completion order.

## Fallback invariants

- Targets are tried serially in configuration order. Only one attempt runs at a time, with no concurrency and no wrap-around.
- Every attempt is fully consumed and validated through the shared `buffered_complete()`. No event from a failed attempt reaches the caller.
- Only non-blank content or structurally complete tool calls count as a usable result. Reasoning-only and empty completions fail.
- The first usable result replays every validated event in original order, keeping unknown top-level extensions and compaction auxiliary frames.
- A tool turn starts from the same sticky index. If that candidate fails, only the targets after it are tried.
- Cancellation propagates immediately and cleans up the scope. A disconnect during replay never starts a new attempt.
- If all fail, `FallbackError` is raised. Its summary records, in configuration order, each candidate ID, the exception type and a bounded, redacted message.

## Deliberately unsupported

- A planner, dynamic task splitting, or requests that choose a candidate socket.
- A default model, automatic retries on the same target, circuit breaking, health checks or load balancing.
- Automatic topology discovery, runtime cycle detection, or sticky state persisted across processes.
- Session persistence or workspace tool execution inside the Router.

## Tests

- Shared boundaries: `tests/psi_agent/router/test_*.py`
- Aggregation: `tests/psi_agent/router/aggregation/`
- Fallback: `tests/psi_agent/router/fallback/`
- A real Session chain: `tests/integration/test_serial_multi_ai_router.py`
- The 3×3 composition matrix, the six three-level orderings and branch graphs: `tests/integration/test_fallback_router_composition.py`

Concurrency tests use `anyio.Event` and cancel scopes, never fixed sleeps. Cancel a task group before leaving it (see the root `AGENTS.md` pitfall on `tg.__aexit__`).
