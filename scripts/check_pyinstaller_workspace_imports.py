"""Check that the PyInstaller flags cover every kernel module the agent packs' ``system.py`` imports.

``agents/*/systems/system.py`` is exec'd by path, so its imports are not in
PyInstaller's static graph. A missing module makes ``system.py`` fail to load and
``system_after_turn`` silently fall back to a no-op. The flags must cover each module
wholesale (``--collect-submodules psi_agent``) or one by one (``--hidden-import``).

Usage::

    python scripts/check_pyinstaller_workspace_imports.py
"""

# ruff: noqa: T201  This is a CLI script; stdout is its output channel.

from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "pyinstaller.yml"
SYSTEM_GLOB = "agents/*/systems/system.py"
ROOT_PACKAGE = "psi_agent"


def _imported_kernel_modules(path: Path) -> set[str]:
    """Every ``psi_agent.*`` module name ``path`` imports, at any nesting depth.

    ``ast.walk`` rather than a line regex on purpose: the real file has these
    imports at module level, inside ``if TYPE_CHECKING:``, and inside function
    bodies (the guarded ``runtime_context`` ones). A module imported lazily still
    has to be in the bundle -- it fails at call time instead of load time, which
    is strictly harder to notice.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            # level > 0 is a relative import -- a sibling workspace module
            # (prompt_sections), not a kernel one.
            if node.level == 0 and node.module and _is_kernel(node.module):
                found.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if _is_kernel(alias.name):
                    found.add(alias.name)
    return found


def _is_kernel(module: str) -> bool:
    return module == ROOT_PACKAGE or module.startswith(f"{ROOT_PACKAGE}.")


def _force_utf8_output() -> None:
    """Switch stdout/stderr to UTF-8, so a non-encodable character cannot fail the check itself.

    On a Windows runner stdout is cp1252; printing a non-cp1252 character would
    raise UnicodeEncodeError and fail the check even when coverage is complete,
    making it "always red on Windows".

    Fixed in the script rather than by adding `PYTHONIOENCODING` to the workflow: a
    check should not depend on its caller's environment to avoid crashing, and a
    run by hand in cmd.exe hits the same encoding.

    `reconfigure` may be absent when the stream has been replaced by something other
    than a `TextIOWrapper` (some capture implementations), so probe before calling; if
    it is not there, leave the stream alone rather than breaking the main path for the
    sake of logging.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def _workflow_flags() -> str:
    """The workflow text, with YAML folding collapsed to single spaces.

    ``PYINSTALLER_COMMON_FLAGS`` is a ``>-`` folded block, so each flag sits on
    its own line in the file but is one space-separated string at runtime. Match
    against the joined form or every multi-token flag looks absent.
    """
    return re.sub(r"\s+", " ", WORKFLOW.read_text(encoding="utf-8"))


def _covered_wholesale(flags: str) -> bool:
    return f"--collect-submodules {ROOT_PACKAGE} " in f"{flags} "


def _hidden_imports(flags: str) -> set[str]:
    return set(re.findall(r"--hidden-import (psi_agent[\w.]*)", flags))


def main(argv: list[str] | None = None) -> int:
    _force_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)

    systems = sorted(REPO_ROOT.glob(SYSTEM_GLOB))
    if not systems:
        print(f"::error::no {SYSTEM_GLOB} found at all; the check itself is void")
        return 1

    required: dict[str, list[str]] = {}
    for path in systems:
        rel = path.relative_to(REPO_ROOT).as_posix()
        for module in _imported_kernel_modules(path):
            required.setdefault(module, []).append(rel)
    if not required:
        print(
            f"::error::not one {ROOT_PACKAGE} import was found across {len(systems)} "
            f"system.py file(s); the check itself is void"
        )
        return 1

    flags = _workflow_flags()
    print(f"scanned {len(systems)} system.py file(s); {len(required)} kernel module(s) imported:")
    for module in sorted(required):
        print(f"  {module}  <- {', '.join(sorted(required[module]))}")

    if _covered_wholesale(flags):
        # The "→" is deliberate: test_survives_cp1252_stdout asserts on this line to
        # prove stdout was switched to UTF-8. The character has to be outside cp1252,
        # not merely non-ASCII -- cp1252 covers an em-dash, accented letters and the
        # like, so those encode fine and would leave the test green with the switch
        # removed. U+2192 has no cp1252 mapping, which is the codec the test pins. Keep it.
        print(
            f"\n--collect-submodules {ROOT_PACKAGE} is in the flags → the whole package is "
            f"collected, so all {len(required)} module(s) are covered."
        )
        return 0

    hidden = _hidden_imports(flags)
    missing = sorted(module for module in required if module not in hidden)
    print(
        f"\nno --collect-submodules {ROOT_PACKAGE}, so checking entry by entry against "
        f"--hidden-import: {len(hidden)} present in the flags, {len(missing)} missing."
    )
    if not missing:
        print(
            "Entry-by-entry coverage is complete. Note this is a stopgap: every new import "
            "has to be mirrored into that file by hand."
        )
        return 0
    for module in missing:
        print(
            f"::error::{module} is imported by {', '.join(sorted(required[module]))}, "
            f"but pyinstaller.yml has no matching entry"
        )
    print(
        f"\n{len(missing)} module(s) are absent from the packaging flags. After installation "
        f"system.py raises ModuleNotFoundError and system_after_turn silently degrades to a "
        f"no-op. Fix: add --collect-submodules {ROOT_PACKAGE} to PYINSTALLER_COMMON_FLAGS "
        f"(preferred -- covers everything at once), or add the missing --hidden-import entries."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
