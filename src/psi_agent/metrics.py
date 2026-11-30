"""The cross-component observability mechanism: one ``record()`` plus a
replaceable sink.

**It provides the capability, it does not decide the content.** Every field is
passed in by the caller; this module knows no business field name and contains
no product concept. **It carries no monetary amounts and computes no cost** --
cost, if needed, is computed by whatever consumes these records.

``event`` is not validated against an allow-list (the kernel does not decide
content). Current callers use only two values: ``"turn"`` (one line per turn)
and ``"compaction"`` (compaction gets its own line, it is not folded into the
turn that triggered it).

Records land in ``{appdata}/metrics/{YYYY-MM-DD}.jsonl``, where **one file per
day is the rotation**, plus a retention period. It deliberately does **not**
reuse loguru's rotation: log rotation eats history, and cost summaries need to
stay readable across days.

Why a flat module rather than a package: ``ai`` / ``session`` / ``gateway`` and
the like are **components**, with their own process or lifecycle; a **mechanism**
shared across components is always a top-level flat module (``_appdata.py`` /
``_logging.py`` / ``_sockets.py`` / ``_workspace_paths.py``). metrics is the
fourth of that kind. **No underscore prefix**: future callers include the
``workspace/tools/`` layer inside the container (a cross-layer import), and in a
cross-layer contract an underscore prefix means "this should not be imported
from outside".
"""

from __future__ import annotations

import datetime as _dt
import json
import os
from collections.abc import Awaitable, Callable

import anyio
from loguru import logger

from psi_agent._appdata import resolve_appdata_root

_METRICS_ENV = "PSI_METRICS"

# Keep 90 days. Reasoning: the coarsest grain of a cost summary is
# "month-over-month", which needs two calendar months to compare at all, so the
# lower bound is 62 days; 90 days leaves room for a full quarter. The upper
# bound comes from volume: one turn record is about 300 bytes and a single machine
# sees a modest number of turns per day, so 90 days stays small -- while a longer
# retention period buys no new conclusions.
RETENTION_DAYS = 90

# The sink signature: it receives an already-assembled payload and is
# responsible for storing it. This is the only seam for swapping the sink.
MetricsSink = Callable[[dict[str, object]], Awaitable[None]]

# Marker for "already purged today". Purging happens as a side errand on the
# first write of each day rather than in a background task: this module has no
# lifecycle to attach one to (it is not a component), and one file per day makes
# the purge naturally idempotent.
_purged_day: str | None = None


def _enabled() -> bool:
    """On by default, ``PSI_METRICS=0`` turns it off."""
    return (os.environ.get(_METRICS_ENV, "") or "").strip() != "0"


async def _purge_expired(metrics_dir: anyio.Path, today: _dt.date) -> None:
    """Delete day files older than ``RETENTION_DAYS``.

    Only ``YYYY-MM-DD.jsonl`` is recognised; any file whose name does not parse
    as a date is skipped (this module did not write it, so it is not this
    module's to purge).
    """
    cutoff = today - _dt.timedelta(days=RETENTION_DAYS)
    async for entry in metrics_dir.glob("*.jsonl"):
        try:
            day = _dt.date.fromisoformat(entry.stem)
        except ValueError:
            continue
        if day < cutoff:
            await entry.unlink(missing_ok=True)


def _day_of(payload: dict[str, object]) -> _dt.date:
    """Take the day name from the payload's ``ts``; fall back to today if it
    cannot be read.

    The fallback exists so that a custom sink, or a future change to the fields,
    cannot bring the whole recording path down -- the failure mode of
    instrumentation has to be "record something coarser", not "raise".
    """
    try:
        return _dt.datetime.fromisoformat(str(payload["ts"])).date()
    except (KeyError, ValueError):
        return _dt.date.today()


async def _jsonl_sink(payload: dict[str, object]) -> None:
    """Append one JSON line to the current day's file.

    **Open and close the file on every write; hold no handle.** psi-agent
    recompiles the whole workspace once per session (module names carry the
    session_id, and that defeats ``file_hash`` reuse), so if a module-level
    singleton held a handle, this could become one handle per session all
    appending to the same file. Holding no handle sidesteps that without having to confirm the
    behaviour first.

    The write is a binary append and the newline is an explicit ``b"\\n"``: text
    mode on Windows translates ``\\n`` into ``\\r\\n``, and a reader on another
    platform would see the ``\\r`` inside the value of the last field.
    """
    global _purged_day
    root = await resolve_appdata_root()
    metrics_dir = anyio.Path(root) / "metrics"
    await metrics_dir.mkdir(parents=True, exist_ok=True)

    # The day name comes from this line's own ``ts`` rather than a second call
    # to ``today()`` -- reading the clock twice would, on a line that straddles
    # midnight, put it in a day file that disagrees with its ``ts``.
    day = _day_of(payload)
    if _purged_day != day.isoformat():
        _purged_day = day.isoformat()
        await _purge_expired(metrics_dir, day)

    line = json.dumps(payload, ensure_ascii=False)
    async with await (metrics_dir / f"{day.isoformat()}.jsonl").open("ab") as f:
        await f.write(line.encode("utf-8") + b"\n")


_sink: MetricsSink = _jsonl_sink


def set_sink(sink: MetricsSink) -> None:
    """Replace the storage implementation. This seam exists for a second kind
    of sink (sqlite / reporting over the network) and for tests."""
    global _sink
    _sink = sink


async def record(event: str, **fields: object) -> None:
    """Record one data point. The meaning of ``event`` and of the fields is
    entirely up to the caller.

    **async rather than sync**: the storage path goes through
    ``_appdata.resolve_appdata_root()``, which is an async function
    (``anyio.Path``), and this module should not assemble platformdirs paths
    itself to avoid it -- doing so would mean a second literal copy of the
    appname. The callers (``session/ai_client.py`` and ``session/agent.py``) are
    on an async path anyway, so one ``await`` costs nothing extra; conversely,
    making this sync would mean either running blocking IO on the event loop or
    starting a background task queue, and the latter is a lifecycle this module
    cannot carry (see the module docstring: a mechanism is not a component).

    A failed recording **must never fail the business turn**: the exception is
    swallowed and downgraded to a single WARNING line. Only ``Exception`` is
    swallowed -- ``CancelledError`` / ``BaseException`` **still propagate**.
    The ``suppress(CancelledError)`` shape causes an anyio livelock that spins
    at 100% with zero log output: once the cancellation signal was
    swallowed, the caller's cancel scope never saw it delivered.
    """
    if not _enabled():
        # When disabled this has to be a cheap no-op: return here, so not a
        # single byte of the payload gets serialised.
        return
    now = _dt.datetime.now().astimezone()
    payload: dict[str, object] = {
        "ts": now.isoformat(),
        "event": event,
        # ``ts`` carries the timezone offset: when a container's TZ is
        # misconfigured the offset makes it visible, instead of producing a
        # batch of records that quietly shifted by several hours (a container's
        # timezone rests entirely on its ``TZ`` setting). The sink
        # takes the day name from this ``ts`` rather than calling ``today()``
        # again.
        **fields,
    }
    try:
        await _sink(payload)
    except Exception as exc:
        logger.warning(f"metrics record dropped: event={event!r} err={exc!r}")
