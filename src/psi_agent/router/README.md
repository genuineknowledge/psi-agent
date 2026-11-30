# Router: routing, aggregation and fallback

`psi_agent.router` exposes a set of OpenAI Chat Completions compatible AI services as one `POST /chat/completions` endpoint. It has three explicit modes:

- `routing`: a Selector picks one candidate, and the Router streams that target's response.
- `aggregation`: the same request is broadcast to every target concurrently, and a dedicated Aggregator synthesizes the feedback into the streamed response.
- `fallback`: targets are tried to completion in configuration order, and only the first successful response is replayed. If all fail, the Router returns an SSE error.

The Router keeps no conversation history and runs no tools. It has no same-target retries, circuit breaking, health checks or planner-style task splitting. The Session still owns history and tool execution.

## Topology

```text
Channel -> Session -> Router.session_socket
                        |-- routing: router_socket(Selector) -> one upstream
                        |-- aggregation: all upstreams -> router_socket(Aggregator)
                        `-- fallback: upstreams in order; first complete success wins
                  <- single-choice OpenAI-compatible SSE
```

`router_socket` is the Selector in routing mode and a dedicated Aggregator in aggregation mode. Fallback must pass `None`. In aggregation the control AI cannot also appear in the upstream list.

Each upstream is marked explicitly with `backend_type="ai"` or `backend_type="router"`. The three modes can therefore be composed in any acyclic order through their public `session_socket`; there is no fixed Routing → Aggregation → Fallback pipeline. A two-element upstream still points at an AI by default, and the third element of a three-element upstream marks a Router.

## Public entry point

```python
from psi_agent.router import Router

router = Router(
    session_socket="./router.sock",
    router_socket="./aggregator.sock",
    mode="aggregation",
    upstream=[
        ("./code.sock", "programming and debugging"),
        ("./research.sock", "research and evidence synthesis"),
    ],
    router_timeout=30,
    target_timeout=None,
    max_context_chars=12_000,
    require_all_targets=True,
    control_request_overrides={"max_tokens": 256},
    target_request_overrides={"max_tokens": 4096},
    candidate_request_overrides={"candidate-2": {"max_tokens": 8192}},
    candidate_timeouts={"candidate-2": 180},
)
await router.run()
```

`RoutingRouter`, `AggregationRouter` and `FallbackRouter` can also be used on their own. The facade numbers upstreams `candidate-1`, `candidate-2` and so on in configuration order. Sockets are never shown to a model.

```python
fallback = Router(
    session_socket="./fallback.sock",
    router_socket=None,
    mode="fallback",
    upstream=[
        ("./primary.sock", "primary model"),
        ("./nested.sock", "nested router", "router"),
    ],
    target_timeout=60,
)
```

### CLI

```text
psi-agent router \
  --mode fallback \
  --session-socket ./fallback.sock \
  --router-socket None \
  --upstream ./primary.sock "primary" ./nested.sock "nested router" \
  --upstream-types ai router \
  --target-timeout 60 \
  --max-context-chars 12000
```

On the CLI, `--upstream` is still a flat sequence of socket and description pairs. To compose Routers, pass `--upstream-types` with one `ai` or `router` per pair. Without it, every upstream is an AI. Fallback must pass `--router-socket None`, and routing and aggregation must pass a control AI socket.

### YAML

```yaml
- type: router
  mode: fallback
  session_socket: ./fallback.sock
  router_socket: null
  upstream:
    - [./primary-ai.sock, primary model]
    - [./backup-ai.sock, backup model]
  router_timeout: null
  target_timeout: 60

- type: router
  mode: routing
  session_socket: ./routing.sock
  router_socket: ./selector-ai.sock
  upstream:
    - [./fallback.sock, resilient general model, router]
    - [./specialist-ai.sock, specialist model, ai]

- type: router
  mode: aggregation
  session_socket: ./aggregation.sock
  router_socket: ./aggregator-ai.sock
  upstream:
    - [./routing.sock, routed answer, router]
    - [./review-ai.sock, independent review, ai]
  max_context_chars: 12000
  require_all_targets: true
  control_request_overrides:
    max_tokens: 8192
  target_request_overrides:
    max_tokens: 4096
  candidate_request_overrides:
    candidate-2:
      max_tokens: 8192
  candidate_timeouts:
    candidate-2: 180
