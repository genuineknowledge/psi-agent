"""Run directories, bindings and resume support for the Method runtime."""

from __future__ import annotations

import json
import math
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from hashlib import sha256
from importlib import import_module
from os import PathLike
from secrets import choice
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import anyio
from anyio.lowlevel import checkpoint_if_cancelled
from loguru import logger

from .._atomic_io import atomic_write_bytes, atomic_write_text
from .model import (
    ExecutionTrace,
    RunResult,
    SessionRunner,
    TraceKind,
    TraceStatus,
    aggregate_tokens,
    assert_safe_name,
)

if TYPE_CHECKING:
    from .method import Method

type Program = Callable[[RunContext], Awaitable[object]]
type PathValue = str | PathLike[str] | anyio.Path

_CURRENT_RUN: ContextVar[RunContext | None] = ContextVar(
    "method_current_run",
    default=None,
)
_CURRENT_TRACE: ContextVar[ExecutionTrace | None] = ContextVar(
    "method_current_trace",
    default=None,
)


def _now_iso() -> str:
    """Return an ISO 8601 UTC timestamp."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _make_run_id() -> str:
    """Make a sortable run id with a random suffix."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    suffix = "".join(choice("0123456789abcdefghijklmnopqrstuvwxyz") for _ in range(6))
    return f"{stamp}-{suffix}"


def _leaf_errors(error: BaseException, *, depth: int = 0) -> list[BaseException]:
    """Unwrap anyio task-group exception groups and return the innermost leaf."""

    if isinstance(error, BaseExceptionGroup) and depth < 5:
        leaves: list[BaseException] = []
        for nested in error.exceptions:
            leaves.extend(_leaf_errors(nested, depth=depth + 1))
        return leaves
    return [error]


def _error_text(error: BaseException) -> str:
    """Readable, non-empty text for an exception, with task-group wrappers unwrapped.

    anyio wraps child failures as ``ExceptionGroup: unhandled errors in a TaskGroup (1 sub-exception)``,
    which names no method or Step and reads like a kernel bug. A single leaf keeps its message; when
    unwrapping is needed the exception type name is kept as well.
    """

    leaves = _leaf_errors(error)
    if len(leaves) == 1 and leaves[0] is error:
        text = str(error)
        return text or error.__class__.__name__
    rendered: list[str] = []
    for leaf in leaves:
        text = str(leaf).strip()
        label = f"{type(leaf).__name__}: {text}" if text else type(leaf).__name__
        if label not in rendered:
            rendered.append(label)
    return "; ".join(rendered) if rendered else error.__class__.__name__


def stable_payload_hash(value: object) -> str:
    """Stable SHA-256 digest of a JSON-serializable value."""
    payload = json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return sha256(payload.encode("utf-8")).hexdigest()


async def _atomic_write_bytes(path: anyio.Path, value: bytes) -> None:
    """Write bytes by atomic replace."""
    await atomic_write_bytes(path, value)


async def _atomic_write_text(path: anyio.Path, value: str) -> None:
    """Write a UTF-8 text file by atomic replace."""
    await atomic_write_text(path, value)


async def _atomic_write_json(
    path: anyio.Path,
    value: Mapping[str, object],
) -> None:
    """Write a mapping as formatted JSON by atomic replace."""
    payload = json.dumps(
        value,
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    )
    await _atomic_write_text(path, f"{payload}\n")


async def _remove_tree(path: anyio.Path) -> None:
    """Delete a directory tree recursively without following symlinks."""
    if await path.is_symlink():
        await path.unlink()
        return
    if await path.is_junction():
        await path.rmdir()
        return
    async for child in path.iterdir():
        if await child.is_symlink():
            await child.unlink()
        elif not await child.is_dir():
            try:
                await child.unlink()
            except PermissionError:
                await child.chmod(0o700)
                await child.unlink()
        elif await child.is_junction():
            await child.rmdir()
        else:
            await _remove_tree(child)
    await path.rmdir()


async def _resolve_direct_child(
    path: anyio.Path,
    parent: anyio.Path,
    *,
    label: str,
) -> anyio.Path:
    """Check that the path is a direct, non-link child of the parent."""
    if await path.is_symlink():
        raise ValueError(f"{label} must not be a symbolic link")
    resolved = await path.resolve()
    if resolved != anyio.Path(parent, path.name):
        raise ValueError(f"{label} escapes its parent directory")
    return resolved


async def _ensure_run_subdirectory(
    run_dir: anyio.Path,
    name: str,
) -> anyio.Path:
    """Ensure a direct child directory of the run directory exists and is safe."""
    path = anyio.Path(run_dir, name)
    if await path.exists():
        if not await path.is_dir():
            raise ValueError(f'run path "{name}" must be a directory')
    else:
        await path.mkdir()
    return await _resolve_direct_child(
        path,
        run_dir,
        label=f'run path "{name}"',
    )


async def _validate_existing_run_subdirectory(
    run_dir: anyio.Path,
    name: str,
) -> None:
    """Check existing run subdirectories read-only; missing ones are created after preflight."""
    path = anyio.Path(run_dir, name)
    if not await path.exists():
        return
    if not await path.is_dir():
        raise ValueError(f'run path "{name}" must be a directory')
    await _resolve_direct_child(
        path,
        run_dir,
        label=f'run path "{name}"',
    )


