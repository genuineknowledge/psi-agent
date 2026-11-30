from __future__ import annotations

import glob
import os
import sys
from typing import TYPE_CHECKING

import platformdirs
from loguru import logger

if TYPE_CHECKING:
    # Stub-only in loguru: absent from the runtime module, so it must not be
    # imported unconditionally.
    from loguru import Record

from psi_agent._appname import appdata_dirname
from psi_agent._session_context import log_session_field

_handler_id: int | None = None
_file_handler_id: int | None = None

_DEBUG_MODULES_ENV = "PSI_DEBUG_MODULES"
_DEBUG_LOG_PATH_ENV = "PSI_DEBUG_LOG_PATH"
_APPDATA_ENV = "PSI_APPDATA"

_LOG_DIRNAME = "logs"
# One file per process, deliberately: the PID goes in the name. A container
# often runs several psi-agent processes (for example ``gateway`` and a channel
# side by side, and the two modules worth observing can live in different ones).
# Pointing them at one path loses lines: ``enqueue=True`` only serialises
# writers inside a single process, and after rotation the losers keep writing to
# a renamed inode. Lines were lost even with two processes and no rotation at all.
#
# The PID is interpolated by us, not by loguru: its file sink only substitutes
# ``{time}`` (see ``loguru._file_sink.FileSink._create_path``), so a literal
# ``{process}`` in the path raises ``KeyError`` on the first write.
_LOG_FILENAME_TEMPLATE = "psi-debug-{pid}.log"

# docker's json-file driver does not rotate by default, so the stderr
# sink must never carry DEBUG. The file sink rotates itself: 20 MB per file, 10
# files kept, gzipped — a 200 MB ceiling *per process*, since each process gets
# its own file (see ``_LOG_FILENAME_TEMPLATE``).
_ROTATION = "20 MB"
_RETENTION = 10
_COMPRESSION = "gz"

_SESSION_EXTRA_KEY = "psi_session"

# The file sink's level floor for **modules not listed in PSI_DEBUG_MODULES**. See
# the comment inside ``_setup_debug_file_sink``: ``False`` would turn them off
# entirely, so while targeted DEBUG tracing is on, not a single warning from any
# other module would reach the disk.
_UNLISTED_FLOOR = "WARNING"

# Session id column. Deliberately **inside the shared ``_FORMAT``**, i.e. it goes
# to stderr as well as the DEBUG file: a process can serve many Sessions on one
# stderr stream at INFO. Without this column a slow turn cannot be attributed to a
# session, and a latency probe has to discard every turn it cannot attribute. Keep
# it at INFO so it is present by default.
#
# ``{extra[...]}`` rather than a direct ContextVar read: loguru formats records on
# the sink's side — with ``enqueue=True`` that is a different *process*, where the
# ContextVar is unset. The patcher below snapshots the value at call time.
_FORMAT = (
    "<green>{time:HH:mm:ss.SSS}</green> | "
    "<level>{level: <8}</level> | "
    "<magenta>{extra[" + _SESSION_EXTRA_KEY + "]}</magenta> | "
    "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - "
    "<level>{message}</level>"
)


def _patch_session(record: Record) -> None:
    """Snapshot the current session id into ``record["extra"]``.

    Runs for every record via ``logger.configure(patcher=...)``, in the *calling*
    context — which is the only place the ContextVar is readable.

    Always writes the key, never conditionally: ``_FORMAT`` names
    ``extra[psi_session]`` unconditionally, and a missing key makes loguru raise
    inside the sink and swallow the line.
    """
    record["extra"][_SESSION_EXTRA_KEY] = log_session_field()


def install_session_patcher() -> None:
    """Make ``extra[psi_session]`` present on every record, from anywhere.

    Called at **import time** of this module (below) as well as from
    ``setup_logging``, and idempotent — ``logger.configure(patcher=...)`` replaces
    the core patcher rather than stacking.

    Import time is deliberate, despite being a side effect: ``_FORMAT`` names the
    key unconditionally, and if a record ever reaches a sink without it, loguru
    raises inside the sink and **drops the line**. Any module logging before its
    component got around to ``setup_logging`` would hit that. Binding it to the
    import of the module that owns ``_FORMAT`` means the key and its provider can
    never be installed separately.

    ``logger.patch`` (a *bound*-logger patcher) still composes on top of this one,
    so the tests that rewrite ``record["name"]`` keep working.
    """
    logger.configure(patcher=_patch_session)


