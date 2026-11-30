"""Gate the boundaries between the kernel, the agent packs and the product surfaces.

Rules:

1. ``kernel-literal``: ``src/psi_agent`` outside product-surface subtrees has no
   product-name literals (``LITERAL_PATTERN``), comments included.
2. ``agents-private-import``: ``agents/`` does not import ``psi_agent._*`` or
   ``psi_agent.session._*``.
3. ``cross-tree-import``: agent trees do not import each other.

Known violations live in ``scripts/repo_boundaries_allowlist.txt``, keyed by (file,
rule) without line numbers. They warn; anything else fails, and so does an allowlist
entry that no longer matches.

Usage::

    python scripts/check_repo_boundaries.py            # check (CI)
    python scripts/check_repo_boundaries.py --baseline # rewrite the allowlist with all current violations
    python scripts/check_repo_boundaries.py --prune    # delete entries that no longer violate
"""

# ruff: noqa: T201  This is a command-line script; stdout is its output channel.

from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ALLOWLIST = REPO_ROOT / "scripts" / "repo_boundaries_allowlist.txt"

KERNEL_ROOT = "src/psi_agent"
AGENTS_ROOT = "agents"
AGENT_PACKS = ("desktop",)

# Product-surface subtrees: these directories **are** the product surface
# itself, so a product name appearing here is correct, not a violation. The test
# is a prefix match (posix, relative to the repository root).
# The rest of gateway/ is kernel skeleton and is scanned.
PRODUCT_LINE_PREFIXES = (f"{KERNEL_ROOT}/gateway/desktop/",)

# Text source files only. Matching a byte sequence inside a binary (icon, font)
# is meaningless and would turn the gate's output into mojibake.
KERNEL_SUFFIXES = (".py", ".md", ".json", ".yaml", ".yml", ".txt", ".toml", ".css", ".html", ".js", ".ts")

# Substring match, no word boundary: a product name embedded in an identifier
# (``HAITUN_LANG``) is exactly what rule 1 is meant to catch, and ``\b`` would
# miss it.
LITERAL_PATTERN = re.compile(r"haitun|spa-v2|海豚", re.IGNORECASE)

KERNEL_LITERAL = "kernel-literal"
AGENTS_PRIVATE_IMPORT = "agents-private-import"
CROSS_TREE_IMPORT = "cross-tree-import"
RULES = (KERNEL_LITERAL, AGENTS_PRIVATE_IMPORT, CROSS_TREE_IMPORT)


class Violation:
    """One hit. ``path`` + ``rule`` is its identity in the allowlist; ``detail`` only goes to the log."""

    def __init__(self, path: str, rule: str, detail: str) -> None:
        self.path = path
        self.rule = rule
        self.detail = detail

    @property
    def key(self) -> tuple[str, str]:
        return (self.path, self.rule)


