"""Check that the paths and commands a contributor is told to use actually exist.

Reads both READMEs, the reference pages under docs/, CONTRIBUTING.md, every AGENTS.md
and the desktop pack README: Markdown links, backticks, prose and fenced commands.

A referenced path must be tracked (or listed in the sdist inventory), a generated path
in ``GENERATED``, marked ``(user-created)`` / ``(用户自建)`` on the same line or the
line above, or stated to be outside this repository (``EXTERNAL``).

Fenced ``python <file>.py`` scripts and ``pytest`` targets must exist, and
``psi-agent`` subcommands must appear in ``psi-agent --help`` (tyro exits 0 for an
unknown subcommand, so the exit status is not enough).

Usage::

    python scripts/check_doc_references.py          # report; exit 1 on any finding
"""

# ruff: noqa: T201  This is a command-line script; stdout is its output channel.

from __future__ import annotations

import functools
import os
import posixpath
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Set
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Run as a script, ``scripts/`` is already on sys.path; imported as a module it is
# not. Insert it either way so both entry paths find the shared helper.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _tracked_files import NoFilesFoundError  # noqa: E402  sys.path must be set up first
from _tracked_files import tracked_files as _list_files  # noqa: E402

# Generated paths: not tracked, produced by a build step. Prefix match.
GENERATED: dict[str, str] = {
    "src/psi_agent/gateway/desktop/spa-v2/dist/": "npm run build (in src/psi_agent/gateway/desktop/spa-v2)",
    "src/psi_agent/gateway/desktop/spa-v2/node_modules/": "npm ci (in src/psi_agent/gateway/desktop/spa-v2)",
    "src/psi_agent/gateway/desktop/spa-v2/.env.production.local": "scripts/gen_official_defaults.py",
    "src/psi_agent/_official_defaults.json": "scripts/gen_official_defaults.py",
    ".venv/": "uv sync",
    "dist/": "uv build",
}

# Half- or full-width brackets; full-width written as escapes (ruff RUF001).
USER_CREATED = re.compile("[(\uff08](?:user-created|用户自建)[)\uff09]", re.IGNORECASE)

# A line that itself says the target is not in this repository names an external
# boundary on purpose ("本仓没有 `tests/integration/test_gateway.py`"): the reader
# is told not to look for it. Stating the boundary is the intended fix, so it
# is not reported. The phrase has to be on the same line as the path.
EXTERNAL = re.compile(r"本仓没有|仓内没有|不在本仓|not in this repository", re.IGNORECASE)

# A path in prose stops at whitespace, quotes, brackets and CJK/ASCII punctuation.
# Trailing ``.`` / ``:`` are stripped afterwards so ``see foo.py.`` still resolves.
# Full-width comma, semicolon, colon and brackets are written as escapes (ruff RUF001).
_PATH_CHARS = "[^\\s`'\"()\\[\\]<>,;\uff0c。、\uff1b\uff1a\uff08\uff09「」《》|]"
_LINE_SUFFIX = re.compile(r"(?::\d+(?:[-,]\d+)*|#L\d+(?:-L?\d+)?)$")
_PLACEHOLDER = re.compile(r"[<>{}*?$]|\.\.\.|…")


@dataclass(frozen=True)
class Finding:
    doc: str
    line: int
    kind: str
    target: str

    def __str__(self) -> str:
        return f"{self.doc}:{self.line}: [{self.kind}] {self.target}"


class Inventory:
    """Tracked files and the directories that contain them."""

    def __init__(self, files: Iterable[str]) -> None:
        self.files = {f for f in files if f}
        self.dirs: set[str] = set()
        for f in self.files:
            parts = f.split("/")
            for i in range(1, len(parts)):
                self.dirs.add("/".join(parts[:i]))
        self.top = {f.split("/", 1)[0] for f in self.files if "/" in f}

    def exists(self, path: str) -> bool:
        path = path.rstrip("/")
        return path in self.files or path in self.dirs

    @classmethod
    def from_repo(cls, root: Path) -> Inventory:
        """Tracked files; outside a git checkout (an unpacked sdist), the inventory's files.

        The git-or-inventory decision lives in ``_tracked_files``, shared with the
        other two gates. Without either it raises ``NoFilesFoundError``: there is no
        walk over the disk, which would also see untracked local copies of the
        repository and test leftovers.
        """
        return cls(_list_files(root))


# The last two are not root entry points but carry contributor journeys (adapter
# test command, router evaluation link).
FIXED_ENTRY_DOCUMENTS = (
    "README.md",
    "README_en.md",
    "docs/reference.md",
    "docs/reference_en.md",
    "CONTRIBUTING.md",
    "agents/desktop/README.md",
    "agents/desktop/docs/haibao-integration.md",
    "src/psi_agent/router/README.md",
    "docs/examples.md",
    "docs/examples_en.md",
    "ARCHITECTURE.md",
    "SECURITY.md",
    "examples/a-all-hooks/README.md",
    "examples/a-simple-schedule/README.md",
    "examples/http-tool/README.md",
    "examples/python-api/README.md",
    "examples/mcp-server/README.md",
)