def debug_modules() -> list[str]:
    """Module prefixes routed to the DEBUG file sink, from ``PSI_DEBUG_MODULES``.

    Comma- or semicolon-separated, e.g.
    ``psi_agent.ai.server,psi_agent.channel._core``. Empty when unset — and an
    empty list means the file sink is never installed at all.
    """
    raw = os.environ.get(_DEBUG_MODULES_ENV, "")
    out: list[str] = []
    for piece in raw.replace(";", ",").split(","):
        name = piece.strip()
        if name and name not in out:
            out.append(name)
    return out


def debug_log_path() -> str:
    """Where the DEBUG file sink writes.

    Priority: ``PSI_DEBUG_LOG_PATH`` (explicit file path) → ``PSI_APPDATA``
    ``/logs/psi-debug-<pid>.log`` → ``platformdirs`` user-data dir.

    The returned path always names one process: the derived forms end in the
    caller's PID, and an explicit ``PSI_DEBUG_LOG_PATH`` may contain a ``{pid}``
    placeholder, which is substituted here. Without it the override is used
    verbatim — fine for a single writer, lossy for several (see
    ``_LOG_FILENAME_TEMPLATE``).

    The explicit override exists because ``PSI_APPDATA`` may point inside the
    container layer, where a rotating log eats host disk. It also compensates
    for what this module cannot see: ``setup_logging()`` runs before — and
    synchronously, so it cannot await — ``_appdata.resolve_appdata_root()``,
    which means the ``--appdata`` CLI argument is invisible here. Only the env
    var is.
    """
    pid = os.getpid()
    explicit = os.environ.get(_DEBUG_LOG_PATH_ENV, "").strip()
    if explicit:
        # ``replace`` rather than ``format``: an operator-supplied path is not a
        # format string, and a stray brace in it must not raise.
        return explicit.replace("{pid}", str(pid))
    appdata = os.environ.get(_APPDATA_ENV, "").strip()
    root = appdata or platformdirs.user_data_dir(appname=appdata_dirname(), appauthor=False)
    return os.path.join(root, _LOG_DIRNAME, _LOG_FILENAME_TEMPLATE.format(pid=pid))


def setup_logging(*, verbose: bool = False) -> int:
    """Install the loguru stderr handler once and return its id.

    Deliberately one-shot: guarded by the module-global ``_handler_id``, the
    first call installs the handler and every subsequent call is a no-op that
    returns the existing id **without** re-applying ``verbose``. Whoever calls
    first wins the level. In ``psi-agent run`` (batch mode) ``Run.run()`` calls
    ``setup_logging(verbose=False)`` first, so batch mode pins **INFO** and each
    component's own ``verbose`` field is ignored. Running a component standalone lets its own
    ``verbose`` decide.

    Independently of ``verbose``, ``PSI_DEBUG_MODULES`` adds a **second** sink:
    a rotating file that takes DEBUG from the listed modules only. It is the
    supported way to observe raw upstream SSE without turning the whole process
    to DEBUG — the stderr level, and therefore ``docker logs`` volume, is
    untouched. Unset the variable and no file sink is created at all.
    """
    global _handler_id
    logger.enable("psi_agent")
    # Re-asserted here, not only at import: a caller that ran
    # ``logger.configure()`` for its own reasons would have replaced the patcher,
    # and ``_FORMAT`` cannot survive without it.
    install_session_patcher()
    if _handler_id is None:
        # Must precede the file sink: bare ``remove()`` drops *every* handler,
        # so installing the file sink first would silently delete it while
        # leaving its guard set — i.e. no DEBUG file for the process lifetime.
        logger.remove()
        level = "DEBUG" if verbose else "INFO"
        _handler_id = logger.add(sys.stderr, level=level, format=_FORMAT)
    _setup_debug_file_sink()
    return _handler_id


