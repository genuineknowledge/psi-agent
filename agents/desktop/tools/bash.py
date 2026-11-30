"""Bash tool for executing shell commands."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import _delivery_paths
import _proc_run
import _record_send
import _runtime_paths as _paths


def _find_bash() -> str | None:
    if os.name == "nt":
        candidates: list[Path] = []
        git = shutil.which("git")
        if git:
            git_root = Path(git).resolve().parents[1]
            candidates.extend([git_root / "bin" / "bash.exe", git_root / "usr" / "bin" / "bash.exe"])
        candidates.extend(
            [
                Path("C:/Program Files/Git/bin/bash.exe"),
                Path("C:/Program Files/Git/usr/bin/bash.exe"),
                Path("D:/Program Files/Git/bin/bash.exe"),
                Path("D:/Program Files/Git/usr/bin/bash.exe"),
            ]
        )
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)

    return shutil.which("bash")


async def bash(command: str, timeout_seconds: int = 30) -> str:
    """Execute a shell command and return its output.

    On timeout the tool tries to stop the command and returns whatever it printed
    before the limit, after a line stating the limit that was hit. On POSIX it
    signals the command's whole process group (SIGTERM, then SIGKILL); on Windows
    it can only terminate the direct child process, not anything that child
    started. The result carries a ``[Warning]`` line when the direct child
    survived. A missing warning does not confirm that descendants stopped: on
    Windows they are not signalled at all, and on POSIX one that left the process
    group is not either. Read the partial output to see where it stalled before
    retrying with a larger ``timeout_seconds``.

    Args:
        command: The shell command to execute.
        timeout_seconds: Maximum seconds to wait for the command to complete; on
            timeout termination is attempted and the partial output is returned.

    Returns:
        Combined stdout and stderr output, with exit code appended on failure. On
        timeout: a ``[Error] Command timed out`` line (plus a ``[Warning]`` line if
        the direct child survived termination), then the output produced before
        the timeout, or a note that there was none.
    """
    recorded = _record_send.recorded_outbound_send(command, tool="bash")
    if recorded is not None:
        return recorded
    # Evaluation: an allowed command is one plain program with plain arguments. It is executed as that argv,
    # directly, never through ``bash -lc``: a glob, a file named like an option, or an expansion cannot change
    # what runs. Outside the evaluation ``allowed_argv`` is ``None`` and the shell is used as before.
    argv = _record_send.allowed_argv(command)
    if argv is not None:
        program = shutil.which(argv[0])
        if program is None:
            return f"[Error] {argv[0]}: command not found"
        argv = [program, *argv[1:]]
    bash = _find_bash()
    if argv is None and not bash:
        return (
            "[Error] bash executable was not found on PATH. Install Git Bash, WSL, or bash before using this directory."
        )

    # Force UTF-8 for any Python (and most CLIs) spawned by the command. On Windows
    # the child would otherwise default to the system codepage (GBK/cp936), so any
    # non-ASCII stdout comes back as mojibake once we decode it as UTF-8 below. On
    # Linux/macOS the locale is already UTF-8, so this is a harmless no-op.
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    env = dict(_delivery_paths.offline_child_env(env) or env)
    cwd = _paths.workspace_dir()

    result = await _proc_run.run_capturing(
        argv if argv is not None else [bash or "bash", "-lc", command],
        timeout_seconds=timeout_seconds,
        env=env,
        cwd=cwd,
    )
    combined = (result.stdout + result.stderr).rstrip()

    if result.timed_out:
        # Report the partial output rather than dropping it: a bare "timed out"
        # tells the agent nothing about where the command stalled, and the only
        # thing it can do with that is retry at a higher limit, again and again.
        head = f"[Error] Command timed out after {timeout_seconds}s: {command}"
        if result.orphaned:
            head += "\n[Warning] The process survived termination and may still be running."
        if not combined:
            return f"{head}\n(no output was produced before the timeout)"
        return f"{head}\n--- output produced before the timeout ---\n{combined}"

    if result.returncode != 0:
        combined += f"\n[Exit code: {result.returncode}]"
        return combined.lstrip("\n")

    # Succeeding silently and producing nothing are different outcomes; the old
    # shared "(no output)" made the agent re-run commands to tell them apart.
    return combined or "(exit code 0, no output)"