```

This configuration builds `Aggregation → Routing → Fallback`. Change the references to build any other acyclic order. Each layer applies its own `target_timeout`. An outer timeout shorter than the inner layer's worst case cancels the whole inner call, and timeouts are not scaled by nesting depth.

`control_request_overrides` applies only to the Selector or Aggregator of the current layer. Fallback has no control model, so the field must be empty. `target_request_overrides` applies to every target of the current layer, and `candidate_request_overrides` adds a shallow override per stable `candidate-N`. Precedence is caller request, then all-target overrides, then per-candidate overrides. A nested Router applies its own configuration when the request reaches it. `candidate_timeouts` likewise overrides the shared `target_timeout` per candidate.

Overrides are a shallow top-level merge and do not merge nested objects. Every value is deep-copied, so the caller's objects are never modified. `messages`, `model`, `routing` and `stream` are protected protocol fields that no override can rewrite. This lets the Selector, evidence leaves, the Aggregator and the answering model use different `max_tokens`, vendor extensions and timeouts without exposing internal routing metadata to an ordinary AI.

## Request boundary

The Router deep-copies the public request, drops the client's `model`, forces `stream=true` and passes every other parameter through, known or unknown. Edges to an AI and to the Selector or Aggregator drop the internal `routing`. Explicit Router edges keep `routing.session_id` and append the current candidate ID to `routing.path`. A request must carry `messages` as a list of objects, and `tools`, when present, must also be a list of objects.

Every protocol boundary insists on exactly one choice. Zero choices are skipped as a heartbeat, and more than one is rejected. Request errors before the HTTP response is committed return an HTTP 400 JSON body. Errors after that return an SSE frame with `finish_reason="error"`.

## Aggregation data flow

1. Each target gets its own copy of the request, and all are called together in one AnyIO task group.
2. An ordinary branch failure is written to that branch's slot and does not cancel the others. Cancellation by the caller cancels the whole task group.
3. Feedback follows configuration order, not completion order.
4. By default, if at least one branch succeeded, the successful material and redacted failure summaries go to the Aggregator. If all fail, the Router returns an error. With `require_all_targets=True`, every branch must succeed and finish completely with `stop` or `tool_calls`; otherwise the Router returns an error without calling the Aggregator. This strict mode suits controlled experiments that need every branch processed faithfully.
5. The Aggregator's streamed response is the only final response the Session sees.

Feedback never includes branch `reasoning` or real sockets. Every form of a private socket in an error summary is replaced with `<private-socket>`, and the summary is capped at 512 characters.

`max_context_chars` limits only the `content` and tool function `arguments` of successful feedback. Over budget, the character quota is split evenly across fields in a deterministic way, keeping the head and tail with a truncation marker in between. Candidate number, description, status, tool ID and function name are always kept.

## Fallback data flow

1. Starting from the first candidate, one target is called at a time and its SSE stream is fully buffered.
2. Connection, HTTP and protocol errors, an error finish, no real completion, empty content and reasoning-only output all count as failure.
3. Only non-blank content or structurally complete tool calls count as success.
4. The validated events of the first successful candidate are replayed in order. No event from a failed candidate leaks.
5. If every candidate fails, the Router returns one SSE error that is ordered, bounded and stripped of sockets.

## Tool calls

- Upstreams see the full tools schema, but their `tool_calls` are only aggregation material.
- Only `tool_calls` returned by the Aggregator reach the Session.
- After running the tools, the Session calls the Router again with the full updated history.
- The next aggregation request broadcasts to every upstream again and resumes no private branch state.
- Routing mode keeps the target sticky across one tool chain using `routing.session_id`.
- Sticky state in routing and fallback is isolated by `(routing.session_id, routing.path)`.
- A fallback tool turn retries the last successful candidate first. If it fails, only the candidates after it are tried, never the start of the list.

## Failure matrix

| Situation | Behavior |
|---|---|
| One or more upstreams succeed | Call the Aggregator with the successful material and failure summaries |
| Strict aggregation, any upstream fails or does not finish | Router SSE error; the Aggregator is not called |
| Every upstream fails | Router SSE error; the Aggregator is not called |
| The Aggregator fails, returns nothing or finishes with an error | Router SSE error; no fallback |
| The current fallback target fails | Discard all its buffered events and try the next target |
| Every fallback target fails | One redacted Router SSE error |
| The client cancels | Close the Aggregator stream and cancel branches still running |

## Verification

```text
uv run pytest -q tests/psi_agent/router
uv run pytest -q tests/integration/test_serial_multi_ai_router.py tests/integration/test_fallback_router_composition.py
uv run ruff check src/psi_agent/router tests/psi_agent/router
uv run ty check src/psi_agent/router tests/psi_agent/router
```

These commands check protocol and composition invariants. Paid, nondeterministic quality evaluations are not in this repository and are not part of the regular pytest run.