def _setup_debug_file_sink() -> int | None:
    """Install the rotating DEBUG file sink if ``PSI_DEBUG_MODULES`` is set.

    One-shot under its own guard, separate from ``_handler_id`` on purpose: the
    two sinks answer to different inputs (caller's ``verbose`` vs the process
    environment). Sharing a guard would let whichever component calls first
    decide whether the *file* sink exists.

    ``filter`` is loguru's native per-module level map, so the whitelist needs
    no matching logic of ours.
    """
    global _file_handler_id
    if _file_handler_id is not None:
        return _file_handler_id
    modules = debug_modules()
    if not modules:
        return None
    _file_handler_id = logger.add(
        debug_log_path(),
        level="DEBUG",
        format=_FORMAT,
        # The root rule ``""`` governs the **unlisted** modules. ``_UNLISTED_FLOOR``
        # rather than ``False`` is deliberate: ``False`` turns unlisted modules off
        # **entirely** (not just DEBUG), so this file contains not one word beyond
        # the whitelist. The cost: a module outside the whitelist leaves no trace
        # at all, so a question like "which session was adopted, is the workspace
        # right" is untraceable, and that is exactly what an investigation can
        # need. Records at WARNING and above are **warnings**: low in volume and
        # precisely what you want to see when something goes wrong. DEBUG/INFO are still collected per the whitelist, so
        # the volume-control semantics of ``PSI_DEBUG_MODULES`` are unchanged word
        # for word.
        filter={"": _UNLISTED_FLOOR, **dict.fromkeys(modules, "DEBUG")},
        rotation=_ROTATION,
        retention=_RETENTION,
        compression=_COMPRESSION,
        enqueue=True,
        encoding="utf-8",
        # ** Do not create a file for a process that writes not one line **: the
        # default ``delay=False`` makes ``logger.add`` open() the file there and
        # then. But ``PSI_DEBUG_MODULES`` is a whitelist, every psi-agent process in
        # the container installs this sink, and the vast majority of processes never
        # produce a single DEBUG record matching the whitelist in their whole life —
        # leaving one 0-byte file per PID. Hundreds of empty files pile up under the
        # logs directory, ``ls`` on it becomes unusable, and the few files that do
        # have content can no longer be found.
        #
        # ``delay=True`` defers the open() to the first record, treating the cause
        # (write nothing and it does not exist) rather than cleaning up afterwards.
        # To clear the existing ones see ``prune_empty_debug_logs``.
        delay=True,
    )
    return _file_handler_id


def prune_empty_debug_logs(*, dry_run: bool = False) -> int:
    """Delete the 0-byte ``psi-debug-*.log`` files in the log directory and return
    the count (with ``dry_run`` it only counts and deletes nothing).

    This only addresses the **existing backlog**: new processes are kept from
    producing empty files by ``delay=True`` (see above). Making it an explicit
    function rather than an automatic action inside ``setup_logging`` is deliberate —
    that would give "start a process" the side effect of deleting other processes'
    files, and in a multi-process container another process may have just finished
    open() without writing its first line yet, making it exactly 0 bytes.

    The criterion is ``st_size == 0``, not the modification time: a file with
    content is never touched. Compressed artifacts (``.log.gz``) are outside the
    match pattern, and an empty gz is itself a valid rotation result.

    Exceptions are all swallowed and counted as skipped: this is a cleanup action,
    and failing to get the lock (on Windows the file is held open by another
    process) must not take the caller down.
    """
    path = debug_log_path()
    directory = os.path.dirname(path) or "."
    matched = 0
    for candidate in glob.glob(os.path.join(directory, "psi-debug-*.log")):
        try:
            if os.path.getsize(candidate) != 0:
                continue
            matched += 1
            if not dry_run:
                os.remove(candidate)
        except OSError:
            continue
    return matched


# Import-time, for the reason spelled out in ``install_session_patcher``: the
# format string and the patcher that feeds it must not be installable separately.
install_session_patcher()
