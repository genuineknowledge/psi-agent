"""Gate: ``contextlib.suppress(CancelledError)`` is banned across the whole repo.

Failure shape: a session locked for a long time. The last link is the ``suppress(asyncio.CancelledError)`` in
``forget_and_wait``: a flow cancels the task it is **running in**, and the suppress erases the fact that
cancellation was requested, leaving a task that was cancelled yet alive. The outer anyio task group's
``__aexit__`` then retries delivering the cancel through ``loop.call_soon`` forever: the loop spins at 100%,
``turn_lock`` is never released, and nothing is logged. The suppress is a necessary condition, not the cause;
without it the cancel would propagate and nothing would hang.

So the gate blocks the shape, not one site. It does not decide whether the awaited thing is the current task's
own; that cannot be decided statically and is easy to misjudge in review.

The scan uses ``ast`` rather than regex, for three reasons:

1. Regex misses aliases: ``import contextlib as c``, ``from contextlib import suppress`` and
   ``from asyncio import CancelledError`` never spell ``suppress(asyncio.CancelledError)``.
2. Regex misses split construction: an exception tuple assigned to a constant and expanded as
   ``suppress(*_EXC)`` is never adjacent text.
3. Regex flags prose: comments and docstrings (including this file) discuss the shape. ``ast`` only sees real
   Call nodes, so the dangerous shapes can be written here as string samples.

The allowlist is keyed by file + shape + count, not whole files: a file-wide exemption would let a new site in
that file pass, and the known existing sites are under ``tests/``. The count is in the key so a second identical
site in the same file turns the gate red.
"""

from __future__ import annotations

import ast
import subprocess
from collections import Counter
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]

# not application code and not this gate's concern: dependency directories and build artifacts.
_SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "dist",
        "build",
        ".eggs",
    }
)

# In a git checkout the scan lists files with ``git ls-files --cached --others --exclude-standard``: tracked
# files plus untracked ones no ignore rule names, so a new, not-yet-added suppress is still caught while local
# copies of the repository kept under an ignored directory are not judged. Without git (an sdist or exported
# source tree) it walks the filesystem and skips only the directories above.

_SUPPRESS = "suppress"
_CANCELLED = "CancelledError"


@dataclass(frozen=True)
class _Hit:
    """One hit. ``shape`` is the call text restored by ``ast.unparse``, used to match the allowlist."""

    path: str
    lineno: int
    shape: str

    def __str__(self) -> str:
        return f"{self.path}:{self.lineno}  {self.shape}"


# Explicit allowlist: key is (repo-relative path, shape), value is (allowed count, reason).
#
# Line numbers are **not** in the key: nearby edits would force allowlist churn and push people to file-wide
# exemptions. Shape + count is enough; a different spelling or one more site turns the gate red.
_ALLOWED: dict[tuple[str, str], tuple[int, str]] = {
    (
        "tests/psi_agent/session/test_tool_taskgroup_livelock_guard.py",
        "contextlib.suppress(TimeoutError, asyncio.CancelledError)",
    ): (
        1,
        # The verbatim shape in forget_and_wait: ``me.cancel()``, then await oneself inside ``asyncio.timeout``,
        # swallowing both exceptions. The test must **construct** the livelock to exercise the detector in agent.py;
        # without the suppress there is no task that was cancelled yet alive, and the detector is never triggered.
        "判据需要复现该形状: 构造 task group 子任务里的自指取消, 验证活锁探测层能报出来",
    ),
    (
        "tests/psi_agent/session/test_tool_taskgroup_livelock_guard.py",
        "contextlib.suppress(asyncio.CancelledError)",
    ): (
        1,
        # Counterexample in the same file: this one cancels **another** task. Without it, a guard that cancels nothing
        # would still pass the positive test. This suppress is ordinary cross-task cancel cleanup, not self-targeting.
        "判据需要复现该形状: 反例里取消别人的任务并等它收尾, 证明守卫没退化成「永不取消」",
    ),
}


