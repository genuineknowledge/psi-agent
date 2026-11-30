"""Which agent trees are installed, decided by the filesystem rather than hard-coded.

Criteria that are true per tree (each tree needs its own ``UNWIRED`` marker, six resolvable
hooks, a live MCP injection) must not hard-code tree names: if a named tree is absent
they fail with ``FileNotFoundError: agents/<tree>/systems/system.py`` when that tree is
absent. Parametrizing over the installed trees keeps every criterion and runs only what exists.

``require`` guards against an empty parametrization: if ``agents/`` disappeared,
``installed_trees()`` would return ``()`` and pytest would run zero cases and stay green.
Callers use ``require()``, which fails when no tree is installed.
"""

from __future__ import annotations

from pathlib import Path

#: Repo root: the parent of this ``tests/`` directory.
REPO_ROOT = Path(__file__).resolve().parents[1]

AGENTS_ROOT = REPO_ROOT / "agents"


def installed_trees() -> tuple[str, ...]:
    """Names of agent trees that ship ``systems/system.py``, sorted.

    The test is whether ``system.py`` exists, not the directory: ``agents/`` also holds
    example workspaces and vendored toolchains that are not trees.
    """
    if not AGENTS_ROOT.is_dir():
        return ()
    return tuple(
        sorted(
            path.name for path in AGENTS_ROOT.iterdir() if path.is_dir() and (path / "systems" / "system.py").is_file()
        )
    )


def require(*, minimum: int = 1) -> tuple[str, ...]:
    """``installed_trees()``, but fail when fewer than *minimum* trees are installed.

    An empty parametrization makes pytest report "no tests ran" instead of a failure,
    which would be a false green for "the criterion still exists".
    """
    trees = installed_trees()
    assert len(trees) >= minimum, (
        f"在 {AGENTS_ROOT} 下找不到足够的 agent 树 (要求 >= {minimum}, 实得 {list(trees)}); "
        "判据的被测对象没了, 这不是「跳过」而是失败"
    )
    return trees
