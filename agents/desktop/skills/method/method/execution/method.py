"""Dynamic execution primitives of Method.

Implements the shared Python ``method.*`` API: how one run executes and produces a trace. The declarative
MethodGraph, plan generation and the human/agent/program executor dispatch live in other modules.
"""

from __future__ import annotations

import json
import math
import re
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from os import PathLike, environ
from typing import Any, TypeVar, cast

import anyio
from loguru import logger

from .model import (
    AgentConfig,
    AgentHandle,
    AgentInvocation,
    BlockHandle,
    ContainsRule,
    EqualsRule,
    ExecResult,
    PipelineStep,
    PredicateRule,
    RangeRule,
    RegexRule,
    ServiceHandle,
    ServiceParam,
    SessionResult,
    StaticRule,
    TokenUsage,
    _with_agent_defaults,
    assert_safe_name,
)
from .runtime import current_run_context, stable_payload_hash

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _PROCESS_SET_QUOTA = 0x0100
    _PROCESS_TERMINATE = 0x0001
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = (
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
    )
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.AssignProcessToJobObject.argtypes = (
        wintypes.HANDLE,
        wintypes.HANDLE,
    )
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CloseHandle.restype = wintypes.BOOL

T = TypeVar("T")
R = TypeVar("R")

# Built-in evaluator agent and JSON parsing.

_JSON_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
# The default evaluator serves only method.evaluate/choice and is not registered as a user agent.
# SessionRunner has no structured-output protocol yet: constrain via the prompt, then parse and normalize
# with fixed parsing and normalization rules.
_EVALUATOR_SYSTEM_PROMPT = """你是一个严谨的结构化判断器。

你只输出 JSON\uff0c不要任何解释、前后缀、Markdown 代码块。

根据用户给的 `kind` 字段\uff0c输出对应格式\uff1a

- kind = "boolean"\uff1a输出 {"value": true} 或 {"value": false}
- kind = "number"\uff1a输出 {"value": <number>}\uff0c必须是数字字面量
- kind = "choice"\uff1a输出 {"value": "<候选项原文>"}\uff0cvalue 必须严格等于 options 中的某一项

如果信息不足以判断\uff0c按你的最佳推测给出 value\uff0c但保持 JSON 格式。
绝对不要输出额外字段。"""

# Internal registration types and shared helpers.


@dataclass(slots=True)
class _RegisteredService:
    """A registered service: its public handle and async implementation."""

    handle: ServiceHandle
    body: Callable[[dict[str, str]], Awaitable[str]]


@dataclass(slots=True)
class _RegisteredBlock:
    """A registered block: its name, description and async implementation."""

    name: str
    description: str | None
    body: Callable[[dict[str, str]], Awaitable[object]]


async def _await_maybe(value: object) -> object:
    """Await an awaitable value; return anything else unchanged."""

    if isinstance(value, Awaitable):
        return await value
    return value


def _validate_retry_parameters(
    *,
    max_attempts: int,
    initial_delay: float,
    backoff_factor: float,
    max_delay: float,
) -> None:
    """Validate the policy shared by traced and graph-owned retry callers."""

    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
        raise ValueError("max_attempts must be a positive integer")
    for name, value in (
        ("initial_delay", initial_delay),
        ("backoff_factor", backoff_factor),
        ("max_delay", max_delay),
    ):
        if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
            raise ValueError(f"{name} must be a finite number")
    if initial_delay < 0 or max_delay < 0:
        raise ValueError("retry delays must be non-negative")
    if backoff_factor <= 0:
        raise ValueError("backoff_factor must be positive")


async def _retry_operation[T](
    operation: Callable[[int], Awaitable[T]],
    *,
    max_attempts: int = 3,
    initial_delay: float = 0.2,
    backoff_factor: float = 2.0,
    max_delay: float = 8.0,
    should_retry: Callable[[Exception, int], Awaitable[bool] | bool] | None = None,
    on_retry: Callable[[Exception, int], Awaitable[object] | object] | None = None,
) -> tuple[T, int]:
    """Run one retryable operation without requiring a ``RunContext``.

    The attempt number is passed to ``operation`` so callers can build a fresh
    lease, timeout scope, or dispatch context for every try.  Cancellation is a
    ``BaseException`` in AnyIO and therefore escapes without being retried.
    """

    _validate_retry_parameters(
        max_attempts=max_attempts,
        initial_delay=initial_delay,
        backoff_factor=backoff_factor,
        max_delay=max_delay,
    )
    for attempt in range(1, max_attempts + 1):
        try:
            return await operation(attempt), attempt
        except Exception as error:
            retryable = True
            if should_retry is not None:
                retryable = _ensure_bool(
                    await _await_maybe(should_retry(error, attempt)),
                    label="should_retry",
                )
            if attempt >= max_attempts or not retryable:
                raise
            if on_retry is not None:
                await _await_maybe(on_retry(error, attempt))
            delay = min(
                initial_delay * backoff_factor ** (attempt - 1),
                max_delay,
            )
            await anyio.sleep(delay)
    raise AssertionError("retry operation completed without a result")


def _preview(value: object) -> str:
    """Build a length-limited trace summary."""

    text = repr(value)
    return text if len(text) <= 60 else f"{text[:57]}..."


def _normalize_string_mapping(value: Mapping[str, str] | None) -> dict[str, str]:
    """Copy an optional string mapping, validating key and value types at the boundary."""

    if value is None:
        return {}
    normalized: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not isinstance(item, str):
            raise TypeError("mapping keys and values must be strings")
        normalized[key] = item
    return normalized


def _config_payload(config: AgentConfig) -> dict[str, object]:
    """Extract the stable agent config fields that feed the session cache key."""

    return {
        "name": config.name,
        "system_prompt": config.system_prompt,
        "model": config.model,
        "max_tokens": config.max_tokens,
        "temperature": config.temperature,
        "thinking_budget_tokens": config.thinking_budget_tokens,
        "engine": config.engine,
        "tools": sorted(config.tools),
        "max_turns": config.max_turns,
        "context_schema": list(config.context_schema or ()),
        "api_base": config.api_base,
        "reasoning_effort": config.reasoning_effort,
    }


def _build_evaluate_prompt(
    *,
    question: str,
    context: Mapping[str, str],
    kind: str,
    choices: Sequence[str],
    minimum: float | None,
    maximum: float | None,
    integer: bool,
) -> str:
    """Build the structured-judgment prompt for an evaluator kind and its constraints."""

    lines = ["# 任务", question, ""]
    if context:
        lines.append("# 上下文")
        for key, value in context.items():
            lines.extend((f"## context.{key}", value, ""))
    lines.append("# 输出格式")
    if kind == "boolean":
        lines.append('kind = "boolean"\uff0c输出 {"value": true} 或 {"value": false}。')
    elif kind == "number":
        constraints: list[str] = []
        if minimum is not None:
            constraints.append(f"min={minimum}")
        if maximum is not None:
            constraints.append(f"max={maximum}")
        if integer:
            constraints.append("必须为整数")
        suffix = "\uff08" + "\uff0c".join(constraints) + "\uff09" if constraints else ""
        lines.append(f'kind = "number"\uff0c输出 {{"value": <number>}}{suffix}。')
    else:
        lines.append('kind = "choice"\uff0c必须从下列候选项中选一个\uff1a')
        lines.extend(f"- {choice}" for choice in choices)
        lines.append('输出 {"value": "<候选项原文>"}。')
    return "\n".join(lines)