def _force_utf8_output() -> None:
    """Switch stdout/stderr to UTF-8.

    The scanned content is not ASCII-only: ``LITERAL_PATTERN`` matches Chinese
    product names, and the matched text goes into ``detail``, which is printed.
    On windows-latest stdout is cp1252, so printing a non-cp1252 match raises
    UnicodeEncodeError and exits 1 -- the gate would fail the job before it ever
    finished checking. Same treatment as
    ``check_pyinstaller_workspace_imports.py``. Fixed in the script rather than
    by adding ``PYTHONIOENCODING`` to the workflow, because a run by hand in a
    Windows console hits the same encoding.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def _rel(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def _is_product_line(rel: str) -> bool:
    return rel.startswith(PRODUCT_LINE_PREFIXES)


def _read_text(path: Path) -> str | None:
    """Read text, returning None instead of raising when it cannot be read.

    Using ``pathlib`` rather than ``anyio.Path`` is deliberate: this script is a
    synchronous CLI with no async context, and the rule against blocking IO
    applies to async code. The existing scripts under scripts/ (the three
    ``check_*`` ones) use ``pathlib`` as well, so this follows them.

    The handler is ``except OSError`` rather than
    ``except (UnicodeDecodeError, OSError)``: ``UnicodeDecodeError`` is a
    subclass of ``ValueError``, not of ``OSError``, so decode failures are
    absorbed by ``errors="replace"`` instead of by the handler -- a binary file
    gets replacement characters rather than an exception, which has no side
    effect on this gate (a literal that does not match simply does not match).

    """
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _scan_kernel_literals() -> list[Violation]:
    """Rule 1: product-name literals in the kernel tree.

    Reports one hit per **file**, with the first few line numbers in detail.
    """
    found: list[Violation] = []
    kernel = REPO_ROOT / KERNEL_ROOT
    for path in sorted(kernel.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in KERNEL_SUFFIXES:
            continue
        rel = _rel(path)
        if _is_product_line(rel):
            continue
        text = _read_text(path)
        if text is None:
            continue
        lines = [
            f"{num}:{match.group(0)}"
            for num, line in enumerate(text.splitlines(), start=1)
            if (match := LITERAL_PATTERN.search(line))
        ]
        if lines:
            shown = ", ".join(lines[:3])
            more = f" ({len(lines)} lines total)" if len(lines) > 3 else ""
            found.append(Violation(rel, KERNEL_LITERAL, f"{shown}{more}"))
    return found


def _imported_modules(path: Path) -> list[tuple[int, str]]:
    """Every absolutely-imported module name in ``path``, with line numbers.

    Uses ``ast.walk`` rather than a line regex: many imports in this repository
    are tucked inside ``if TYPE_CHECKING:`` blocks and function bodies (lazily
    importing kernel modules is a common pattern here). Scanning only the module
    top level would miss them, and a lazy reach-through is still a reach-through.
    Relative imports (``level > 0``) are skipped: those are sibling modules
    within the pack and do not cross a boundary.
    """
    text = _read_text(path)
    if text is None:
        return []
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError:
        return []
    mods: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                mods.append((node.lineno, node.module))
        elif isinstance(node, ast.Import):
            mods.extend((node.lineno, alias.name) for alias in node.names)
    return mods


def _is_private_kernel_module(module: str) -> bool:
    """``psi_agent._x`` top-level private, or the ``psi_agent.session._x`` private submodules.

    Only these two shapes count, matching rule 2's literal wording. Private
    modules in other subpackages, such as ``psi_agent.channel._core``, are
    **outside this rule** -- not because they are clean, but because the rule
    has to be auditable: widening the scan requires changing the rule
    documentation first, so the gate is never quietly stricter than its docs.
    """
    top_level_private = re.fullmatch(r"psi_agent\._\w+(\..*)?", module)
    session_private = re.fullmatch(r"psi_agent\.session\._\w+(\..*)?", module)
    return bool(top_level_private or session_private)


def _scan_agents_private_imports() -> list[Violation]:
    """Rule 2: agents/ reaching through into private kernel modules."""
    found: list[Violation] = []
    for path in sorted((REPO_ROOT / AGENTS_ROOT).rglob("*.py")):
        hits = [f"{lineno}:{mod}" for lineno, mod in _imported_modules(path) if _is_private_kernel_module(mod)]
        if hits:
            shown = ", ".join(sorted(set(hits))[:3])
            more = f" ({len(hits)} occurrences total)" if len(hits) > 3 else ""
            found.append(Violation(_rel(path), AGENTS_PRIVATE_IMPORT, f"{shown}{more}"))
    return found


def _scan_cross_tree_imports() -> list[Violation]:
    """Rule 3: imports between agent trees, checked in both directions.

    All three shapes count: a bare top-level name such as ``import <pack>...``
    (both trees are on sys.path, so a bare name resolves to the other one),
    ``agents.<pack>.x``, and anything with ``.<pack>.`` as an intermediate
    segment. Mentioning another pack in a comment or docstring does **not**
    count -- rule 3 judges imports, not mentions.
    """
    found: list[Violation] = []
    for pack in AGENT_PACKS:
        others = [p for p in AGENT_PACKS if p != pack]
        for path in sorted((REPO_ROOT / AGENTS_ROOT / pack).rglob("*.py")):
            hits = [
                f"{lineno}:{mod}"
                for lineno, mod in _imported_modules(path)
                for other in others
                if mod.split(".")[0] == other or mod.startswith(f"{AGENTS_ROOT}.{other}") or f".{other}." in mod
            ]
            if hits:
                found.append(Violation(_rel(path), CROSS_TREE_IMPORT, ", ".join(sorted(set(hits))[:3])))
    return found


def scan_all() -> list[Violation]:
    return _scan_kernel_literals() + _scan_agents_private_imports() + _scan_cross_tree_imports()


def _load_allowlist() -> tuple[set[tuple[str, str]], list[str]]:
    """Read the allowlist. Returns (set of allowed keys, malformed lines).

    One ``relative/path:violation-type`` per line; lines starting with ``#`` and
    blank lines are comments. Partitioning from the right: on a Windows
    development machine the path itself contains no ``:`` (the list stores posix
    relative paths), but splitting from the right is more robust anyway.
    """
    if not ALLOWLIST.exists():
        return set(), []
    keys: set[tuple[str, str]] = set()
    bad: list[str] = []
    for raw in ALLOWLIST.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        path, _, rule = line.rpartition(":")
        if not path or rule not in RULES:
            bad.append(raw)
            continue
        keys.add((path, rule))
    return keys, bad


def _write_allowlist(keys: set[tuple[str, str]], *, counts: dict[str, int]) -> None:
    header = [
        "# Allowlist for the repository boundary gate -- the baseline of pre-existing violations.",
        "#",
        "# Format: posix path relative to the repository root:violation type. Three types:",
        f"#   {KERNEL_LITERAL}         a product-name literal in the kernel tree",
        f"#   {AGENTS_PRIVATE_IMPORT}  agents/ imports a private kernel module",
        f"#   {CROSS_TREE_IMPORT}      an import between two agent trees",
        "#",
        "# Hits inside this list only warn; hits outside it fail the build.",
        "# **This file should only ever get shorter.** After cleaning up a file's",
        "# violation, delete the corresponding line -- leaving a stale entry makes the",
        '# gate report an error, because the "pre-existing count is a number that',
        '# shrinks" design depends on the list staying in sync with reality.',
        "# `--prune` deletes stale entries automatically.",
        "#",
        "# For the rules, see the module docstring of scripts/check_repo_boundaries.py",
        "# Generate/refresh: python scripts/check_repo_boundaries.py --baseline",
        "#",
        "# Baseline when established: " + ", ".join(f"{rule}={counts.get(rule, 0)}" for rule in RULES),
        "",
    ]
    body = [f"{path}:{rule}" for path, rule in sorted(keys)]
    ALLOWLIST.write_text("\n".join(header + body) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    _force_utf8_output()
    parser = argparse.ArgumentParser(
        description="Repository boundary gate: three rules plus an allowlist of pre-existing violations"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--baseline",
        action="store_true",
        help="write all current violations into the allowlist (establish a baseline)",
    )
    mode.add_argument("--prune", action="store_true", help="only delete stale entries that no longer violate")
    args = parser.parse_args(argv)

    violations = scan_all()
    by_rule: dict[str, list[Violation]] = {rule: [] for rule in RULES}
    for violation in violations:
        by_rule[violation.rule].append(violation)
    counts = {rule: len(items) for rule, items in by_rule.items()}

    if args.baseline:
        _write_allowlist({v.key for v in violations}, counts=counts)
        print(f"Wrote {len(violations)} pre-existing violations into {_rel(ALLOWLIST)}:")
        for rule in RULES:
            print(f"  {rule}: {counts[rule]}")
        print(
            "\nBaseline established. The gate should now be green: every pre-existing "
            "violation is in the list and only warns."
        )
        return 0

    allowed, bad_lines = _load_allowlist()
    current = {v.key for v in violations}

    if args.prune:
        stale = allowed - current
        _write_allowlist(allowed & current, counts=counts)
        print(f"Deleted {len(stale)} stale entries; {len(allowed & current)} remain in the list.")
        for path, rule in sorted(stale):
            print(f"  - {path}:{rule}")
        return 0

    print(f"Found {len(violations)} violations (" + ", ".join(f"{r}={counts[r]}" for r in RULES) + ")")
    print(f"The allowlist {_rel(ALLOWLIST)} has {len(allowed)} entries.\n")

    failures = 0
    for rule in RULES:
        items = by_rule[rule]
        fresh = [v for v in items if v.key not in allowed]
        known = len(items) - len(fresh)
        print(f"--- {rule}: {len(items)} hits, {known} in the allowlist, {len(fresh)} new ---")
        for violation in sorted(items, key=lambda v: v.path):
            if violation.key in allowed:
                print(f"::warning file={violation.path}::[pre-existing/{rule}] {violation.detail}")
            else:
                print(f"::error file={violation.path}::[new/{rule}] {violation.detail}")
                failures += 1

    for raw in bad_lines:
        print(f"::error::unparsable line in the allowlist (the type must be one of {'/'.join(RULES)}): {raw!r}")
        failures += 1

    stale = sorted(allowed - current)
    for path, rule in stale:
        print(f"::error file={path}::this allowlist entry no longer violates; please delete it from the list ({rule})")
        failures += 1
    if stale:
        print(
            f"\n{len(stale)} stale entries. Run "
            "`python scripts/check_repo_boundaries.py --prune` to delete them automatically."
        )

    if failures:
        print(
            f"\n{failures} failures. Do not add new violations to the allowlist -- it is a baseline of "
            "pre-existing violations and should only get shorter. If an exception is genuinely "
            "necessary, explain why in the PR and get explicit reviewer agreement."
        )
        return 1

    print("\nGate passed: no new violations outside the allowlist, and no stale entries in it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