class RunContext:
    """Mutable run state valid for one ``run()``.

    Binding names are assigned once. Shared state such as name reservations and trace children is
    guarded by ``_lock``.
    """

    def __init__(
        self,
        *,
        run_id: str,
        run_dir: anyio.Path,
        inputs: Mapping[str, str],
        runner: SessionRunner | None,
        root_trace: ExecutionTrace,
        resumed: bool,
        resume_bindings: Mapping[str, str],
    ) -> None:
        """Initialize from an already created run directory and resume state."""
        self.run_id = run_id
        self.run_dir = str(run_dir)
        self.runner = runner
        self.root_trace = root_trace
        self.resumed = resumed
        self._path = run_dir
        self._inputs = dict(inputs)
        self._resume_bindings = dict(resume_bindings)
        self._resume_metadata: dict[str, dict[str, object]] = {}
        self._services: dict[str, object] = {}
        self._blocks: dict[str, object] = {}
        self._input_names: set[str] = set()
        # Resume bindings are cache inputs, not writes performed by this run.
        # A cache miss may replace one once; a second current-run write still
        # fails through this set.
        self._binding_names: set[str] = set()
        self._binding_reservations: set[str] = set()
        self._call_ordinals: dict[str, set[int]] = {}
        self._call_ordinal_reservations: set[tuple[str, int]] = set()
        self._session_call_counts: dict[str, int] = {}
        self._service_call_counts: dict[str, int] = {}
        self._progress_started: set[str] = set()
        self._progress_finished: set[str] = set()
        self._lock = anyio.Lock()
        self._sealed = False

    async def input(self, name: str, default_value: str) -> str:
        """Read and persist a named input that run-time injected values may override."""
        self._ensure_open()
        normalized = assert_safe_name(name)
        async with self._trace("input", normalized) as trace:
            value = await self._read_input(normalized, default_value)
            trace.output_summary = value
            return value

    async def save(self, name: str, value: str) -> None:
        """Persist a named binding through the single-assignment path."""
        self._ensure_open()
        normalized = assert_safe_name(name)
        await self._commit_binding(
            normalized,
            value,
            metadata=self._binding_metadata(
                normalized,
                produced_by="method.output",
                operation="output",
            ),
        )

    @property
    def services(self) -> dict[str, object]:
        """Services registered for this run."""
        return self._services

    @property
    def blocks(self) -> dict[str, object]:
        """Blocks registered for this run."""
        return self._blocks

    @property
    def method(self) -> Method:
        """The package-level ``method`` API, bound to the same run as this context."""
        # Resolved lazily to avoid an import cycle between runtime and method.
        module = import_module(".method", __package__)
        return cast("Method", module.method)

    def _ensure_open(self) -> None:
        """Check that the context is not sealed."""
        if self._sealed:
            raise RuntimeError("run context is sealed")

    def _binding_metadata(
        self,
        name: str,
        *,
        produced_by: str,
        tokens: Mapping[str, int | None] | None = None,
        **details: object,
    ) -> dict[str, object]:
        """Build the metadata needed to persist a binding and check it on resume."""
        trace = _CURRENT_TRACE.get() or self.root_trace
        produced_at = _now_iso()
        metadata: dict[str, object] = {
            "name": name,
            "produced_by": produced_by,
            "produced_at": produced_at,
            "source_node": trace.trace_id,
        }
        if tokens is not None:
            metadata["tokens"] = dict(tokens)
        metadata.update(details)
        return metadata

    async def _read_input(self, name: str, default_value: str) -> str:
        """Read an input once and write it to the run directory on success."""
        normalized = assert_safe_name(name)
        if not isinstance(default_value, str):
            raise TypeError("input default_value must be a string")
        async with self._lock:
            self._ensure_open()
            if normalized in self._input_names:
                raise ValueError(f'input "{normalized}" was already read')
            self._input_names.add(normalized)

        value = self._inputs.get(normalized, default_value)
        if not isinstance(value, str):
            with anyio.CancelScope(shield=True):
                async with self._lock:
                    self._input_names.discard(normalized)
            raise TypeError(f'input "{normalized}" must be a string')
        try:
            await _atomic_write_text(
                anyio.Path(self._path, "input", f"{normalized}.md"),
                value,
            )
        except BaseException:
            with anyio.CancelScope(shield=True):
                async with self._lock:
                    self._input_names.discard(normalized)
            raise
        return value

    async def _reserve_binding(self, name: str) -> str:
        """Reserve a binding name that does not exist yet."""
        normalized = assert_safe_name(name)
        async with self._lock:
            self._ensure_open()
            if normalized in self._binding_names or normalized in self._binding_reservations:
                raise ValueError(f'binding "{normalized}" already exists')
            # Reserving under the lock keeps concurrent calls from getting the same name.
            self._binding_reservations.add(normalized)
        return normalized

    async def _release_binding(
        self,
        name: str,
        *,
        call_base: str | None = None,
        call_count: int | None = None,
    ) -> None:
        """Release an uncommitted name and optional call-number reservation so a retry can reuse them."""
        with anyio.CancelScope(shield=True):
            async with self._lock:
                self._binding_reservations.discard(name)
                if call_base is not None and call_count is not None:
                    reservation = (call_base, call_count)
                    if reservation in self._call_ordinal_reservations:
                        self._call_ordinal_reservations.remove(reservation)
                        self._call_ordinals[call_base].discard(call_count)

    async def _reserve_auto_binding(self, base: str) -> str:
        """Reserve the base name, or the first free name with an increasing suffix."""
        normalized = assert_safe_name(base)
        suffix = 1
        while True:
            candidate = normalized if suffix == 1 else f"{normalized}.{suffix}"
            try:
                return await self._reserve_binding(candidate)
            except ValueError:
                suffix += 1

    async def _reserve_call_binding(
        self,
        base: str,
        binding_name: str | None,
        *,
        ordinal_base: str | None = None,
    ) -> tuple[str, str, int]:
        """Reserve a call binding; the sequence number advances only on a cache hit or a successful write."""
        normalized = assert_safe_name(base)
        ordinal = assert_safe_name(ordinal_base or base)
        explicit = assert_safe_name(binding_name) if binding_name is not None else None
        async with self._lock:
            self._ensure_open()
            ordinals = self._call_ordinals.setdefault(ordinal, set())
            count = 1
            while True:
                if count in ordinals:
                    count += 1
                    continue
                candidate = explicit or (normalized if count == 1 else f"{normalized}.{count}")
                if candidate not in self._binding_names and candidate not in self._binding_reservations:
                    break
                if explicit is not None:
                    raise ValueError(f'binding "{candidate}" already exists')
                count += 1
            # The name is locked, but the number is provisional; a retry after failure gets the same number.
            self._binding_reservations.add(candidate)
            ordinals.add(count)
            self._call_ordinal_reservations.add((ordinal, count))
        return candidate, ordinal, count

    async def _commit_reserved_call(
        self,
        name: str,
        base: str,
        count: int,
        *,
        call_owner: str | None = None,
        service_call: bool = False,
    ) -> None:
        """Commit the identity of a cached call without rewriting its binding file."""
        if service_call and call_owner is None:
            raise RuntimeError("service_call requires call_owner")
        with anyio.CancelScope(shield=True):
            async with self._lock:
                self._ensure_open()
                reservation = (base, count)
                if reservation not in self._call_ordinal_reservations:
                    raise RuntimeError(f'call ordinal for "{base}" is not reserved')
                self._call_ordinal_reservations.remove(reservation)
                self._binding_reservations.remove(name)
                self._binding_names.add(name)
                if call_owner is not None:
                    self._increment_call_count(
                        call_owner,
                        service=service_call,
                    )

    def _increment_call_count(
        self,
        owner: str,
        *,
        service: bool,
    ) -> None:
        """Record a successful or cached call while holding the run lock."""
        counts = self._service_call_counts if service else self._session_call_counts
        counts[owner] = counts.get(owner, 0) + 1

    async def _commit_reserved_binding(
        self,
        name: str,
        value: str,
        *,
        metadata: Mapping[str, object] | None = None,
        call_base: str | None = None,
        call_count: int | None = None,
        call_owner: str | None = None,
        service_call: bool = False,
    ) -> None:
        """Commit a reserved binding once its content and metadata are on disk."""
        if (call_base is None) != (call_count is None):
            await self._release_binding(name)
            raise RuntimeError("call_base and call_count must be provided together")
        if service_call and call_owner is None:
            await self._release_binding(
                name,
                call_base=call_base,
                call_count=call_count,
            )
            raise RuntimeError("service_call requires call_owner")
        if not isinstance(value, str):
            await self._release_binding(
                name,
                call_base=call_base,
                call_count=call_count,
            )
            raise TypeError("binding value must be a string")

        metadata_payload = dict(metadata or {})
        trace = _CURRENT_TRACE.get() or self.root_trace
        metadata_payload.setdefault("name", name)
        metadata_payload.setdefault(
            "produced_by",
            str(metadata_payload.get("operation", "run")),
        )
        metadata_payload.setdefault("produced_at", _now_iso())
        metadata_payload.setdefault("source_node", trace.trace_id)
        try:
            json.dumps(metadata_payload)
        except (TypeError, ValueError) as error:
            await self._release_binding(
                name,
                call_base=call_base,
                call_count=call_count,
            )
            raise TypeError("binding metadata must be JSON serializable") from error

        binding_path = anyio.Path(self._path, "bindings", f"{name}.md")
        metadata_path = anyio.Path(self._path, "bindings", f"{name}.meta.json")
        previous_value = self._resume_bindings.get(name)
        previous_metadata = self._resume_metadata.get(name)
        try:
            self._ensure_open()
            await _atomic_write_text(binding_path, value)
            # Metadata is the commit marker: it must never describe content
            # that has not reached its binding file yet.
            await _atomic_write_json(
                metadata_path,
                metadata_payload,
            )

            async with self._lock:
                self._ensure_open()
                if call_base is not None and call_count is not None:
                    reservation = (call_base, call_count)
                    if reservation not in self._call_ordinal_reservations:
                        raise RuntimeError(
                            f'call ordinal for "{call_base}" is not reserved',
                        )
                    self._call_ordinal_reservations.remove(reservation)
                # Commit name, number and resume snapshot only after content and metadata are written.
                self._binding_reservations.remove(name)
                self._binding_names.add(name)
                self._resume_bindings[name] = value
                self._resume_metadata[name] = metadata_payload
                if call_owner is not None:
                    self._increment_call_count(
                        call_owner,
                        service=service_call,
                    )
        except BaseException:
            with anyio.CancelScope(shield=True):
                # Every rollback step is attempted, but none may replace the
                # original write error or cancellation.
                binding_restored = False
                try:
                    if previous_value is None:
                        if await binding_path.exists():
                            await binding_path.unlink()
                    else:
                        await _atomic_write_text(binding_path, previous_value)
                    binding_restored = True
                except Exception as rollback_error:
                    logger.error(f'Failed to restore binding "{name}": {rollback_error}')
                try:
                    if not binding_restored or previous_metadata is None:
                        if await metadata_path.exists():
                            await metadata_path.unlink()
                    else:
                        await _atomic_write_json(metadata_path, previous_metadata)
                except Exception as rollback_error:
                    logger.error(f'Failed to restore metadata for binding "{name}": {rollback_error}')
                    try:
                        if await metadata_path.exists():
                            await metadata_path.unlink()
                    except Exception as cleanup_error:
                        logger.error(
                            f'Failed to remove metadata for binding "{name}": {cleanup_error}',
                        )
                try:
                    await self._release_binding(
                        name,
                        call_base=call_base,
                        call_count=call_count,
                    )
                except Exception as rollback_error:
                    logger.error(f'Failed to release binding "{name}": {rollback_error}')
            raise

    async def _commit_binding(
        self,
        name: str,
        value: str,
        *,
        metadata: Mapping[str, object] | None = None,
    ) -> None:
        """Reserve a name and save the binding through the common commit path."""
        normalized = await self._reserve_binding(name)
        await self._commit_reserved_binding(
            normalized,
            value,
            metadata=metadata,
        )

    def _resume_binding(self, name: str) -> str | None:
        """Content of the same-named binding in the resume directory."""
        return self._resume_bindings.get(name)

    def _resume_binding_metadata(self, name: str) -> dict[str, object] | None:
        """A copy of the same-named binding metadata in the resume directory."""
        payload = self._resume_metadata.get(name)
        if payload is None:
            return None
        return dict(payload)

    def _resume_lookup(
        self,
        binding_name: str,
        *,
        cache_key: str | None,
        operation: str,
    ) -> str | None:
        """Find a reusable resume binding by operation and optional cache key."""
        # Auto-binding only resolves naming; resume lookup must also match operation and cache key.
        cached = self._resume_binding(binding_name)
        if cached is None:
            return None
        metadata = self._resume_binding_metadata(binding_name)
        if metadata is None:
            return None
        stored_operation = metadata.get("operation")
        if stored_operation is not None and stored_operation != operation:
            return None
        if cache_key is not None:
            stored_cache_key = metadata.get("cache_key")
            if stored_cache_key != cache_key:
                return None
        return cached

    def _register(
        self,
        registry: dict[str, object],
        name: str,
        value: object,
        *,
        kind: str,
    ) -> str:
        """Add a unique, safe name and value to the registry."""
        normalized = assert_safe_name(name)
        self._ensure_open()
        if normalized in registry:
            raise ValueError(f'{kind} "{normalized}" is already defined')
        registry[normalized] = value
        return normalized

    async def _append_child(
        self,
        parent: ExecutionTrace,
        child: ExecutionTrace,
    ) -> None:
        """Attach a child trace to its parent under the lock, keeping the execution graph consistent."""
        async with self._lock:
            self._ensure_open()
            parent.children = (*parent.children, child)

    async def _record_progress(
        self,
        trace: ExecutionTrace,
        event: str,
    ) -> None:
        """Append node_start/node_end progress events compatible with the reference implementation."""
        record: dict[str, object] = {
            "ts": _now_iso(),
            "event": event,
            "id": trace.trace_id,
            "type": trace.kind,
            "label": trace.label,
        }
        if event == "node_end":
            record["status"] = trace.status
            record["durationMs"] = trace.duration_ms
        line = json.dumps(
            record,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        async with self._lock:
            with anyio.CancelScope(shield=True):
                stream = await anyio.Path(
                    self._path,
                    "progress.jsonl",
                ).open("a", encoding="utf-8")
                async with stream:
                    await stream.write(f"{line}\n")
                if event == "node_start":
                    self._progress_started.add(trace.trace_id)
                elif event == "node_end":
                    self._progress_started.discard(trace.trace_id)
                    self._progress_finished.add(trace.trace_id)
        await checkpoint_if_cancelled()

    @asynccontextmanager
    async def _trace(
        self,
        kind: TraceKind,
        label: str,
        *,
        input_summary: str | None = None,
        metadata: Mapping[str, object] | None = None,
    ) -> AsyncIterator[ExecutionTrace]:
        """Record one child operation's lifecycle under the current trace."""
        # The child trace binds to the parent at entry, not to whatever the caller links by hand.
        parent = _CURRENT_TRACE.get() or self.root_trace
        trace = ExecutionTrace(
            trace_id=f"{kind}-{uuid4().hex[:12]}",
            kind=kind,
            label=label,
            started_at=_now_iso(),
            input_summary=input_summary,
            metadata=dict(metadata or {}),
        )
        started = time.perf_counter()
        token = None
        try:
            await self._append_child(parent, trace)
            try:
                await self._record_progress(trace, "node_start")
            except Exception as progress_error:
                # progress.jsonl is a best-effort signal and must not block the business node.
                logger.error(
                    f"Failed to persist start event for trace {trace.trace_id}: {progress_error}",
                )
            # The token lets nested method operations inherit this trace and restores the parent on exit.
            token = _CURRENT_TRACE.set(trace)
            yield trace
            trace.status = "ok"
            trace.finished_at = _now_iso()
            trace.duration_ms = (time.perf_counter() - started) * 1_000
            if trace.trace_id not in self._progress_started:
                try:
                    await self._record_progress(trace, "node_start")
                except Exception as progress_error:
                    logger.error(
                        f"Failed to persist start event for completed trace {trace.trace_id}: {progress_error}",
                    )
            try:
                await self._record_progress(trace, "node_end")
            except Exception as progress_error:
                logger.error(
                    f"Failed to persist completed trace {trace.trace_id}: {progress_error}",
                )
        except BaseException as error:
            if not any(child is trace for child in parent.children):
                raise
            if trace.trace_id in self._progress_finished:
                # The node_end write completed; a cancellation checkpoint after
                # it must not rewrite the same terminal event as cancelled.
                raise
            cancelled = isinstance(error, anyio.get_cancelled_exc_class())
            # Record the final state on cancellation too; the shield keeps cancellation from interrupting it.
            with anyio.CancelScope(shield=cancelled):
                # The error goes into the trace so the sealed execution graph keeps the failure reason.
                trace.status = "cancelled" if cancelled else "error"
                trace.error = _error_text(error)
                trace.finished_at = _now_iso()
                trace.duration_ms = (time.perf_counter() - started) * 1_000
                if trace.trace_id not in self._progress_started:
                    try:
                        await self._record_progress(trace, "node_start")
                    except Exception as progress_error:
                        logger.error(
                            f"Failed to persist start event for trace "
                            f"{trace.trace_id} while handling "
                            f"{error.__class__.__name__}: {progress_error}",
                        )
                try:
                    await self._record_progress(trace, "node_end")
                except Exception as progress_error:
                    logger.error(
                        f"Failed to persist trace {trace.trace_id} while handling "
                        f"{error.__class__.__name__}: {progress_error}",
                    )
            raise
        finally:
            # Whether it succeeded, failed or was cancelled, the child trace must not leak into later operations.
            if token is not None:
                _CURRENT_TRACE.reset(token)

    async def _seal(self) -> None:
        """Seal the context so nothing new registers once final state starts being written."""
        async with self._lock:
            self._sealed = True

    async def _write_trace_file(
        self,
        name: str,
        trace: ExecutionTrace,
    ) -> None:
        """Write a named trace as its own diagnostic file; a failure is only logged."""
        # progress.jsonl is a running snapshot; a named trace file is the record of one finished operation.
        try:
            await _atomic_write_json(
                anyio.Path(self._path, "trace", f"{assert_safe_name(name)}.json"),
                trace.to_dict(),
            )
        except Exception as error:
            logger.error(f'Failed to persist diagnostic trace "{name}": {error}')


def current_run_context() -> RunContext:
    """The run context from the ContextVar; raises clearly when absent."""
    context = _CURRENT_RUN.get()
    if context is None:
        raise RuntimeError("method operation requires an active run() context")
    return context


async def _validate_resume_inputs(run_dir: anyio.Path) -> None:
    """Check the names and locations of input artifacts in a resume run."""
    names: set[str] = set()
    directory = anyio.Path(run_dir, "input")
    if not await directory.exists():
        return
    if not await directory.is_dir():
        raise ValueError('resume path "input" must be a directory')
    directory = await _resolve_direct_child(
        directory,
        run_dir,
        label='resume path "input"',
    )
    try:
        paths = [path async for path in directory.iterdir()]
    except OSError as error:
        logger.warning(f'Ignoring unreadable resume input directory "{directory}": {error}')
        return
    for path in paths:
        if not path.name.endswith(".md"):
            continue
        if await path.is_symlink():
            raise ValueError(f'resume input "{path.name}" must not be a symbolic link')
        if not await path.is_file():
            continue
        path = await _resolve_direct_child(
            path,
            directory,
            label=f'resume input "{path.name}"',
        )
        name = path.name.removesuffix(".md")
        try:
            normalized = assert_safe_name(name)
        except ValueError:
            continue
        if normalized != name:
            raise ValueError(
                f'resume input name "{name}" must use NFC normalization',
            )
        if normalized in names:
            raise ValueError(
                f'duplicate resume input after NFC normalization: "{normalized}"',
            )
        names.add(normalized)


async def _load_resume_bindings(run_dir: anyio.Path) -> dict[str, str]:
    """Load safe Markdown bindings from the resume run's direct bindings subdirectory."""
    bindings: dict[str, str] = {}
    names: set[str] = set()
    directory = anyio.Path(run_dir, "bindings")
    if not await directory.exists():
        return bindings
    if not await directory.is_dir():
        raise ValueError('resume path "bindings" must be a directory')
    directory = await _resolve_direct_child(
        directory,
        run_dir,
        label='resume path "bindings"',
    )
    try:
        paths = [path async for path in directory.iterdir()]
    except OSError as error:
        logger.warning(f'Ignoring unreadable resume bindings directory "{directory}": {error}')
        return bindings
    for path in paths:
        if not path.name.endswith(".md"):
            continue
        if await path.is_symlink():
            raise ValueError(f'resume binding "{path.name}" must not be a symbolic link')
        if not await path.is_file():
            continue
        path = await _resolve_direct_child(
            path,
            directory,
            label=f'resume binding "{path.name}"',
        )
        # Only direct regular files under bindings are accepted, and they must stay inside after resolving.
        name = path.name.removesuffix(".md")
        try:
            normalized = assert_safe_name(name)
        except ValueError:
            continue
        if normalized != name:
            raise ValueError(
                f'resume binding name "{name}" must use NFC normalization',
            )
        if normalized in names:
            raise ValueError(
                f'duplicate resume binding after NFC normalization: "{normalized}"',
            )
        names.add(normalized)
        try:
            bindings[normalized] = await path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            logger.warning(f'Ignoring unreadable resume binding "{path.name}": {error}')
    return bindings


async def _load_resume_metadata(
    run_dir: anyio.Path,
    binding_names: set[str],
) -> dict[str, dict[str, object]]:
    """Load the direct metadata files matching the resume bindings."""
    payloads: dict[str, dict[str, object]] = {}
    names: set[str] = set()
    directory = anyio.Path(run_dir, "bindings")
    if not await directory.exists():
        return payloads
    if not await directory.is_dir():
        raise ValueError('resume path "bindings" must be a directory')
    directory = await _resolve_direct_child(
        directory,
        run_dir,
        label='resume path "bindings"',
    )
    try:
        paths = [path async for path in directory.iterdir()]
    except OSError as error:
        logger.warning(f'Ignoring unreadable resume metadata directory "{directory}": {error}')
        return payloads
    for path in paths:
        if not path.name.endswith(".meta.json"):
            continue
        if await path.is_symlink():
            raise ValueError(
                f'resume binding metadata "{path.name}" must not be a symbolic link',
            )
        if not await path.is_file():
            continue
        path = await _resolve_direct_child(
            path,
            directory,
            label=f'resume binding metadata "{path.name}"',
        )
        # Metadata and bindings load separately; names must each be unique after NFC normalization.
        name = path.name.removesuffix(".meta.json")
        try:
            normalized = assert_safe_name(name)
        except ValueError:
            continue
        if normalized != name:
            raise ValueError(
                f'resume binding metadata name "{name}" must use NFC normalization',
            )
        if normalized in names:
            raise ValueError(
                f'duplicate resume metadata after NFC normalization: "{normalized}"',
            )
        names.add(normalized)
        if normalized not in binding_names:
            continue
        try:
            raw = json.loads(await path.read_text(encoding="utf-8"))
        except Exception as error:
            logger.warning(f'Ignoring corrupt resume metadata "{path.name}": {error}')
            continue
        if not isinstance(raw, dict):
            logger.warning(
                f'Ignoring corrupt resume metadata "{path.name}": expected a JSON object',
            )
            continue
        payloads[normalized] = dict(raw)
    return payloads


async def _persist_final_state(
    context: RunContext,
    *,
    status: TraceStatus,
    started_at: str,
    started: float,
    error: BaseException | None,
    resume_from_run_id: str | None,
    program_snapshot: str | None,
) -> None:
    """Seal the root trace and write the finished execution graph and run metadata."""
    finished_at = _now_iso()
    duration_ms = (time.perf_counter() - started) * 1_000
    context.root_trace.status = status
    context.root_trace.finished_at = finished_at
    context.root_trace.duration_ms = duration_ms
    if error is not None:
        context.root_trace.error = _error_text(error)
    tokens = aggregate_tokens(context.root_trace)
    session_calls = {name: count for name, count in context._session_call_counts.items() if not name.startswith("__")}
    evaluator_calls = {name: count for name, count in context._session_call_counts.items() if name.startswith("__")}

    # progress.jsonl is a progress snapshot; the final execution graph and meta are the sealed record.
    await _atomic_write_json(
        anyio.Path(context._path, "execution-graph.json"),
        {
            "run_id": context.run_id,
            "root": context.root_trace.to_dict(),
        },
    )
    await _atomic_write_json(
        anyio.Path(context._path, "meta.json"),
        {
            "run_id": context.run_id,
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_ms": duration_ms,
            "status": status,
            "error": _error_text(error) if error is not None else None,
            "resumed": resume_from_run_id is not None,
            "resume_from_run_id": resume_from_run_id,
            "program_snapshot": program_snapshot,
            "session_calls": session_calls,
            "evaluator_calls": evaluator_calls,
            "service_calls": dict(context._service_call_counts),
            "total_tokens": {
                "input": tokens.input,
                "output": tokens.output,
            },
            "llm_calls": tokens.calls,
            "user_tokens": {
                "input": tokens.user.input,
                "output": tokens.user.output,
            },
            "user_llm_calls": tokens.user.calls,
            "evaluator_tokens": {
                "input": tokens.internal.input,
                "output": tokens.internal.output,
            },
            "evaluator_llm_calls": tokens.internal.calls,
            "tokens": {
                "user": {
                    "calls": tokens.user.calls,
                    "input": tokens.user.input,
                    "output": tokens.user.output,
                },
                "internal": {
                    "calls": tokens.internal.calls,
                    "input": tokens.internal.input,
                    "output": tokens.internal.output,
                },
                "calls": tokens.calls,
                "input": tokens.input,
                "output": tokens.output,
            },
        },
    )


def _validate_gc_retention(
    keep_count: int,
    keep_days: int | float,
) -> None:
    """Validate the automatic cleanup retention arguments."""
    if isinstance(keep_count, bool) or not isinstance(keep_count, int):
        raise TypeError("keep_count must be an integer")
    if isinstance(keep_days, bool) or not isinstance(keep_days, int | float):
        raise TypeError("keep_days must be a number")
    try:
        finite = math.isfinite(keep_days)
    except OverflowError as error:
        raise ValueError("keep_days must be finite") from error
    if not finite:
        raise ValueError("keep_days must be finite")
    if keep_count < 0 or keep_days < 0:
        raise ValueError("keep_count and keep_days must be non-negative")


async def run(
    program: Program,
    *,
    runs_dir: PathValue = "runs",
    inputs: Mapping[str, str] | None = None,
    runner: SessionRunner | None = None,
    run_id: str | None = None,
    resume_from_run_id: str | None = None,
    throw_on_error: bool = False,
    program_path: PathValue | None = None,
    keep_count: int = 50,
    keep_days: int | float = 7,
) -> RunResult:
    """Run a Method program and seal its dynamic trace."""

    _validate_gc_retention(keep_count, keep_days)
    if run_id is not None and resume_from_run_id is not None:
        raise ValueError("run_id and resume_from_run_id are mutually exclusive")
    if run_id == "last":
        raise ValueError('run_id "last" is reserved for resume_from_run_id')
    root = anyio.Path(runs_dir)
    if resume_from_run_id == "last":
        latest: str | None = None
        try:
            async for child in root.iterdir():
                try:
                    is_directory = await child.is_dir()
                except OSError as error:
                    logger.warning(
                        f'Failed to inspect Method run "{child.name}": {error}',
                    )
                    continue
                if is_directory and (latest is None or child.name > latest):
                    latest = child.name
        except OSError as error:
            raise FileNotFoundError(
                f'resume run "last" could not read {root}',
            ) from error
        if latest is None:
            raise FileNotFoundError(f'resume run "last" found no runs in {root}')
        resume_from_run_id = latest
    selected_id = assert_safe_name(
        resume_from_run_id if resume_from_run_id is not None else run_id if run_id is not None else _make_run_id(),
    )
    resumed = resume_from_run_id is not None

    normalized_inputs: dict[str, str] = {}
    for name, value in (inputs or {}).items():
        normalized = assert_safe_name(name)
        if not isinstance(value, str):
            raise TypeError(f'input "{normalized}" must be a string')
        if normalized in normalized_inputs:
            raise ValueError(
                f'duplicate input after NFC normalization: "{normalized}"',
            )
        normalized_inputs[normalized] = value

    created_run = False
    resume_bindings: dict[str, str] = {}
    resume_metadata: dict[str, dict[str, object]] = {}
    try:
        # Phase 1: validate an existing resume run, or create and constrain a new direct run subdirectory.
        if resumed:
            if not await root.exists():
                raise FileNotFoundError(
                    f'resume run "{selected_id}" does not exist in {root}',
                )
            root_resolved = await root.resolve()
            candidate = anyio.Path(root, selected_id)
            if await candidate.is_symlink():
                raise ValueError(f'resume run "{selected_id}" must not be a symbolic link')
            if not await candidate.is_dir():
                raise FileNotFoundError(
                    f'resume run "{selected_id}" does not exist in {root}',
                )
            run_path = await _resolve_direct_child(
                candidate,
                root_resolved,
                label=f'resume run "{selected_id}"',
            )
            for directory in ("input", "bindings", "trace"):
                await _validate_existing_run_subdirectory(run_path, directory)
            await _validate_resume_inputs(run_path)
            resume_bindings = await _load_resume_bindings(run_path)
            resume_metadata = await _load_resume_metadata(
                run_path,
                set(resume_bindings),
            )
        else:
            await root.mkdir(parents=True, exist_ok=True)
            root_resolved = await root.resolve()
            run_path = anyio.Path(root_resolved, selected_id)
            with anyio.CancelScope(shield=True):
                await run_path.mkdir()
                created_run = True
            await checkpoint_if_cancelled()
            run_path = await _resolve_direct_child(
                run_path,
                root_resolved,
                label=f'run "{selected_id}"',
            )

        for directory in ("input", "bindings", "trace"):
            await _ensure_run_subdirectory(run_path, directory)

        if not resumed:
            try:
                await gc_runs(
                    root_resolved,
                    keep_count=keep_count,
                    keep_days=keep_days,
                    exclude_run_id=selected_id,
                )
            except Exception as cleanup_error:
                logger.warning(
                    f"Automatic Method run cleanup failed: {cleanup_error}",
                )

        snapshot_status: str | None = None
        source = anyio.Path(program_path) if program_path is not None else anyio.Path(sys.argv[0]) if sys.argv else None
        if source is not None:
            # The entry script stands in for TypeScript's process.argv[1]; the program snapshot is best-effort
            # whether the path came from an argument or the host.
            try:
                if await source.is_file():
                    await _atomic_write_bytes(
                        anyio.Path(run_path, "program.py"),
                        await source.read_bytes(),
                    )
                    snapshot_status = str(source)
                else:
                    snapshot_status = f"unavailable: {source}"
                    logger.warning(
                        f"Failed to snapshot Method program: {source} is not a file",
                    )
            except Exception as snapshot_error:
                snapshot_status = f"unavailable: {source}"
                logger.warning(
                    f"Failed to snapshot Method program: {snapshot_error}",
                )

        started_at = _now_iso()
        started = time.perf_counter()
        root_trace = ExecutionTrace(
            trace_id="run-root",
            kind="run",
            label=selected_id,
            started_at=started_at,
        )
        context = RunContext(
            run_id=selected_id,
            run_dir=run_path,
            inputs=normalized_inputs,
            runner=runner,
            root_trace=root_trace,
            resumed=resumed,
            resume_bindings=resume_bindings,
        )
        # Phase 2: build the context and inject the reusable bindings and metadata loaded during preflight.
        if resumed:
            context._resume_metadata = resume_metadata
    except BaseException:
        if created_run:
            with anyio.CancelScope(shield=True):
                try:
                    if await run_path.exists():
                        await _remove_tree(run_path)
                except Exception as cleanup_error:
                    logger.error(
                        f'Failed to clean incomplete run "{selected_id}": {cleanup_error}',
                    )
        raise

    run_token = _CURRENT_RUN.set(context)
    trace_token = _CURRENT_TRACE.set(root_trace)
    status: TraceStatus = "ok"
    caught: BaseException | None = None
    persistence_error: BaseException | None = None
    try:
        try:
            # Phase 3: run the program inside the run ContextVar and record the final state.
            await program(context)
        except BaseException as error:
            caught = error
            status = "cancelled" if isinstance(error, anyio.get_cancelled_exc_class()) else "error"
        # Phase 4: seal graph, meta and context even if the outer scope is cancelled.
        with anyio.CancelScope(shield=True):
            try:
                await context._seal()
                await _persist_final_state(
                    context,
                    status=status,
                    started_at=started_at,
                    started=started,
                    error=caught,
                    resume_from_run_id=resume_from_run_id,
                    program_snapshot=snapshot_status,
                )
            except BaseException as error:
                persistence_error = error
    finally:
        # Restore the caller's ContextVar after final persistence so run state does not leak across calls.
        _CURRENT_TRACE.reset(trace_token)
        _CURRENT_RUN.reset(run_token)

    cancelled = caught is not None and isinstance(caught, anyio.get_cancelled_exc_class())
    if persistence_error is not None and cancelled:
        logger.error(
            f"Failed to persist cancelled Method run {selected_id}: {persistence_error}",
        )

    # Cancellation may arrive while final persistence is shielded. Propagate it
    # before this otherwise synchronous tail can return a successful result.
    try:
        await checkpoint_if_cancelled()
    except anyio.get_cancelled_exc_class():
        if persistence_error is not None and not cancelled:
            logger.error(
                f"Failed to persist cancelled Method run {selected_id}: {persistence_error}",
            )
        raise

    if persistence_error is not None and not cancelled:
        if caught is not None:
            logger.error(
                f"Method run {selected_id} also failed before final-state persistence failed: {_error_text(caught)}",
            )
        raise persistence_error

    duration_ms = context.root_trace.duration_ms
    assert duration_ms is not None
    logger.info(
        f"Method run {selected_id} finished with status={status} in {duration_ms:.1f}ms",
    )
    if caught is not None and (
        isinstance(caught, anyio.get_cancelled_exc_class()) or not isinstance(caught, Exception) or throw_on_error
    ):
        raise caught
    return RunResult(
        run_id=selected_id,
        run_dir=str(run_path),
        status="error" if status == "error" else "ok",
    )


async def gc_runs(
    runs_dir: PathValue,
    *,
    keep_count: int = 50,
    keep_days: int | float = 7,
    exclude_run_id: str | None = None,
) -> tuple[str, ...]:
    """Clean direct run directories under runs by count and age retention rules."""

    _validate_gc_retention(keep_count, keep_days)
    if exclude_run_id is not None:
        exclude_run_id = assert_safe_name(exclude_run_id)
    if keep_count == 0 and keep_days == 0:
        return ()

    root = anyio.Path(runs_dir)
    try:
        if not await root.exists():
            return ()
        root_resolved = await root.resolve()
        children = [child async for child in root.iterdir()]
    except OSError as error:
        logger.warning(f"Failed to read Method runs directory {root}: {error}")
        return ()
    candidates: list[tuple[str, float, anyio.Path]] = []
    for child in children:
        try:
            normalized_name = assert_safe_name(child.name)
        except ValueError:
            continue
        if normalized_name == exclude_run_id:
            continue
        try:
            if await child.is_symlink() or not await child.is_dir():
                continue
            resolved = await child.resolve()
            if resolved.parent != root_resolved:
                continue
            stat = await child.stat(follow_symlinks=False)
        except Exception as error:
            logger.warning(
                f'Failed to inspect Method run "{child.name}": {error}',
            )
            continue
        candidates.append((child.name, stat.st_mtime, child))

    candidates.sort(key=lambda item: item[0], reverse=True)
    keep: set[str] = set()
    if keep_count > 0:
        keep.update(name for name, _, _ in candidates[:keep_count])
    if keep_days > 0:
        # keep_days and keep_count combine: meeting either condition keeps the run.
        cutoff = time.time() - keep_days * 24 * 60 * 60
        keep.update(name for name, mtime, _ in candidates if mtime >= cutoff)

    deleted: list[str] = []
    for name, _, path in candidates:
        if name in keep:
            continue
        await checkpoint_if_cancelled()
        try:
            with anyio.CancelScope(shield=True):
                await _remove_tree(path)
        except Exception as error:
            logger.warning(f'Failed to remove Method run "{name}": {error}')
        else:
            deleted.append(name)
        await checkpoint_if_cancelled()
    return tuple(deleted)