def _ensure_bool(value: object, *, label: str) -> bool:
    """Require the confirm callback to return a real bool, not rely on truthiness."""

    if not isinstance(value, bool):
        raise TypeError(f"{label} must return bool")
    return value


def _extract_json_payload(text: str) -> object:
    """Parse a complete JSON text, or the complete content of a Markdown JSON fence."""

    stripped = text.strip()
    if not stripped:
        raise ValueError(f"evaluate result is empty; raw={_preview(text)}")
    fenced = _JSON_FENCE.fullmatch(stripped)
    payload = fenced.group(1) if fenced is not None else stripped
    try:
        return json.loads(payload)
    except ValueError as error:
        raise ValueError(
            f"evaluate result must be valid JSON; raw={_preview(text)}",
        ) from error


def _parse_evaluate_result(
    *,
    text: str,
    kind: str,
    choices: tuple[str, ...],
    minimum: float | None,
    maximum: float | None,
    integer: bool,
) -> bool | int | float | str:
    """Parse evaluator JSON, then normalize and constrain ``value`` by ``kind``."""

    payload = _extract_json_payload(text)
    if not isinstance(payload, dict) or "value" not in payload:
        raise ValueError(
            f"evaluate result must be a JSON object with value; raw={_preview(text)}",
        )
    value = cast("dict[str, object]", payload)["value"]
    if kind == "boolean":
        if isinstance(value, bool):
            return value
        if value in {"true", "false"}:
            return value == "true"
        raise TypeError("boolean evaluate must resolve to bool")
    if kind == "number":
        if value is None:
            number = 0.0
        elif isinstance(value, int | float) and not isinstance(value, bool):
            number = float(value)
        elif isinstance(value, str):
            try:
                number = float(value.strip()) if value.strip() else 0.0
            except ValueError as error:
                raise TypeError("number evaluate must resolve to a number") from error
        else:
            raise TypeError("number evaluate must resolve to a number")
        if not math.isfinite(number):
            raise ValueError("number evaluate must resolve to a finite number")
        if integer:
            # Round to an integer before applying the bounds.
            number = math.floor(number + 0.5)
        if minimum is not None:
            number = max(number, minimum)
        if maximum is not None:
            number = min(number, maximum)
        return int(number) if integer and number.is_integer() else number
    if kind == "choice":
        if not isinstance(value, str):
            raise TypeError("choice evaluate must resolve to a string")
        text = value.strip()
        if text in choices:
            return text
        lowered = text.lower()
        # Accept only a unique case-insensitive candidate, so fuzzy matching cannot change the branch.
        matches = [choice for choice in choices if choice.lower() == lowered]
        if len(matches) == 1:
            return matches[0]
        raise ValueError(f"choice {text!r} is not one of the allowed values")
    raise ValueError(f"unsupported evaluate kind: {kind}")


async def _drain_stream(
    stream: Any,
    *,
    limit: int | None,
    on_limit: Callable[[], Awaitable[None]] | None = None,
    tail: bytearray | None = None,
) -> tuple[bytes, bool]:
    """Read to EOF, keeping bytes up to the limit and flagging truncation."""

    if stream is None:
        return b"", False
    chunks: list[bytes] = []
    kept = 0
    truncated = False
    while True:
        try:
            chunk = await stream.receive()
        except anyio.EndOfStream:
            break
        if tail is not None:
            tail.extend(chunk)
            if len(tail) > 300:
                del tail[:-300]
        if limit is None:
            chunks.append(chunk)
            continue
        if kept < limit:
            remaining = limit - kept
            chunks.append(chunk[:remaining])
            kept += min(len(chunk), remaining)
            if len(chunk) > remaining:
                truncated = True
                if on_limit is not None:
                    await on_limit()
                    on_limit = None
        elif chunk:
            truncated = True
            if on_limit is not None:
                await on_limit()
                on_limit = None
    return b"".join(chunks), truncated


async def _terminate_process(process: Any) -> None:
    """Terminate the process and its Windows subtree, and wait for the direct child to be reaped."""

    with anyio.CancelScope(shield=True):
        job = _take_process_job(process)
        try:
            job_terminated = bool(job is not None and sys.platform == "win32" and _kernel32.TerminateJobObject(job, 1))
            if process.returncode is None and sys.platform == "win32" and not job_terminated:
                with suppress(OSError):
                    await anyio.run_process(
                        (
                            "taskkill",
                            "/PID",
                            str(process.pid),
                            "/T",
                            "/F",
                        ),
                        check=False,
                    )
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
            await process.wait()
        finally:
            _close_process_job(job)


def _take_process_job(process: Any) -> object | None:
    """Take and clear the Windows Job handle attached to the process object."""

    job = getattr(process, "_psi_agent_job", None)
    if job is not None:
        process._psi_agent_job = None
    return job


def _close_process_job(job: object | None) -> None:
    """Close a Windows Job handle."""

    if job is not None and sys.platform == "win32":
        _kernel32.CloseHandle(cast("int", job))


def _attach_batch_job(process: Any) -> None:
    """Attach a job to a Windows batch process, used only to kill the tree on the error or timeout path."""

    if sys.platform != "win32":
        return
    job = _kernel32.CreateJobObjectW(None, None)
    if not job or job == _INVALID_HANDLE_VALUE:
        return
    handle = _kernel32.OpenProcess(
        _PROCESS_SET_QUOTA | _PROCESS_TERMINATE | _PROCESS_QUERY_LIMITED_INFORMATION,
        False,
        process.pid,
    )
    if not handle or handle == _INVALID_HANDLE_VALUE:
        _close_process_job(job)
        return
    try:
        if not _kernel32.AssignProcessToJobObject(job, handle):
            _close_process_job(job)
            return
    finally:
        _kernel32.CloseHandle(handle)
    process._psi_agent_job = job