def _is_skipped(parts: tuple[str, ...]) -> bool:
    """Whether this repo-relative path lies under a dependency or build directory."""
    return any(part in _SKIP_DIRS for part in parts)


def _python_files() -> list[Path]:
    try:
        proc = subprocess.run(
            ["git", "-c", "core.quotepath=off", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=_REPO_ROOT,
            capture_output=True,
            check=False,
        )
    except OSError:
        proc = None
    if proc is not None and proc.returncode == 0 and proc.stdout:
        names = {p for p in proc.stdout.decode("utf-8", errors="surrogateescape").split("\0") if p.endswith(".py")}
        return [_REPO_ROOT / p for p in sorted(names) if (_REPO_ROOT / p).is_file()]
    return [p for p in sorted(_REPO_ROOT.rglob("*.py")) if not _is_skipped(p.relative_to(_REPO_ROOT).parts)]


def _mentions_cancelled_error(node: ast.expr) -> bool:
    """Whether ``CancelledError`` appears in this argument.

    Walks the whole subtree because the argument may be ``asyncio.CancelledError``, a bare ``CancelledError``,
    a ``(TimeoutError, CancelledError)`` tuple, or a ``*_EXC`` expansion. Matches by name without resolving
    aliases: anything named ``CancelledError`` being suppressed is the shape this gate blocks, wherever it
    comes from.
    """
    return any(
        (isinstance(sub, ast.Name) and sub.id == _CANCELLED)
        or (isinstance(sub, ast.Attribute) and sub.attr == _CANCELLED)
        for sub in ast.walk(node)
    )


def _suppress_names(tree: ast.Module) -> frozenset[str]:
    """Which names in this module refer to ``contextlib.suppress``.

    Always includes ``suppress`` itself (bare calls, ``contextlib.suppress`` and ``c.suppress`` all end in it),
    plus ``quiet`` from ``from contextlib import suppress as quiet``; matching only the literal name would be
    bypassed by a rename.
    """
    names = {_SUPPRESS}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "contextlib":
            names.update(alias.asname for alias in node.names if alias.name == _SUPPRESS and alias.asname)
    return frozenset(names)


def _named_bindings(tree: ast.Module) -> dict[str, list[ast.expr]]:
    """Table of ``NAME = <expr>`` assignments, used to expand split constructions like ``suppress(*_EXC)``.

    An exception tuple assigned to a constant and ``*``-expanded elsewhere is invisible to regex. A name may be
    assigned several times, so the value is a list: ``CancelledError`` in any assignment counts as a hit,
    preferring a false alarm to a blind spot.
    """
    bindings: dict[str, list[ast.expr]] = {}
    for node in ast.walk(tree):
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        else:
            continue
        value = node.value
        if value is None:
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                bindings.setdefault(target.id, []).append(value)
    return bindings


def _scan(source: str, rel_path: str) -> list[_Hit]:
    """Find every ``suppress(... CancelledError ...)`` call in ``source``.

    Matches ``suppress`` by the callee's last name: ``contextlib.suppress(...)``, ``c.suppress(...)`` and bare
    ``suppress(...)`` are all one ``ast.Call`` with the name in ``Attribute.attr`` or ``Name.id``; renamed
    imports are added by ``_suppress_names``. It does not verify the callee comes from ``contextlib``: a home-made
    ``suppress`` that swallows ``CancelledError`` is just as much the shape this gate blocks.
    """
    tree = ast.parse(source)
    callable_names = _suppress_names(tree)
    bindings = _named_bindings(tree)

    def mentions(arg: ast.expr) -> bool:
        if _mentions_cancelled_error(arg):
            return True
        # ``*_EXC`` / bare ``_EXC``: follow the assignment one level. One level is enough; deeper indirection has never
        # appeared in this repo, and each extra level adds false-positive risk.
        inner = arg.value if isinstance(arg, ast.Starred) else arg
        if isinstance(inner, ast.Name):
            return any(_mentions_cancelled_error(bound) for bound in bindings.get(inner.id, []))
        return False

    hits: list[_Hit] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute):
            called = func.attr
        elif isinstance(func, ast.Name):
            called = func.id
        else:
            continue
        if called not in callable_names:
            continue
        args: list[ast.expr] = [*node.args, *(kw.value for kw in node.keywords)]
        if any(mentions(arg) for arg in args):
            hits.append(_Hit(rel_path, node.lineno, ast.unparse(node)))
    return hits