def entry_documents(inv: Inventory) -> list[str]:
    agents = sorted(f for f in inv.files if f == "AGENTS.md" or f.endswith("/AGENTS.md"))
    return [d for d in [*FIXED_ENTRY_DOCUMENTS, *agents] if d in inv.files]


def missing_entry_documents(inv: Inventory) -> list[str]:
    """Fixed entry documents that are no longer in the repository.

    ``entry_documents`` drops what it cannot find, so a renamed or deleted guide
    would silently stop being checked and the gate would stay green on a smaller
    and smaller set of documents. Renaming one is fine -- update the list.
    """
    return [d for d in FIXED_ENTRY_DOCUMENTS if d not in inv.files]


def _is_generated(path: str) -> bool:
    return any(path == g.rstrip("/") or path.startswith(g) for g in GENERATED)


def _clean(token: str) -> str:
    token = token.strip().rstrip(".:")
    token = _LINE_SUFFIX.sub("", token)
    return token.split("::", 1)[0]


def _resolve(token: str, doc: str, inv: Inventory, *, relative: bool) -> list[str]:
    """Candidate repo paths ``token`` may name; empty when it is not a repo path.

    ``relative=True`` (link destinations): resolved against the document's
    directory only, as Markdown does. Otherwise (backticks, prose) only tokens
    whose first segment is a top-level repository entry count as repo paths --
    ``session/AGENTS.md`` in the root guide is shorthand and bare file names
    are too ambiguous to check -- and they may be written from the repository
    root or from the document's own directory (the pack README says
    ``docs/haibao-integration.md`` for ``agents/desktop/docs/...``).
    """
    if not token or " " in token or _PLACEHOLDER.search(token):
        return []
    base = posixpath.dirname(doc)
    if relative:
        return [posixpath.normpath(posixpath.join(base, token))]
    token = token.removeprefix("./")
    if token.startswith("/") or "/" not in token:
        return []
    if token.split("/", 1)[0] not in inv.top and not _is_generated(token):
        return []
    out = [posixpath.normpath(token)]
    if base:
        out.append(posixpath.normpath(posixpath.join(base, token)))
    return out


_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def _fence_map(lines: list[str]) -> list[str]:
    """Per line: "" (prose), "fence" (an opening/closing fence line) or "body".

    Follows CommonMark: a block closes only on a fence of the same character, at
    least as long, with **no info string**. A ```` ```python ```` line therefore
    cannot close a block opened with ```` ``` ````; an unclosed fence would hide
    the rest of the document.
    """
    out: list[str] = []
    opener: str | None = None
    for line in lines:
        match = _FENCE.match(line)
        if opener is None:
            if match:
                opener = match.group(1)
                out.append("fence")
            else:
                out.append("")
            continue
        closes = (
            match is not None
            and match.group(1)[0] == opener[0]
            and len(match.group(1)) >= len(opener)
            and not match.group(2).strip()
        )
        if closes:
            opener = None
            out.append("fence")
        else:
            out.append("body")
    return out


def _path_findings(doc: str, lines: list[str], inv: Inventory) -> list[Finding]:
    found: list[Finding] = []
    top = "|".join(re.escape(t) for t in sorted(inv.top, key=len, reverse=True))
    prose = re.compile(rf"(?<![\w./-])((?:{top})/{_PATH_CHARS}+)")
    fences = _fence_map(lines)
    for num, line in enumerate(lines, start=1):
        if fences[num - 1]:
            continue
        marked = (
            bool(USER_CREATED.search(line))
            or (num > 1 and bool(USER_CREATED.search(lines[num - 2])))
            or bool(EXTERNAL.search(line))
        )
        candidates: list[tuple[str, bool]] = []
        for dest in re.findall(r"\]\(([^)\s]+)\)", line):
            if re.match(r"^[a-zA-Z][\w+.-]*:", dest) or dest.startswith("#"):
                continue
            # Keep a ``#L12`` anchor so the line-number check below can see it;
            # other anchors are headings and are dropped.
            path, _, anchor = dest.partition("#")
            candidates.append((dest if re.fullmatch(r"L\d+(?:-L?\d+)?", anchor) else path, True))
        for span in re.findall(r"`([^`]+)`", line):
            candidates.append((span, False))
        stripped = re.sub(r"`[^`]*`|\]\([^)]*\)", " ", line)
        candidates.extend((m, False) for m in prose.findall(stripped))
        for raw, relative in candidates:
            targets = _resolve(_clean(raw), doc, inv, relative=relative)
            if not targets:
                continue
            exists = any(inv.exists(t) or _is_generated(t) for t in targets)
            # A repository file cited by line number goes stale on the next edit
            # above that line. Cite the function, class or heading instead.
            if exists and _LINE_SUFFIX.search(raw.strip().rstrip(".")):
                found.append(Finding(doc, num, "line-number", raw.strip()))
                continue
            if marked or exists:
                continue
            found.append(Finding(doc, num, "missing", targets[0]))
    return found