async def _run_parallel_tasks[T](
    tasks: Sequence[Callable[[], Awaitable[T]]],
    *,
    join: str,
    required: int,
    max_concurrency: int | None = None,
) -> tuple[list[T], tuple[int, ...]]:
    """Run tasks concurrently with an optional start window, aggregating results by join policy."""

    if max_concurrency is not None and (
        isinstance(max_concurrency, bool) or not isinstance(max_concurrency, int) or max_concurrency < 1
    ):
        raise ValueError("max_concurrency must be a positive integer or None")
    task_count = len(tasks)
    concurrency = task_count if max_concurrency is None else min(max_concurrency, task_count)

    # Events are (input index, status, result or exception). ``None`` status means this helper cancelled it.
    send_stream, receive_stream = anyio.create_memory_object_stream[tuple[int, bool | None, object]](concurrency)

    async def worker(
        index: int,
        task: Callable[[], Awaitable[T]],
        sender: Any,
        cancel_scope: anyio.CancelScope,
    ) -> None:
        """Run one task and send its value or exception to the collector."""

        async with sender:
            with cancel_scope:
                try:
                    payload: object = await task()
                except BaseException as error:
                    status = (
                        None
                        if cancel_scope.cancel_called and isinstance(error, anyio.get_cancelled_exc_class())
                        else False
                    )
                    payload = error
                else:
                    status = True
            # A cancelled task must still report settlement. The channel is
            # sized to the active window, so cleanup cannot block indefinitely
            # even when the parent itself is being cancelled.
            with anyio.CancelScope(shield=True):
                await sender.send((index, status, payload))

    results: dict[int, T] = {}
    completed: list[T] = []
    selected_indexes: list[int] = []
    failures: list[BaseException] = []
    async with send_stream, receive_stream, anyio.create_task_group() as task_group:
        next_index = 0
        running = 0
        worker_scopes: dict[int, anyio.CancelScope] = {}

        def start_available() -> None:
            """Fill the configured task window without expanding the whole source."""

            nonlocal next_index, running
            while next_index < task_count and running < concurrency:
                cancel_scope = anyio.CancelScope()
                worker_scopes[next_index] = cancel_scope
                task_group.start_soon(
                    worker,
                    next_index,
                    tasks[next_index],
                    send_stream.clone(),
                    cancel_scope,
                )
                next_index += 1
                running += 1

        def cancel_running() -> None:
            """Cancel only tasks in the active bounded window."""

            for cancel_scope in worker_scopes.values():
                cancel_scope.cancel()

        start_available()

        expected = task_count if join == "all" else required
        stopping = False
        try:
            while True:
                if stopping:
                    if running == 0:
                        break
                elif len(completed) >= expected:
                    if join == "all":
                        break
                    stopping = True
                    cancel_running()
                    continue

                index, status, payload = await receive_stream.receive()
                running -= 1
                worker_scopes.pop(index, None)
                if status is False:
                    failures.append(cast("BaseException", payload))
                    if not stopping:
                        stopping = True
                        cancel_running()
                    continue
                if status is None or stopping:
                    continue

                value = cast("T", payload)
                if join == "all":
                    results[index] = value
                    completed.append(value)
                    start_available()
                else:
                    # first/any keep results in completion order, not input order.
                    selected_indexes.append(index)
                    completed.append(value)
                    if len(completed) < expected:
                        start_available()
        except BaseException as parent_error:
            # External timeout/cancellation also has to settle the active
            # window. Otherwise a sibling's finally/lease-release exception
            # would be hidden behind the parent's cancellation exception.
            cancel_running()
            with anyio.CancelScope(shield=True):
                while running:
                    index, status, payload = await receive_stream.receive()
                    running -= 1
                    worker_scopes.pop(index, None)
                    if status is False:
                        failures.append(cast("BaseException", payload))
            if failures:
                raise BaseExceptionGroup(
                    "parallel task cancellation failures",
                    [parent_error, *failures],
                ) from None
            raise

    if len(failures) == 1:
        raise failures[0]
    if failures:
        raise BaseExceptionGroup("parallel task failures", failures)
    if join == "all":
        return [results[index] for index in range(task_count)], ()
    return completed, tuple(selected_indexes)


# MethodAPI factory
# ============================================================