@cache
def _scan_repo() -> tuple[_Hit, ...]:
    """Scan the whole repo. Cached: all three tests use the result, and parsing 900+ files is nearly all of this
    file's runtime.
    """
    hits: list[_Hit] = []
    for path in _python_files():
        rel = path.relative_to(_REPO_ROOT).as_posix()
        try:
            source = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:  # pragma: no cover - a non-utf-8 .py is exceptional
            pytest.fail(f"{rel} 读不出来, 闸门无法覆盖它: {exc}")
        try:
            hits.extend(_scan(source, rel))
        except SyntaxError as exc:  # pragma: no cover - broken syntax is lint's job
            pytest.fail(f"{rel} 解析失败, 闸门无法覆盖它: {exc}")
    return tuple(hits)


def test_the_repository_does_not_suppress_cancelled_error_outside_the_whitelist() -> None:
    """The gate itself: outside the allowlist, no ``suppress(CancelledError)`` anywhere in the repo."""
    hits = _scan_repo()
    counted = Counter((hit.path, hit.shape) for hit in hits)

    offenders = [hit for hit in hits if (hit.path, hit.shape) not in _ALLOWED]
    assert not offenders, (
        "新增了 suppress(CancelledError) —— 它把「取消已提出」从调用栈里抹掉, "
        "是会话被长时间锁死那种失败的必要条件。\n"
        + "\n".join(f"  {hit}" for hit in offenders)
        + "\n真的必须这么写(比如判据要复现该形状), 就把它加进本文件的 _ALLOWED 并写清理由。"
    )

    # The allowlist allows "this site", not "this shape anywhere": a second identical site in the same file must
    # turn red.
    for key, (allowed, reason) in _ALLOWED.items():
        actual = counted.get(key, 0)
        assert actual <= allowed, f"{key[0]} 里 `{key[1]}` 出现 {actual} 处, 白名单只放行 {allowed} 处({reason})。"


def test_the_whitelist_has_no_stale_entries() -> None:
    """Allowlist entries must still match real existing sites.

    If the site is removed but the entry stays, it becomes a blank permit: a new identical site in that file
    would pass silently. The allowlist records only counts that exist **now**.
    """
    counted = Counter((hit.path, hit.shape) for hit in _scan_repo())
    stale = {key: allowed for key, (allowed, _) in _ALLOWED.items() if counted.get(key, 0) < allowed}
    assert not stale, f"白名单条目已无对应存量, 请删掉(留着等于给未来发空白许可): {stale}"


def test_every_whitelist_entry_carries_a_reason() -> None:
    """Every allowlist entry needs a reason; without one the next person cannot tell whether it can be deleted."""
    for key, (_, reason) in _ALLOWED.items():
        assert reason.strip(), f"{key} 缺理由"
        assert "判据" in reason or "复现" in reason, f"{key} 的理由太空泛, 说不清为什么必须这么写: {reason!r}"