def _fenced_commands(lines: list[str]) -> list[tuple[int, str]]:
    """Commands in fenced blocks, with backslash continuations joined."""
    out: list[tuple[int, str]] = []
    fences = _fence_map(lines)
    pending: tuple[int, str] | None = None
    for num, line in enumerate(lines, start=1):
        if fences[num - 1] != "body":
            pending = None
            continue
        text = line.split(" #", 1)[0].strip()
        if pending is not None:
            start, prefix = pending
            text = f"{prefix} {text}"
        else:
            start = num
        if text.endswith("\\"):
            pending = (start, text[:-1].rstrip())
            continue
        pending = None
        if text:
            out.append((start, text))
    return out


HelpFn = Callable[[tuple[str, ...]], Set[str]]


@functools.cache
def cli_choices(args: tuple[str, ...]) -> frozenset[str]:
    """Subcommand names ``psi-agent <args> --help`` offers (empty when it takes none).

    Cached: each call starts an interpreter that imports the whole CLI (about a
    second), and the documents repeat the same few prefixes.
    """
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "COLUMNS": "400", "NO_COLOR": "1"}
    proc = subprocess.run(
        [sys.executable, "-m", "psi_agent.cli", *args, "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        env=env,
        check=False,
    )
    usage = proc.stdout.decode("utf-8", errors="replace").split("\n", 1)[0]
    match = re.search(r"\{([\w,-]+)\}\s*$", usage)
    return frozenset(match.group(1).split(",")) if match else frozenset()


def _command_findings(doc: str, lines: list[str], inv: Inventory, help_fn: HelpFn) -> list[Finding]:
    found: list[Finding] = []
    for num, cmd in _fenced_commands(lines):
        words = cmd.split()
        while words and words[0] in {"$", ">", "PS>"}:
            words = words[1:]
        if words[:2] == ["uv", "run"]:
            words = words[2:]
        # ``python -m pytest`` / ``.venv/Scripts/python.exe -m pytest`` select tests the same way.
        if len(words) > 2 and re.search(r"python(?:3)?(?:\.exe)?$", words[0]) and words[1:3] == ["-m", "pytest"]:
            words = words[2:]
        if words:
            if words[0] in {"python", "python3"} and len(words) > 1 and words[1].endswith(".py"):
                if not inv.exists(posixpath.normpath(words[1].removeprefix("./"))):
                    found.append(Finding(doc, num, "missing-script", words[1]))
                continue
            if words[0] == "pytest":
                for arg in words[1:]:
                    if arg.startswith("-"):
                        continue
                    target = _clean(arg).removeprefix("./").rstrip("/")
                    if ("/" in target or target.endswith(".py")) and not inv.exists(posixpath.normpath(target)):
                        found.append(Finding(doc, num, "missing-test", target))
                continue
        if words and words[0] == "psi-agent":
            path: tuple[str, ...] = ()
            for word in words[1:]:
                if word.startswith("-"):
                    break
                choices = help_fn(path)
                if not choices:
                    break
                if word not in choices:
                    found.append(Finding(doc, num, "unknown-subcommand", " ".join(("psi-agent", *path, word))))
                    break
                path = (*path, word)
    return found


def check(root: Path, inv: Inventory, docs: Iterable[str], help_fn: HelpFn) -> list[Finding]:
    findings: list[Finding] = []
    for doc in docs:
        lines = (root / doc).read_text(encoding="utf-8").splitlines()
        findings += _path_findings(doc, lines, inv)
        findings += _command_findings(doc, lines, inv, help_fn)
    return findings


def main(root: Path = REPO_ROOT) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")
    try:
        inv = Inventory.from_repo(root)
    except NoFilesFoundError as exc:
        # Same rule as the empty-document case below, one step earlier: the gate
        # never saw the tree, which must not read as "found nothing wrong".
        print(f"{exc}; the file inventory is wrong")
        return 1
    docs = entry_documents(inv)
    # Fail closed on "checked almost nothing": both of these look identical to a
    # clean run if only the finding count decides the exit status.
    vanished = missing_entry_documents(inv)
    for doc in vanished:
        print(f"{doc}:0: [entry-document-gone] listed in FIXED_ENTRY_DOCUMENTS but not in the repository")
    if not docs:
        print("no entry documents were scanned; the document list or the file inventory is wrong")
    findings = check(root, inv, docs, cli_choices)
    for finding in findings:
        print(finding)
    print(f"{len(findings)} finding(s) in {len(docs)} document(s); {len(vanished)} entry document(s) gone")
    return 1 if findings or vanished or not docs else 0


if __name__ == "__main__":
    sys.exit(main())
