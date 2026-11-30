"""``psi-agent logs`` -- clear out the accumulated zero-byte targeted DEBUG log
files.

New processes no longer produce empty files (``_logging``'s file sink carries
``delay=True``, see the comments there), so this command only deals with the
batch that has **already piled up** -- hundreds of files can accumulate under
the AppData ``logs/`` directory, so many that ``ls`` becomes unusable.

Deliberately an explicit command rather than an automatic cleanup at startup:
when several processes share the log directory, another process may have just finished open() and
not yet written its first line, and at that moment its file is legitimately 0
bytes. Giving "start a process" the side effect of deleting someone else's file
buys an occasional lost log.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from rich.console import Console

from psi_agent._logging import debug_log_path, prune_empty_debug_logs


@dataclass
class Logs:
    """Delete zero-byte psi-debug-*.log files left by processes that never logged."""

    # The directory is decided by PSI_DEBUG_LOG_PATH / PSI_APPDATA (the same
    # derivation used when writing logs); there is deliberately no separate
    # --dir: once the two derivations diverge, the directory being cleaned may
    # not be the one being written to.
    dry_run: bool = False
    """Report the count without deleting anything."""

    async def run(self) -> None:
        # Deliberately does not call setup_logging: this is a one-shot
        # human-facing command and should not install a handler on stderr.
        # Output goes through rich (the repo conventions forbid print, see the
        # root AGENTS.md section on logging).
        console = Console()
        directory = os.path.dirname(debug_log_path()) or "."
        count = prune_empty_debug_logs(dry_run=self.dry_run)
        verb = "would remove" if self.dry_run else "removed"
        console.print(f"{verb} {count} empty log file(s) under {directory}")