# Samples of the dangerous shapes. They are **strings**, so they do not match the scan itself; with ``ast``,
# prose and samples take no part in the verdict and no "skip tests/" exclusion is needed.
#
# The first four are alias spellings that never contain the text ``suppress(asyncio.CancelledError)``, so a
# regex copying the shape would miss all of them. The fifth is split construction.
_DANGEROUS_SAMPLES = {
    "contextlib 别名导入": "import contextlib as c\nwith c.suppress(CancelledError):\n    pass\n",
    "from contextlib import suppress": (
        "from asyncio import CancelledError\nfrom contextlib import suppress\n"
        "with suppress(CancelledError):\n    pass\n"
    ),
    "suppress 改名": "from contextlib import suppress as quiet\nwith quiet(CancelledError):\n    pass\n",
    "CancelledError 从 anyio 之类的别处来": (
        "import contextlib\nfrom asyncio.exceptions import CancelledError\n"
        "with contextlib.suppress(TimeoutError, CancelledError):\n    pass\n"
    ),
    "异常元组先赋给常量再展开": (
        "import asyncio\nimport contextlib\n_EXC = (TimeoutError, asyncio.CancelledError)\n"
        "with contextlib.suppress(*_EXC):\n    pass\n"
    ),
    "forget_and_wait 的原形状": (
        "import asyncio\nimport contextlib\nwith contextlib.suppress(asyncio.CancelledError):\n    await task\n"
    ),
}

_SAFE_SAMPLES = {
    "suppress 别的异常": "import contextlib\nwith contextlib.suppress(TimeoutError):\n    pass\n",
    "捕获 CancelledError 但重新抛出": ("import asyncio\ntry:\n    pass\nexcept asyncio.CancelledError:\n    raise\n"),
    "只在注释里提到": "# 这里刻意不 suppress(asyncio.CancelledError), 那是活锁的必要条件\npass\n",
    "只在 docstring 里提到": '"""原实现是 contextlib.suppress(asyncio.CancelledError)。"""\n',
    "字符串常量里提到": 'MSG = "never write contextlib.suppress(asyncio.CancelledError)"\n',
}


@pytest.mark.parametrize(
    "rel_path",
    [
        ".venv/Lib/site-packages/anyio/_backends/_asyncio.py",
        "src/psi_agent/gateway/desktop/spa-v2/node_modules/x/y.py",
        "build/lib/psi_agent/session/agent.py",
    ],
)
def test_dependency_and_build_directories_are_out_of_scope(rel_path: str) -> None:
    """Without git, the walk does not judge dependency or build output."""
    assert _is_skipped(tuple(rel_path.split("/")))


@pytest.mark.parametrize(
    "rel_path",
    [
        "src/psi_agent/session/agent.py",
        "tests/psi_agent/session/test_tool_taskgroup_livelock_guard.py",
        "scripts/coverage_report.py",
    ],
)
def test_the_repository_s_own_files_stay_in_scope(rel_path: str) -> None:
    """Counterexample: skipping must not carve out the repo's own code.

    Without this test, an implementation that skips everything would pass the one above.
    """
    assert not _is_skipped(tuple(rel_path.split("/")))


@pytest.mark.parametrize("label", sorted(_DANGEROUS_SAMPLES))
def test_the_scan_catches_every_dangerous_spelling(label: str) -> None:
    """Proof the gate has teeth: alias imports and split construction must both be found.

    These are the very reason for ``ast`` over regex. Without them, the main test would stay green if the scan
    degraded to regex or to recognizing only ``asyncio.CancelledError``.
    """
    hits = _scan(_DANGEROUS_SAMPLES[label], f"<sample:{label}>")
    assert hits, f"这种写法没被扫出来, 闸门有盲区: {_DANGEROUS_SAMPLES[label]!r}"


@pytest.mark.parametrize("label", sorted(_SAFE_SAMPLES))
def test_the_scan_does_not_flag_prose_or_unrelated_suppress(label: str) -> None:
    """Counterexample: mentions in comments, docstrings and strings are not sites.

    Several such mentions exist in the repo, discussing this very shape. Regex would flag all of them, and a gate
    that false-alarms daily ends up bypassed with a file-wide exemption.
    """
    hits = _scan(_SAFE_SAMPLES[label], f"<sample:{label}>")
    assert not hits, f"误报: {hits}"