class Method:
    """Dynamic workflow primitives bound to the current ``run(...)`` context.

    Except ``agent``, the methods are used inside an active run. They execute Python callables while
    recording trace, bindings and resume metadata; they are not declarative graph nodes.
    """

    # ============================================================
    # Core calls (agent / session / service / call)
    # ============================================================

    def agent(self, config: AgentConfig) -> AgentHandle:
        """Create an immutable agent handle; no model is called and no global agent is registered."""

        return AgentHandle(name=config.name, config=config)

    async def session(
        self,
        agent: AgentHandle,
        prompt: str,
        context: Mapping[str, str] | None = None,
        *,
        binding_name: str | None = None,
    ) -> str:
        """Run one agent session through the injected runner and persist a successful result.

        With ``context_schema``, the context keys must match exactly. A resumed run reuses an existing binding
        only when the full agent config, prompt and context hashes all match.
        """

        run = current_run_context()
        if run.runner is None:
            raise RuntimeError("method.session requires an injected runner")
        normalized_context = _normalize_string_mapping(context)
        config = _with_agent_defaults(
            agent.config,
            max_tokens=8192,
            temperature=1.0,
        )
        schema = config.context_schema
        if schema:
            expected = set(schema)
            actual = set(normalized_context)
            if actual != expected:
                raise ValueError(
                    f"context keys must match exactly: expected {sorted(expected)}, got {sorted(actual)}",
                )
        cache_key = stable_payload_hash(
            {
                "operation": "session",
                "config": _config_payload(config),
                "prompt": prompt,
                "context": normalized_context,
            }
        )
        async with run._trace(
            "session",
            agent.name,
            input_summary=prompt,
            metadata={"agent": agent.name},
        ) as trace:
            reserved, call_base, call_count = await run._reserve_call_binding(
                agent.name,
                binding_name,
            )
            trace.metadata.update(
                {
                    "binding_name": reserved,
                    "trace_file": f"trace/{reserved}.json",
                }
            )
            # Name and sequence number form one transaction: commit on a cache hit or a fully persisted result;
            # on runner failure release the reservation so a retry of the same call reuses the number.
            try:
                cached = (
                    run._resume_lookup(
                        reserved,
                        cache_key=cache_key,
                        operation="session",
                    )
                    if run.resumed
                    else None
                )
                if cached is not None:
                    trace.cached = True
                    trace.output_summary = cached
                    await run._commit_reserved_call(
                        reserved,
                        call_base,
                        call_count,
                        call_owner=agent.name,
                    )
                    return cached

                raw = await run.runner(
                    config,
                    AgentInvocation(prompt=prompt, context=normalized_context or None),
                )
                result = raw if isinstance(raw, SessionResult) else SessionResult(text=raw)
                trace.tokens = TokenUsage(
                    calls=1,
                    input=result.input_tokens,
                    output=result.output_tokens,
                )
                trace.output_summary = result.text
                metadata = run._binding_metadata(
                    reserved,
                    produced_by=agent.name,
                    tokens={
                        "input": result.input_tokens,
                        "output": result.output_tokens,
                    },
                    operation="session",
                    agent=agent.name,
                    cache_key=cache_key,
                )
                await run._commit_reserved_binding(
                    reserved,
                    result.text,
                    metadata=metadata,
                    call_base=call_base,
                    call_count=call_count,
                    call_owner=agent.name,
                )
            except BaseException:
                await run._release_binding(
                    reserved,
                    call_base=call_base,
                    call_count=call_count,
                )
                raise
        # Write the diagnostic trace only after the business result is committed.
        await run._write_trace_file(reserved, trace)
        return result.text

    def service(
        self,
        name: str,
        body: Callable[[dict[str, str]], Awaitable[str]],
        *,
        params: Sequence[ServiceParam] = (),
        description: str | None = None,
    ) -> ServiceHandle:
        """Register a named async service in the current run and return its handle; the body does not run yet."""

        run = current_run_context()
        declared_params = tuple(params)
        param_names = [param.name for param in declared_params]
        if len(set(param_names)) != len(param_names):
            raise ValueError("duplicate service parameter names are not allowed")
        handle = ServiceHandle(
            name=name,
            params=declared_params,
            description=description,
        )
        registered = _RegisteredService(handle=handle, body=body)
        normalized = run._register(
            run.services,
            handle.name,
            registered,
            kind="service",
        )
        return ServiceHandle(
            name=normalized,
            params=handle.params,
            description=description,
        )

    async def call(
        self,
        service: ServiceHandle,
        args: Mapping[str, str] | None = None,
        *,
        binding_name: str | None = None,
    ) -> str:
        """Validate arguments, call a registered service, and persist the string result.

        Resume identity is the service name and arguments only, not the body code, so a changed implementation
        under the same name can still reuse an existing result. This is the intended cache identity of method.call.
        """

        run = current_run_context()
        normalized_args = _normalize_string_mapping(args)
        registered = run.services.get(service.name)
        if not isinstance(registered, _RegisteredService):
            raise ValueError(f'service "{service.name}" is not defined')

        declared = {param.name: param for param in registered.handle.params}
        for name, param in declared.items():
            if param.required and name not in normalized_args:
                raise ValueError(f'missing required argument "{name}"')
        if declared:
            unknown = set(normalized_args) - set(declared)
            if unknown:
                raise ValueError(f"unknown arguments: {sorted(unknown)}")

        cache_key = stable_payload_hash(
            {
                "operation": "call",
                "service": service.name,
                "args": normalized_args,
            }
        )
        async with run._trace(
            "call",
            service.name,
            input_summary=_preview(normalized_args),
        ) as trace:
            reserved, call_base, call_count = await run._reserve_call_binding(
                service.name,
                binding_name,
            )
            trace.metadata.update(
                {
                    "service": service.name,
                    "args": dict(normalized_args),
                    "binding_name": reserved,
                }
            )
            try:
                cached = (
                    run._resume_lookup(
                        reserved,
                        cache_key=cache_key,
                        operation="call",
                    )
                    if run.resumed
                    else None
                )
                if cached is not None:
                    trace.cached = True
                    trace.output_summary = cached
                    await run._commit_reserved_call(
                        reserved,
                        call_base,
                        call_count,
                        call_owner=service.name,
                        service_call=True,
                    )
                    return cached

                result = await registered.body(dict(normalized_args))
                if not isinstance(result, str):
                    raise TypeError("service body must return a string")
                trace.output_summary = result
                await run._commit_reserved_binding(
                    reserved,
                    result,
                    metadata=run._binding_metadata(
                        reserved,
                        produced_by=service.name,
                        operation="call",
                        service=service.name,
                        cache_key=cache_key,
                    ),
                    call_base=call_base,
                    call_count=call_count,
                    call_owner=service.name,
                    service_call=True,
                )
                return result
            except BaseException:
                await run._release_binding(
                    reserved,
                    call_base=call_base,
                    call_count=call_count,
                )
                raise

    # ============================================================
    # Control flow (parallel / if_ / if_else / for_each / parallel_for_each)
    # ============================================================

    async def parallel(
        self,
        tasks: Sequence[Callable[[], Awaitable[T]]],
        *,
        join: str = "all",
        any_count: int | None = None,
    ) -> list[T]:
        """Run zero-argument async tasks concurrently and join them by policy.

        ``all`` waits for every task and returns in input order. ``first``/``any`` pick results in completion
        order and cancel the rest once enough have arrived. Any observed failure also cancels the remaining tasks.
        """

        required = 0
        if join == "all":
            required = len(tasks)
        elif join == "first":
            if not tasks:
                raise ValueError('parallel(join="first") requires at least one task')
            required = 1
        elif join == "any":
            if not tasks:
                raise ValueError('parallel(join="any") requires at least one task')
            if isinstance(any_count, bool) or not isinstance(any_count, int):
                raise TypeError("any_count must be an integer")
            if any_count < 1 or any_count > len(tasks):
                raise ValueError("any_count must satisfy 1 <= any_count <= len(tasks)")
            required = any_count
        else:
            raise ValueError(f"unsupported join mode: {join}")

        run = current_run_context()
        async with run._trace(
            "parallel",
            join,
            metadata={"task_count": len(tasks), "join": join, "any_count": any_count},
        ) as trace:
            results, selected_indexes = await _run_parallel_tasks(
                tasks,
                join=join,
                required=required,
            )
            if selected_indexes:
                trace.metadata["selected_indexes"] = list(selected_indexes)
                if join == "first":
                    trace.metadata["selected_index"] = selected_indexes[0]
            return results

    async def if_(
        self,
        condition: bool,
        then_fn: Callable[[], Awaitable[T]],
        else_fn: Callable[[], Awaitable[T]] | None = None,
    ) -> T | None:
        """Run exactly one of the then/else branches by an already computed strict bool."""

        if not isinstance(condition, bool):
            raise TypeError("condition must be bool")
        run = current_run_context()
        async with run._trace(
            "if",
            "if",
            metadata={"condition": condition},
        ) as trace:
            if condition:
                trace.metadata["selected_index"] = 0
                async with run._trace("ifBranch", "then") as branch:
                    value = await then_fn()
                    branch.output_summary = _preview(value)
                    return value
            if else_fn is not None:
                trace.metadata["selected_index"] = 1
                async with run._trace("ifBranch", "else") as branch:
                    value = await else_fn()
                    branch.output_summary = _preview(value)
                    return value
            trace.metadata["selected_index"] = None
            return None

    async def if_else(
        self,
        branches: Sequence[tuple[bool, Callable[[], Awaitable[T]]]],
        else_fn: Callable[[], Awaitable[T]] | None = None,
    ) -> T | None:
        """Run the first branch whose condition is true; run else when none matches."""

        for index, (condition, _) in enumerate(branches):
            if not isinstance(condition, bool):
                raise TypeError(f"branch {index} condition must be bool")
        run = current_run_context()
        async with run._trace("if", "ifElse") as trace:
            for index, (condition, fn) in enumerate(branches):
                if not condition:
                    continue
                trace.metadata["selected_index"] = index
                async with run._trace("ifBranch", f"branch-{index}") as branch:
                    value = await fn()
                    branch.output_summary = _preview(value)
                    return value
            if else_fn is not None:
                trace.metadata["selected_index"] = len(branches)
                async with run._trace("ifBranch", "else") as branch:
                    value = await else_fn()
                    branch.output_summary = _preview(value)
                    return value
            trace.metadata["selected_index"] = None
            return None

    async def for_each(
        self,
        items: Sequence[T],
        fn: Callable[[T, int], Awaitable[object]],
    ) -> None:
        """Run items in input order, passing each item and its 0-based index to the callback."""

        run = current_run_context()
        async with run._trace("forEach", "forEach", metadata={"parallel": False}) as trace:
            trace.metadata["item_count"] = len(items)
            for index, item in enumerate(items):
                async with run._trace(
                    "iteration",
                    str(index),
                    input_summary=_preview(item),
                    metadata={"index": index},
                ):
                    await fn(item, index)

    async def parallel_for_each(
        self,
        items: Sequence[T],
        fn: Callable[[T, int], Awaitable[object]],
    ) -> None:
        """Process all items concurrently and wait for all; completion order is not guaranteed."""

        run = current_run_context()
        async with run._trace(
            "forEach",
            "parallelForEach",
            metadata={"parallel": True, "item_count": len(items)},
        ):
            tasks: list[Callable[[], Awaitable[object]]] = []
            for index, item in enumerate(items):

                async def visit(
                    item: T = item,
                    index: int = index,
                ) -> object:
                    """Record the iteration trace for one concurrent item and call the callback."""

                    async with run._trace(
                        "iteration",
                        str(index),
                        input_summary=_preview(item),
                        metadata={"index": index},
                    ):
                        return await fn(item, index)

                tasks.append(visit)
            await _run_parallel_tasks(tasks, join="all", required=len(tasks))

    # ============================================================
    # Control flow with LLM judgments
    # (evaluate / loop_until / loop_while / choice)
    # ============================================================

    async def evaluate(
        self,
        *,
        question: str,
        kind: str,
        agent: AgentHandle | None = None,
        context: Mapping[str, str] | None = None,
        choices: Sequence[str] = (),
        minimum: float | None = None,
        maximum: float | None = None,
        integer: bool = False,
        binding_name: str | None = None,
    ) -> bool | int | float | str:
        """Let the default or a given evaluator judge a boolean, number or choice.

        The default evaluator is asked for ``{"value": ...}`` by its system prompt. The runner protocol has no
        provider-level JSON Schema channel, so a local parser validates, rounds and clamps.
        The result is written to a binding but not reused directly as a resume cache.
        """

        if kind not in {"boolean", "number", "choice"}:
            raise ValueError(f"unsupported evaluate kind: {kind}")
        if kind == "choice":
            if not choices:
                raise ValueError("choice evaluate requires non-empty choices")
            if any(not isinstance(choice, str) for choice in choices):
                raise TypeError("choice evaluate choices must be strings")
            if len({choice.lower() for choice in choices}) != len(tuple(choices)):
                raise ValueError("choice evaluate choices must be unique")
        for name, bound in (("minimum", minimum), ("maximum", maximum)):
            if bound is not None and (isinstance(bound, bool) or not isinstance(bound, int | float)):
                raise TypeError(f"{name} must be a number or None")
            if bound is not None and not math.isfinite(bound):
                raise ValueError(f"{name} must be finite")
        if not isinstance(integer, bool):
            raise TypeError("integer must be a bool")
        if minimum is not None and maximum is not None and minimum > maximum:
            raise ValueError("minimum must be <= maximum")

        run = current_run_context()
        if run.runner is None:
            raise RuntimeError("method.evaluate requires an injected runner")
        normalized_context = _normalize_string_mapping(context)
        evaluator = agent or self.agent(
            AgentConfig(
                name="__evaluator__",
                system_prompt=_EVALUATOR_SYSTEM_PROMPT,
                max_tokens=256,
                temperature=0,
            )
        )
        evaluator_config = replace(
            _with_agent_defaults(
                evaluator.config,
                max_tokens=256,
                temperature=0,
            ),
            thinking_budget_tokens=None,
            tools=(),
            max_turns=None,
        )
        prompt = _build_evaluate_prompt(
            question=question,
            context=normalized_context,
            kind=kind,
            choices=choices,
            minimum=minimum,
            maximum=maximum,
            integer=integer,
        )
        # Prompt, parse and binding commit run strictly in sequence, so unconstrained model text is never persisted.
        reserved, call_base, call_count = await run._reserve_call_binding(
            f"evaluate.{evaluator.name}",
            binding_name,
            ordinal_base=evaluator.name,
        )
        try:
            async with run._trace(
                "evaluate",
                kind,
                input_summary=question,
                metadata={
                    "kind": kind,
                    "question": question,
                    "evaluator": evaluator.name,
                    "evaluator_agent": evaluator.name,
                    "options": list(choices),
                    "minimum": minimum,
                    "maximum": maximum,
                    "integer": integer,
                    "binding_name": reserved,
                    "trace_file": f"trace/{reserved}.json",
                },
            ) as trace:
                raw_result = await run.runner(
                    evaluator_config,
                    AgentInvocation(
                        prompt=prompt,
                        context=normalized_context or None,
                    ),
                )
                session_result = raw_result if isinstance(raw_result, SessionResult) else SessionResult(text=raw_result)
                trace.tokens = TokenUsage(
                    calls=1,
                    input=session_result.input_tokens,
                    output=session_result.output_tokens,
                )
                trace.metadata["raw_answer"] = session_result.text
                parsed = _parse_evaluate_result(
                    text=session_result.text,
                    kind=kind,
                    choices=tuple(choices),
                    minimum=minimum,
                    maximum=maximum,
                    integer=integer,
                )
                payload = json.dumps(
                    {"value": parsed},
                    ensure_ascii=False,
                    indent=2,
                )
                trace.output_summary = payload
                await run._commit_reserved_binding(
                    reserved,
                    payload,
                    metadata=run._binding_metadata(
                        reserved,
                        produced_by=evaluator.name,
                        tokens={
                            "input": session_result.input_tokens,
                            "output": session_result.output_tokens,
                        },
                        operation="evaluate",
                        kind=kind,
                        evaluator=evaluator.name,
                        question=question,
                    ),
                    call_base=call_base,
                    call_count=call_count,
                    call_owner=evaluator.name,
                )
        except BaseException:
            await run._release_binding(
                reserved,
                call_base=call_base,
                call_count=call_count,
            )
            raise
        await run._write_trace_file(reserved, trace)
        return parsed

    async def loop_until(
        self,
        condition: Callable[[], Awaitable[bool] | bool],
        fn: Callable[[int], Awaitable[object]],
        *,
        max_iterations: int = 8,
    ) -> None:
        """Run the body, then test the exit condition, at most ``max_iterations`` times.

        The condition must return a real bool. At the limit it logs a warning and returns normally.
        """

        if isinstance(max_iterations, bool) or not isinstance(max_iterations, int) or max_iterations <= 0:
            raise ValueError("max_iterations must be a positive integer")
        run = current_run_context()
        async with run._trace(
            "loop",
            "loopUntil",
            metadata={
                "loop_kind": "until",
                "iterations": 0,
                "max_iterations": max_iterations,
                "hit_max_iterations": False,
            },
        ) as trace:
            iterations = 0
            while iterations < max_iterations:
                async with run._trace(
                    "iteration",
                    f"round-{iterations}",
                    metadata={"index": iterations},
                ):
                    await fn(iterations)
                iterations += 1
                trace.metadata["iterations"] = iterations
                if _ensure_bool(await _await_maybe(condition()), label="condition"):
                    return
            trace.metadata["hit_max_iterations"] = True
            logger.warning(
                f"Method loop_until reached max_iterations={max_iterations}",
            )

    async def loop_while(
        self,
        condition: Callable[[], Awaitable[bool] | bool],
        fn: Callable[[int], Awaitable[object]],
        *,
        max_iterations: int = 8,
    ) -> None:
        """Test the condition each round and run the body only when true, at most ``max_iterations`` times.

        The condition must return a real bool. At the limit it logs a warning and returns normally.
        """

        if isinstance(max_iterations, bool) or not isinstance(max_iterations, int) or max_iterations <= 0:
            raise ValueError("max_iterations must be a positive integer")
        run = current_run_context()
        async with run._trace(
            "loop",
            "loopWhile",
            metadata={
                "loop_kind": "while",
                "iterations": 0,
                "max_iterations": max_iterations,
                "hit_max_iterations": False,
            },
        ) as trace:
            iterations = 0
            while iterations < max_iterations:
                if not _ensure_bool(await _await_maybe(condition()), label="condition"):
                    return
                async with run._trace(
                    "iteration",
                    f"round-{iterations}",
                    metadata={"index": iterations},
                ):
                    await fn(iterations)
                iterations += 1
                trace.metadata["iterations"] = iterations
            trace.metadata["hit_max_iterations"] = True
            logger.warning(
                f"Method loop_while reached max_iterations={max_iterations}",
            )

    async def choice(
        self,
        *,
        question: str,
        branches: Sequence[tuple[str, Callable[[], Awaitable[T]]]],
        agent: AgentHandle | None = None,
        context: Mapping[str, str] | None = None,
        default_label: str | None = None,
        binding_name: str | None = None,
    ) -> T:
        """Pick a label with the evaluator, then run only the matching branch.

        ``default_label`` covers any ordinary exception in the evaluate phase
        (including runner or parse failures), but not an exception from the chosen branch, and never swallows
        cancellation.
        """

        labels = [label for label, _ in branches]
        if not labels:
            raise ValueError("choice requires at least one branch")
        if len({label.lower() for label in labels}) != len(labels):
            raise ValueError("choice labels must be unique")
        if default_label is not None and default_label not in labels:
            raise ValueError("default_label must name an existing branch")

        run = current_run_context()
        async with run._trace(
            "choice",
            "choice",
            metadata={
                "question": question,
                "options": labels,
            },
        ) as trace:
            try:
                selected = await self.evaluate(
                    question=question,
                    kind="choice",
                    agent=agent,
                    context=context,
                    choices=tuple(labels),
                    binding_name=binding_name,
                )
            except Exception as error:
                if default_label is None:
                    raise
                logger.warning(
                    f"Method choice evaluation failed; using default {default_label!r}: {error}",
                )
                selected = default_label

            for index, (label, fn) in enumerate(branches):
                if label != selected:
                    continue
                trace.metadata["selected_index"] = index
                trace.metadata["chosen_index"] = index
                trace.metadata["chosen_label"] = label
                async with run._trace("choiceBranch", label) as branch:
                    value = await fn()
                    branch.output_summary = _preview(value)
                    return value
        raise ValueError(f"selected choice {selected!r} does not exist")

    # ============================================================
    # Dataflow primitives (map / pmap / filter / pfilter / reduce / pipeline)
    # ============================================================

    async def map(
        self,
        items: Sequence[T],
        fn: Callable[[T, int], Awaitable[R]],
    ) -> list[R]:
        """Map items serially in input order, passing a 0-based index to the callback."""

        results: list[R] = []

        async def run_one(item: T, index: int) -> None:
            """Map one item and append the result in serial order."""

            results.append(await fn(item, index))

        await self.for_each(items, run_one)
        return results

    async def pmap(
        self,
        items: Sequence[T],
        fn: Callable[[T, int], Awaitable[R]],
    ) -> list[R]:
        """Map items concurrently and return results in input order."""

        item_count = len(items)
        results: dict[int, R] = {}

        async def run_one(item: T, index: int) -> None:
            """Map one item and stash the result by input index."""

            results[index] = await fn(item, index)

        await self.parallel_for_each(items, run_one)
        return [results[index] for index in range(item_count)]

    async def filter(
        self,
        items: Sequence[T],
        predicate: Callable[[T, int], Awaitable[bool]],
    ) -> list[T]:
        """Evaluate the predicate serially, keeping the input order of retained items."""

        flags: list[bool] = []

        async def decide(item: T, index: int) -> None:
            """Decide whether one item is kept."""

            flags.append(_ensure_bool(await predicate(item, index), label="predicate"))

        await self.for_each(items, decide)
        return [item for item, keep in zip(items, flags, strict=False) if keep]

    async def pfilter(
        self,
        items: Sequence[T],
        predicate: Callable[[T, int], Awaitable[bool]],
    ) -> list[T]:
        """Evaluate the predicate concurrently, keeping the input order of retained items."""

        flags = await self.pmap(items, predicate)
        return [item for item, keep in zip(items, flags, strict=False) if _ensure_bool(keep, label="predicate")]

    async def reduce(
        self,
        items: Sequence[T],
        fn: Callable[[R, T, int], Awaitable[R]],
        initial: R,
    ) -> R:
        """Fold items in order into an accumulator starting from ``initial``."""

        value = initial

        async def accumulate(item: T, index: int) -> None:
            """Fold one item into the current accumulator."""

            nonlocal value
            value = await fn(value, item, index)

        await self.for_each(items, accumulate)
        return value

    async def pipeline(
        self,
        value: T,
        steps: Sequence[PipelineStep],
    ) -> object:
        """Pass a value through labeled ``PipelineStep`` items, tracing each step's input and output."""

        run = current_run_context()
        current: object = value
        async with run._trace(
            "pipeline",
            "pipeline",
            metadata={"step_count": len(steps)},
        ) as trace:
            for index, step in enumerate(steps):
                if not isinstance(step, PipelineStep):
                    raise TypeError("pipeline steps must be PipelineStep instances")
                label = step.label if step.label is not None else str(index)
                async with run._trace(
                    "pipelineStep",
                    label,
                    input_summary=_preview(current),
                    metadata={"index": index, "label": step.label},
                ) as branch:
                    current = await step.fn(current)
                    branch.output_summary = _preview(current)
            trace.output_summary = _preview(current)
            return current

    # ============================================================
    # Engineering helpers (retry / evaluate_static / use)
    # ============================================================

    async def retry(
        self,
        operation: Callable[[], Awaitable[T]],
        *,
        max_attempts: int = 3,
        initial_delay: float = 0.2,
        backoff_factor: float = 2.0,
        max_delay: float = 8.0,
        should_retry: Callable[[Exception, int], Awaitable[bool] | bool] | None = None,
    ) -> T:
        """Retry a whole workflow operation, instead of adding retry parameters to each primitive.

        ``operation`` must be a repeatable zero-argument async function; ``max_attempts`` includes the first
        run. Waits are in seconds with exponential backoff, never above ``max_delay``.
        ``should_retry(error, attempt)`` can stop early by exception and 1-based failure count.

        Example: ``await method.retry(lambda: method.session(agent, prompt))``. Do not pass an already created
        coroutine from ``method.session(...)``: it cannot be called again on retry.
        """

        _validate_retry_parameters(
            max_attempts=max_attempts,
            initial_delay=initial_delay,
            backoff_factor=backoff_factor,
            max_delay=max_delay,
        )
        run = current_run_context()
        async with run._trace(
            "retry",
            "retry",
            metadata={
                "max_attempts": max_attempts,
                "attempts": 0,
                "succeeded": False,
                "error_trail": [],
            },
        ) as trace:

            async def traced_operation(attempt: int) -> T:
                """Record one public Method attempt before delegating its body."""

                trace.metadata["attempts"] = attempt
                try:
                    return await operation()
                except Exception as error:
                    error_trail = cast("list[str]", trace.metadata["error_trail"])
                    error_trail.append(f"attempt {attempt}: {error}")
                    raise

            def warn_retry(error: Exception, attempt: int) -> None:
                """Log each failed attempt before the next retry."""

                logger.warning(
                    f"Method retry attempt {attempt}/{max_attempts} failed: {error}",
                )

            value, _ = await _retry_operation(
                traced_operation,
                max_attempts=max_attempts,
                initial_delay=initial_delay,
                backoff_factor=backoff_factor,
                max_delay=max_delay,
                should_retry=should_retry,
                on_retry=warn_retry,
            )
            trace.metadata["succeeded"] = True
            trace.output_summary = _preview(value)
            return value

    async def evaluate_static(
        self,
        *,
        question: str,
        rule: StaticRule,
        binding_name: str | None = None,
    ) -> bool:
        """Judge by one explicit static rule without calling an LLM, and persist the JSON result."""

        run = current_run_context()
        if not isinstance(
            rule,
            RegexRule | ContainsRule | EqualsRule | RangeRule | PredicateRule,
        ):
            raise TypeError("rule must be a StaticRule")
        reserved, call_base, call_count = await run._reserve_call_binding(
            "evaluate.static",
            binding_name,
            ordinal_base="__static__",
        )
        try:
            async with run._trace(
                "evaluate",
                "static",
                input_summary=question,
                metadata={
                    "kind": "static",
                    "question": question,
                    "static_rule": rule.kind,
                    "binding_name": reserved,
                    "evaluator_agent": "__static__",
                },
            ) as trace:
                if isinstance(rule, RegexRule):
                    result = re.search(rule.pattern, rule.on) is not None
                elif isinstance(rule, ContainsRule):
                    result = rule.needle in rule.on
                elif isinstance(rule, EqualsRule):
                    result = rule.on == rule.expected
                elif isinstance(rule, RangeRule):
                    result = True
                    if rule.minimum is not None:
                        result = result and rule.value >= rule.minimum
                    if rule.maximum is not None:
                        result = result and rule.value <= rule.maximum
                else:
                    result = _ensure_bool(
                        await _await_maybe(rule.fn()),
                        label="predicate",
                    )

                payload = json.dumps(
                    {"value": result, "rule": rule.kind},
                    ensure_ascii=False,
                    indent=2,
                )
                trace.output_summary = payload
                await run._commit_reserved_binding(
                    reserved,
                    payload,
                    metadata=run._binding_metadata(
                        reserved,
                        produced_by="__static__",
                        operation="evaluate_static",
                        question=question,
                        static_rule=rule.kind,
                    ),
                    call_base=call_base,
                    call_count=call_count,
                    call_owner="__static__",
                )
                return result
        except BaseException:
            await run._release_binding(
                reserved,
                call_base=call_base,
                call_count=call_count,
            )
            raise

    async def use(
        self,
        service_name: str,
        args: Mapping[str, str] | None = None,
        *,
        binding_name: str | None = None,
    ) -> str:
        """Call a registered service by name; shorthand for building a ``ServiceHandle`` and calling ``call``."""

        return await self.call(
            ServiceHandle(name=assert_safe_name(service_name)),
            args,
            binding_name=binding_name,
        )

    # ============================================================
    # Top-level structure and external execution
    # (block / define_block / run_block / repeat / input / output / exec)
    # ============================================================

    async def block(
        self,
        label: str,
        fn: Callable[[], Awaitable[T]],
    ) -> T:
        """Run an inline group now, wrapping its child trace under a block node named ``label``."""

        run = current_run_context()
        async with run._trace(
            "block",
            label,
            metadata={"is_defined": False},
        ) as trace:
            value = await fn()
            trace.output_summary = _preview(value)
            return value

    def define_block(
        self,
        name: str,
        body: Callable[[dict[str, str]], Awaitable[object]],
        *,
        description: str | None = None,
    ) -> BlockHandle:
        """Register a reusable block in the current run and return its handle; the body does not run yet."""

        run = current_run_context()
        block = _RegisteredBlock(name=name, description=description, body=body)
        normalized = run._register(run.blocks, name, block, kind="block")
        return BlockHandle(name=normalized, description=description)

    async def run_block(
        self,
        block: BlockHandle | str,
        args: Mapping[str, str] | None = None,
    ) -> object:
        """Run a registered block, passing all string arguments to the body as one dict."""

        run = current_run_context()
        name = block.name if isinstance(block, BlockHandle) else assert_safe_name(block)
        registered = run.blocks.get(name)
        if not isinstance(registered, _RegisteredBlock):
            raise ValueError(f'block "{name}" is not defined')
        values = _normalize_string_mapping(args)
        async with run._trace(
            "block",
            name,
            input_summary=_preview(values),
            metadata={"is_defined": True, "args": values},
        ) as trace:
            result = await registered.body(values)
            trace.output_summary = _preview(result)
            return result

    async def repeat(
        self,
        times: int,
        fn: Callable[[int], Awaitable[object]],
    ) -> None:
        """Run exactly ``times`` times in order, passing a 0-based round to the callback."""

        if isinstance(times, bool) or not isinstance(times, int) or times < 0:
            raise ValueError("times must be a non-negative integer")
        await self.for_each(range(times), lambda item, index: fn(item))

    async def input(self, name: str, default_value: str) -> str:
        """Read the injected run value or the default, and persist the final input as a binding."""

        return await current_run_context().input(name, default_value)

    async def output(self, name: str, value: str) -> None:
        """Save a string result as the named binding; a name may be assigned only once."""

        await current_run_context().save(name, value)

    async def exec(
        self,
        name: str,
        argv: Sequence[str],
        *,
        stdin: str | bytes | None = None,
        cwd: str | PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
        timeout_seconds: float = 300.0,
        output_limit: int | float = 4 * 1024 * 1024,
        binding_name: str | None = None,
    ) -> ExecResult:
        """Run an argv directly and persist stdout on success.

        stdout, stderr and stdin are handled concurrently from process start. A finite ``output_limit`` bounds
        stdout only: on overflow the process is killed, the kept prefix is returned and a truncation marker is
        added to the binding; ``0`` or positive infinity disables the limit. A timeout or external cancel also
        kills the process and waits for it. On Windows an explicit ``.cmd``/``.bat`` target is escaped and
        handed to the system shell.
        """

        normalized_name = assert_safe_name(name)
        if isinstance(argv, str | bytes):
            raise TypeError("argv must be a sequence of strings, not str or bytes")
        if not argv:
            raise ValueError("argv must not be empty")
        if any(not isinstance(item, str) for item in argv):
            raise TypeError("argv items must be strings")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int | float)
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a finite positive number")
        if output_limit == math.inf:
            stdout_limit = None
        elif isinstance(output_limit, int) and not isinstance(output_limit, bool) and output_limit >= 0:
            stdout_limit = output_limit or None
        else:
            raise ValueError(
                "output_limit must be a non-negative integer or positive infinity",
            )

        run = current_run_context()
        command = list(argv)
        command_preview = " ".join(command)[:200]
        process_command: str | list[str] = command
        internal_env: dict[str, str] = {}
        windows_batch = sys.platform == "win32" and command[0].casefold().endswith((".cmd", ".bat"))
        if windows_batch:
            if any('"' in argument or "!" in argument or "\r" in argument or "\n" in argument for argument in command):
                raise ValueError(
                    'Windows batch argv cannot contain double quotes ("), exclamation marks (!), or line breaks',
                )
            percent_variable = "PSI_AGENT_EXEC_LITERAL_PERCENT"
            internal_env[percent_variable] = "%"
            percent_reference = f"%{percent_variable}%"
            process_command = " ".join(f'"{argument.replace("%", percent_reference)}"' for argument in command)
        merged_env = None
        if env is not None or internal_env:
            merged_env = {
                **environ,
                **_normalize_string_mapping(env),
                **internal_env,
            }
        reserved, call_base, call_count = await run._reserve_call_binding(
            normalized_name,
            binding_name,
        )
        process: Any = None
        try:
            async with run._trace(
                "exec",
                normalized_name,
                metadata={
                    "name": normalized_name,
                    "command": command_preview,
                    "binding_name": reserved,
                },
            ) as trace:
                started = time.perf_counter()
                process = await anyio.open_process(
                    process_command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=cwd,
                    env=merged_env,
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
                )
                if windows_batch:
                    _attach_batch_job(process)
                payload = stdin.encode("utf-8") if isinstance(stdin, str) else stdin
                stderr_tail = bytearray()
                # Start the timer and the output pipe readers before sending stdin; otherwise both sides can
                # block on full pipes and the timeout timer never starts.
                with anyio.move_on_after(timeout_seconds) as scope:
                    stdout_bytes, stdout_truncated, stderr_bytes, return_code = await _read_process_streams(
                        process,
                        stdin_payload=payload,
                        output_limit=stdout_limit,
                        stderr_tail=stderr_tail,
                    )
                if scope.cancel_called:
                    detail = stderr_tail.decode("utf-8", errors="replace").strip()
                    raise TimeoutError(
                        f"process timed out after {timeout_seconds}s; stderr tail: {detail}",
                    )
                raw = stdout_bytes.decode("utf-8", errors="replace")
                stderr_text = stderr_bytes.decode("utf-8", errors="replace")
                result = ExecResult(
                    stdout=raw.rstrip("\r\n"),
                    raw=raw,
                    stderr=stderr_text,
                    exit_code=return_code,
                    duration_ms=(time.perf_counter() - started) * 1_000,
                    truncated=stdout_truncated,
                )
                trace.metadata["exit_code"] = result.exit_code
                trace.metadata["truncated"] = result.truncated
                # A nonzero exit caused by our own kill on stdout overflow is a success carrying a partial
                # result; any other nonzero exit is an execution failure.
                if result.exit_code != 0 and not result.truncated:
                    output_tail = (result.stderr or result.stdout)[-300:]
                    raise RuntimeError(
                        f"command exited with code {result.exit_code}: {output_tail}",
                    )
                truncation_note = (
                    f"\n\n... [truncated at {output_limit} bytes by "
                    "method.exec output_limit; subprocess killed. raise output_limit "
                    "or narrow the command's output.]"
                    if result.truncated
                    else ""
                )
                await run._commit_reserved_binding(
                    reserved,
                    result.stdout + truncation_note,
                    metadata=run._binding_metadata(
                        reserved,
                        produced_by=f"exec:{normalized_name}",
                        operation="exec",
                    ),
                    call_base=call_base,
                    call_count=call_count,
                )
                _close_process_job(_take_process_job(process))
                return result
        except BaseException:
            await run._release_binding(
                reserved,
                call_base=call_base,
                call_count=call_count,
            )
            if process is not None:
                # On timeout, error or cancel, terminate and wait for the child so no process is left behind.
                await _terminate_process(process)
            raise


async def _read_process_streams(
    process: Any,
    *,
    stdin_payload: bytes | None,
    output_limit: int | None,
    stderr_tail: bytearray,
) -> tuple[bytes, bool, bytes, int]:
    """Handle the three pipes concurrently from start, and wait for the child to exit."""

    stdout_bytes: bytes = b""
    stderr_bytes: bytes = b""
    stdout_truncated = False

    async def read_stdout() -> None:
        """Read stdout; kill the process at once when a finite limit is exceeded."""

        nonlocal stdout_bytes, stdout_truncated

        async def kill_at_limit() -> None:
            """Kill the still-running child the first time stdout overflows."""

            await _terminate_process(process)

        stdout_bytes, stdout_truncated = await _drain_stream(
            process.stdout,
            limit=output_limit,
            on_limit=kill_at_limit,
        )

    async def read_stderr() -> None:
        """Drain stderr fully; the stdout limit does not apply to diagnostics."""

        nonlocal stderr_bytes
        stderr_bytes, _ = await _drain_stream(
            process.stderr,
            limit=None,
            tail=stderr_tail,
        )

    async def write_stdin() -> None:
        """Send all of stdin, then close the pipe; ignore an early child close as ``communicate`` does."""

        if process.stdin is None:
            return
        try:
            if stdin_payload is not None:
                await process.stdin.send(stdin_payload)
        except (BrokenPipeError, anyio.BrokenResourceError, anyio.ClosedResourceError):
            pass
        finally:
            with suppress(
                BrokenPipeError,
                anyio.BrokenResourceError,
                anyio.ClosedResourceError,
            ):
                await process.stdin.aclose()

    async with anyio.create_task_group() as task_group:
        # Schedule all three pipes before waiting for exit, so large data in one direction cannot block another.
        task_group.start_soon(read_stdout)
        task_group.start_soon(read_stderr)
        task_group.start_soon(write_stdin)
        return_code = await process.wait()
    return stdout_bytes, stdout_truncated, stderr_bytes, return_code


method = Method()
