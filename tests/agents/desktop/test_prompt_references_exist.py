"""Everything the prompts and skills point at has to exist in the shipped pack.

The prompt and ~90 ``SKILL.md`` files name other skills, tools and files in prose.
Nothing checks those names against the pack, so a rename or a removal leaves a
sentence that sends the model to a resource that is not there. The model then
either gets a "not found" error or, worse, invents what the resource would have
said. Each test below pulls one kind of reference out of the *rendered* prompt
and the skill files and resolves it against the pack.

How the prompt is rendered: the pack is copied to a directory whose name has a
space in it, then loaded through the production path (``SystemPrompt.from_workspace``
compiles and execs ``systems/system.py``; ``SystemPrompt.ensure`` calls
``system_prompt_builder`` with the agent root) inside a ``runtime_scope`` whose
workspace is a *different* directory. That is the installer layout, and the space
makes a path that is split on whitespace fail.

Scope, on purpose: the rendered prompt (both exposure tiers, first-run state), every
``SKILL.md`` and the descriptions of the registered tools (those reach the model as
the ``tools`` array). ``systems/prompt_constants.py`` is marked ``UNWIRED`` and never
reaches a model, so it is out of scope.

Extraction is regex over prose, so the exemptions are explicit and narrow: a name is
exempt only for the one skill that uses it as something other than a tool of this
pack, with a reason. Whole skills are never exempt.
"""

from __future__ import annotations

import ast
import importlib.util
import re
import shutil
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path, PurePath, PureWindowsPath
from typing import Any

import anyio
import pytest

from psi_agent._send_markers import SEND_RE, iter_send_paths
from psi_agent.channel._markers import SendMarkerScanner
from psi_agent.runtime_context import runtime_scope
from psi_agent.session.conversation import Conversation
from psi_agent.session.file_serving import authorize_send_text
from psi_agent.session.system_prompt import SystemPrompt
from psi_agent.session.tool_registry import ToolRegistry

_REPO = Path(__file__).resolve().parents[3]
_AGENT = _REPO / "agents" / "desktop"

Text = tuple[str, str]  # (where it is cited, text)
_PROMPT = "rendered prompt"
_HELP_TAIL = "psi-agent-help"  # the skill the first-run prompt tells the model to read


# --------------------------------------------------------------------------
# Exemptions. One reason per entry; an unexplained entry is a hidden miss.
# --------------------------------------------------------------------------

#: Backticked words on a "skill" line that are not skill names.
_NOT_A_SKILL: Mapping[str, str] = {
    # CLIs, libraries and services the skill tells the model to use or install
    "aiohttp": "Python library",
    "bash": "shell tool/CLI",
    "blogwatcher-cli": "external CLI the skill drives",
    "curl": "external CLI",
    "devicon": "icon set named by the diagram skill",
    "google-cloud": "icon set / vendor name in the diagram skill",
    "microsoft-azure": "icon set / vendor name in the diagram skill",
    "aws-aurora": "icon name in the diagram skill",
    "aws-ec2": "icon name in the diagram skill",
    "aws-s3": "icon name in the diagram skill",
    "logos": "icon set name in the diagram skill",
    "skill-icons": "icon set name in the diagram skill",
    "hermes": "external CLI",
    "imsg": "external CLI",
    "ntn": "external CLI",
    "nuitka": "Python packaging tool",
    "pyinstaller": "Python packaging tool",
    "tsc": "TypeScript compiler",
    "tsx": "TypeScript runner",
    "xmllint": "external CLI",
    "yt-dlp": "external CLI",
    # tool names and parameters written next to the word "skill"
    "create": "skill_manage action",
    "edit": "tool name, not a skill",
    "fetch": "tool name, not a skill",
    "list": "skill_manage action",
    "patch": "skill_manage action",
    "path": "parameter name",
    "prefix": "decorator parameter",
    "read": "tool name, not a skill",
    "todo": "tool name, not a skill",
    "tools": "directory name",
    "view": "skill_manage action",
    "write": "tool name, not a skill",
    "category": "frontmatter field",
    "description": "frontmatter field",
    "json": "file format",
    "voice": "parameter value",
    # examples of bad skill names, given in skill-authoring-* as what NOT to create
    "debug-today": "counter-example name in skill-authoring-how",
    "fix-pr-123": "counter-example name in skill-authoring-how",
    "resume-v2": "counter-example name in skill-authoring-when",
}

#: Per skill: identifiers that look like tool names in its prose but are something else
#: (another system's API, a CLI, a field, a keyword). Keyed by skill directory so that
#: the same name in any other skill, or in the prompt, is still checked.
_NOT_TOOLS_IN_SKILL: Mapping[str, tuple[frozenset[str], str]] = {
    "airtable": (frozenset({"AND", "FIND", "IS_AFTER", "NOT", "OR"}), "Airtable formula functions"),
    "apple-imessage": (frozenset({"imsg"}), "external CLI the skill drives"),
    "architecture-diagram": (frozenset({"node", "service"}), "diagram DSL node kinds"),
    "async-concurrency-python": (frozenset({"cancel"}), "asyncio Task method"),
    "codebase-inspection": (frozenset({"uvx"}), "external CLI"),
    "data-text-processing": (frozenset({"cmp"}), "shell utility"),
    "database-query-optimization": (frozenset({"ROW_NUMBER"}), "SQL window function"),
    "document-report-authoring": (
        frozenset({"add_heading", "set_cjk_font"}),
        "python-docx call / helper in the code example",
    ),
    "excalidraw": (
        frozenset({"arrow", "base", "bind", "box", "int", "text_in"}),
        "helper functions in the skill's own script",
    ),
    "git-workflow": (frozenset({"feat", "fix"}), "conventional-commit types"),
    "github-issues": (frozenset({"select"}), "GitHub CLI / API field"),
    "hermes-agent": (frozenset({"get_hermes_home", "handle_function_call"}), "Hermes internals the skill documents"),
    "html-sanitization": (frozenset({"str"}), "Python builtin"),
    "media-graphics": (frozenset({"int"}), "Python builtin"),
    "method": (
        frozenset(
            {
                "agent_config",
                "consumes",
                "depends_on",
                "execute_program",
                "foreach_item",
                "if",
                "independent",
                "input_method",
                "output_method",
                "produces",
                "resource_requirement",
                "max_attempts",
                "run",
                "selected_artifact",
                "step_name",
            }
        ),
        "Method-language keywords and Step capabilities the runner injects into Steps; not session tools",
    ),
    "notion": (frozenset({"ntn"}), "external CLI"),
    "ocr-and-documents": (frozenset({"json"}), "Python module"),
    "powerpoint": (frozenset({"Inches", "Pt", "add_paragraph", "add_slide"}), "python-pptx API"),
    "pretext": (
        frozenset(
            {
                "fillText",
                "layout",
                "layoutNextLine",
                "layoutNextLineRange",
                "layoutNextRichInlineLineRange",
                "layoutWithLines",
                "materializeLineRange",
                "materializeRichInlineLineRange",
                "measureLineStats",
                "measureNaturalWidth",
                "prepare",
                "prepareRichInline",
                "prepareWithSegments",
                "walkLineRanges",
                "walkRichInlineLineRanges",
            }
        ),
        "pretext JavaScript library",
    ),
    "python-debugpy": (frozenset({"breakpoint"}), "Python builtin"),
    "research-paper-writing": (frozenset({"tectonic"}), "external CLI"),
    "subagent-orchestration": (
        frozenset({"session_process_id", "subagent_list", "subagent_run", "subagent_stop"}),
        "fields of the subagent_plan result; the three subagent_* names sit in the 'deleted, forbidden' table",
    ),
    "touchdesigner-mcp": (
        frozenset({"_discover", "td_get_errors", "td_get_par_info"}),
        "TouchDesigner MCP server tools reached through the skill, and the decorator's import-time hook",
    ),
}

#: Relative paths that are not files shipped in the pack.
_PATH_EXEMPT_PREFIXES: Mapping[str, str] = {
    "docs/superpowers/": "write target the plan skill creates on first use (it says so)",
    "tools/touchdesigner.py": "optional file the touchdesigner-mcp skill tells the user how to add",
}

#: Tools whose enumerated parameters are probed against the live implementation.
_PROBED_PARAMS: Mapping[str, tuple[str, ...]] = {
    "schedule_manage": ("action", "fire", "visibility"),
    "skill_manage": ("action",),
}
_REJECTED_VALUE = re.compile(r"Unknown action|Invalid fire|Invalid visibility")


# --------------------------------------------------------------------------
# Rendering and loading
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def pack(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A copy of the pack at a path that contains a space."""
    root = tmp_path_factory.mktemp("installed layout") / "agent pack"
    shutil.copytree(
        _AGENT,
        root,
        ignore=shutil.ignore_patterns(".venv", ".git", "__pycache__", "tests", "eval", "*.pyc"),
    )
    return root


@pytest.fixture(scope="module")
def registry(pack: Path) -> ToolRegistry:
    return anyio.run(ToolRegistry.load, pack / "tools")


async def _render_with_production_loader(pack: Path, workspace: Path, session_id: str) -> str:
    """First-run prompt as a Session would build it: loader, ensure(), split roots."""
    prompt = await SystemPrompt.from_workspace(pack, session_id)
    conversation = Conversation()
    with runtime_scope(session_id=session_id, workspace=str(workspace), agent=str(pack)):
        await prompt.ensure(conversation, {"role": "user", "content": "hi"})
    assert conversation.messages, "system_prompt_builder did not produce a prompt"
    return str(conversation.messages[0]["content"])


@pytest.fixture(scope="module")
def rendered_prompts(pack: Path, tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    """First-run prompts (no ``BOOTSTRAP_DONE``), installer layout: workspace != agent.

    ``off`` ships every usage section; the default tier hides the ones whose tools
    are not on the exposure manifest. A reference can live in either.
    """
    workspace = tmp_path_factory.mktemp("user workspace")
    out: dict[str, str] = {}
    with pytest.MonkeyPatch.context() as patch:
        for tier in ("layered", "off"):
            patch.setenv("PSI_TOOL_EXPOSURE", tier)
            out[tier] = anyio.run(_render_with_production_loader, pack, workspace, f"refs-{tier}")
    return out


def _pack_module(pack: Path, name: str) -> Any:
    """Load ``systems/<name>.py`` from the copied pack under a private module name."""
    spec = importlib.util.spec_from_file_location(f"refs_pack_{name}", pack / "systems" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tool(registry: ToolRegistry, name: str) -> Callable[..., Any]:
    func = registry.get(name)
    assert func is not None, f"tool {name} is not registered"
    return func


def _skill_label(path: PurePath, skills_dir: PurePath) -> str:
    """``<skill>/SKILL.md`` with forward slashes on every OS, so ``_owner`` can split it."""
    return path.relative_to(skills_dir).as_posix()


def _skill_texts(skills_dir: Path) -> list[Text]:
    paths = sorted(skills_dir.glob("*/SKILL.md"))
    return [(_skill_label(p, skills_dir), p.read_text(encoding="utf-8")) for p in paths]


def _all_texts(rendered: Mapping[str, str], skills_dir: Path) -> list[Text]:
    return [(f"{_PROMPT} ({tier})", text) for tier, text in rendered.items()] + _skill_texts(skills_dir)


def _owner(where: str) -> str:
    """Skill directory a citation sits in, or ``PROMPT``."""
    return "PROMPT" if where.startswith(_PROMPT) else where.split("/", 1)[0]


def _prose_lines(text: str) -> Iterable[tuple[int, str]]:
    """Lines outside fenced code blocks: examples inside fences are code, not references."""
    in_fence = False
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            yield number, line


# --------------------------------------------------------------------------
# 1. skills
# --------------------------------------------------------------------------

_SKILL_WORD = re.compile(r"skill|技能", re.IGNORECASE)
_BACKTICK_NAME = re.compile(r"`([a-z0-9][a-z0-9-]{2,})`")
_SKILL_PATH = re.compile(r"skills/([A-Za-z0-9_-]+)/SKILL\.md")


def find_missing_skill_refs(texts: Iterable[Text], skills_dir: Path) -> list[str]:
    """Skill references (backticked names on a skill line, ``skills/<n>/SKILL.md``) with no such skill."""
    shipped = {p.parent.name for p in skills_dir.glob("*/SKILL.md")}
    missing: list[str] = []
    for where, text in texts:
        for number, line in _prose_lines(text):
            names = set(_SKILL_PATH.findall(line))
            if _SKILL_WORD.search(line):
                names |= {n for n in _BACKTICK_NAME.findall(line) if n not in _NOT_A_SKILL}
            missing.extend(f"{where}:{number}: `{n}`" for n in sorted(names - shipped))
    return missing


def test_every_referenced_skill_exists(pack: Path, rendered_prompts: dict[str, str]) -> None:
    missing = find_missing_skill_refs(_all_texts(rendered_prompts, pack / "skills"), pack / "skills")
    assert not missing, "skill references with no agents/desktop/skills/<name>/SKILL.md:\n" + "\n".join(missing)


# --------------------------------------------------------------------------
# 2. tools named in prose
# --------------------------------------------------------------------------

_IDENT = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b")
_SNAKE = re.compile(r"`([a-z][a-z0-9]*(?:_[a-z0-9]+)+)(?:\(\))?`")
_TOOL_CALL = re.compile(r"`([A-Za-z_][A-Za-z0-9_]*)\(")
_TOOL_VERB = re.compile(r"(?:调用|call|use|run|使用)\s*`([A-Za-z_][A-Za-z0-9_]*)`", re.IGNORECASE)
_TOOL_ADJACENT = re.compile(
    r"`([A-Za-z][A-Za-z0-9_]*)`\s*(?:tool\b|工具)|(?:\btool\b|工具)\s*[:\uff1a]?\s*`([A-Za-z][A-Za-z0-9_]*)`"
)
_TABLE_ROW = re.compile(r"^\s*###? `([a-z0-9_]+)`", re.MULTILINE)


def _mcp_names(skills_dir: Path) -> set[str]:
    """Tools the ``*-mcp`` skills document; reached through ``browser_call`` / ``canvas_call`` / ``serper_call``."""
    names: set[str] = set()
    for skill in ("browser-mcp", "canvas-mcp", "serper-mcp"):
        names |= set(_TABLE_ROW.findall((skills_dir / skill / "SKILL.md").read_text(encoding="utf-8")))
    return names


def _documented_identifiers(registry: ToolRegistry) -> set[str]:
    """Parameter names and snake_case identifiers the registered tools document themselves."""
    known: set[str] = set()
    for tool in registry.tools.values():
        known |= set(_IDENT.findall(tool.description))
        for param, spec in tool.parameters.get("properties", {}).items():
            known.add(param)
            known |= set(_IDENT.findall(str(spec.get("description", ""))))
    return known


def _tool_families(tools: Iterable[str]) -> set[str]:
    counts = Counter(name.split("_")[0] for name in tools)
    return {family for family, count in counts.items() if count >= 3}


def find_unregistered_tool_refs(texts: Iterable[Text], registry: ToolRegistry, skills_dir: Path) -> list[str]:
    """Backticked names that look like tools but dispatch to nothing.

    "Looks like a tool": ``name(``, "call/use/run `name`", "`name` tool" / "工具 `name`", a snake_case
    name that starts with a family of registered tools (``browser_``, ``sessions_``, ...), and, in the
    prompt and ``psi-agent-help`` (which list tools on purpose), any snake_case name.
    """
    registered = set(registry.tools)
    shipped_skills = {p.parent.name for p in skills_dir.glob("*/SKILL.md")}
    accepted = registered | shipped_skills | _mcp_names(skills_dir) | _documented_identifiers(registry)
    families = _tool_families(registered)
    bad: list[str] = []
    for where, text in texts:
        owner = _owner(where)
        exempt = _NOT_TOOLS_IN_SKILL.get(owner, (frozenset(), ""))[0]
        lists_tools = owner in {"PROMPT", "psi-agent-help"}
        for number, line in _prose_lines(text):
            names = set(_TOOL_CALL.findall(line)) | set(_TOOL_VERB.findall(line))
            for first, second in _TOOL_ADJACENT.findall(line):
                names.add(first or second)
            snake = set(_SNAKE.findall(line))
            names |= snake if lists_tools else {n for n in snake if n.split("_")[0] in families}
            bad.extend(f"{where}:{number}: `{n}`" for n in sorted(names - accepted - exempt))
    return bad


_DESC_REF = re.compile(
    r"(?:Complements|Pair it with|pair with|prefer|Prefer|call|Call|use|Use|Then|then)\s+`{1,2}([a-z][a-z0-9_]*)`{1,2}"
)


def find_unregistered_in_descriptions(registry: ToolRegistry, skills_dir: Path) -> list[str]:
    """Tool descriptions are sent to the model verbatim, so a dead name there is a prompt reference too."""
    registered = set(registry.tools)
    skills = {p.parent.name for p in skills_dir.glob("*/SKILL.md")}
    bad: list[str] = []
    for name, tool in sorted(registry.tools.items()):
        for ref in sorted(set(_DESC_REF.findall(tool.description))):
            if ref not in registered and ref not in skills:
                bad.append(f"tool `{name}` description: `{ref}`")
    return bad


_HELP_SECTION = re.compile(r"^## What is available\n(.*?)(?=^## )", re.MULTILINE | re.DOTALL)
_BARE_NAME = re.compile(r"`([a-z][a-z0-9_]*)`")


def find_unregistered_help_inventory(help_text: str, registry: ToolRegistry) -> list[str]:
    """Every backticked lowercase name in the help skill's "What is available" section must be a tool.

    That section is the tool inventory the first-run tour is built from, so bare names (``read``,
    ``fetch``, ``edit``) count as well as snake_case ones. The snake_case scan alone misses a typo
    like ``raed``. Starter sentences (Chinese, in backticks) and ``SKILL.md`` do not match the pattern.
    """
    match = _HELP_SECTION.search(help_text)
    assert match is not None, "psi-agent-help/SKILL.md lost its '## What is available' section"
    start = help_text[: match.start(1)].count("\n")
    bad: list[str] = []
    for offset, line in enumerate(match.group(1).splitlines(), 1):
        bad.extend(
            f"psi-agent-help/SKILL.md:{start + offset}: `{name}`"
            for name in _BARE_NAME.findall(line)
            if name not in registry.tools
        )
    return bad


def test_every_referenced_tool_is_registered(
    pack: Path, registry: ToolRegistry, rendered_prompts: dict[str, str]
) -> None:
    bad = find_unregistered_tool_refs(_all_texts(rendered_prompts, pack / "skills"), registry, pack / "skills")
    bad += find_unregistered_in_descriptions(registry, pack / "skills")
    help_text = (pack / "skills" / _HELP_TAIL / "SKILL.md").read_text(encoding="utf-8")
    bad += find_unregistered_help_inventory(help_text, registry)
    assert not bad, "tool references that dispatch to nothing:\n" + "\n".join(bad)


def test_document_authoring_tools_are_checked(pack: Path, registry: ToolRegistry) -> None:
    """The document skill names real tools in prose; those must be looked up, not exempted with the skill."""
    text = (pack / "skills" / "document-report-authoring" / "SKILL.md").read_text(encoding="utf-8")
    for name in ("write_word", "write_word_from_markdown", "write_excel"):
        assert f"`{name}`" in text, f"{name} is no longer recommended by the document skill; update this test"
        assert name in registry.tools
    assert not {"write_word", "write_word_from_markdown", "write_excel", "python_run"} & set(
        _NOT_TOOLS_IN_SKILL["document-report-authoring"][0]
    )


def test_exemptions_are_not_stale(pack: Path, registry: ToolRegistry) -> None:
    """An exemption that now names a real skill or tool, or text that is gone, would hide a future rename."""
    shipped = {p.parent.name for p in (pack / "skills").glob("*/SKILL.md")}
    assert not shipped & set(_NOT_A_SKILL), sorted(shipped & set(_NOT_A_SKILL))
    for skill, (names, reason) in _NOT_TOOLS_IN_SKILL.items():
        assert reason, skill
        assert skill in shipped, f"exemption for a skill that is not shipped: {skill}"
        text = (pack / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
        assert not names & set(registry.tools), (skill, sorted(names & set(registry.tools)))
        gone = {n for n in names if n not in text}
        assert not gone, f"{skill}: exempt names no longer in the skill, drop them: {sorted(gone)}"


# --------------------------------------------------------------------------
# 3. call examples against the tool schema
# --------------------------------------------------------------------------

_CALL_HEAD = re.compile(r"(?<![\w.])([a-z][a-z0-9_]*)\(")
_KWARG = re.compile(r"^\s*([A-Za-z_]\w*)\s*=(?!=)\s*(.*)$", re.DOTALL)
_LITERAL = re.compile(r"""^\s*(?:"([^"\n]*)"|'([^'\n]*)')\s*$""")


def _split_top_level(args: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    quote = ""
    current: list[str] = []
    skip = False
    for ch in args:
        if skip:
            current.append(ch)
            skip = False
            continue
        if quote:
            current.append(ch)
            if ch == "\\":
                skip = True
            elif ch == quote:
                quote = ""
            continue
        if ch in "\"'":
            quote = ch
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append("".join(current))
            current = []
            continue
        current.append(ch)
    parts.append("".join(current))
    return parts


def iter_tool_calls(text: str, tools: Iterable[str]) -> Iterable[tuple[str, list[tuple[str, str]], int]]:
    """``(tool, [(keyword, raw value), ...], line)`` for each call of a known tool, across line breaks."""
    known = set(tools)
    for head in _CALL_HEAD.finditer(text):
        name = head.group(1)
        if name not in known:
            continue
        depth, quote, index = 1, "", head.end()
        while index < len(text) and depth:
            ch = text[index]
            if quote:
                if ch == "\\":
                    index += 1
                elif ch == quote:
                    quote = ""
            elif ch in "\"'":
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            index += 1
        if depth:
            continue
        keywords = []
        for part in _split_top_level(text[head.end() : index - 1]):
            match = _KWARG.match(part)
            if match:
                keywords.append((match.group(1), match.group(2)))
        yield name, keywords, text.count("\n", 0, head.start()) + 1


def find_unknown_call_arguments(texts: Iterable[Text], registry: ToolRegistry) -> list[str]:
    """``tool(arg=...)`` where ``arg`` is not a parameter of the tool's schema.

    Fenced and multi-line examples count here (they are exactly where parameter names get
    copied from); the prose tests skip fences because code there is not prose.
    """
    schema = {name: set(tool.parameters.get("properties", {})) for name, tool in registry.tools.items()}
    bad: list[str] = []
    for where, text in texts:
        for name, keywords, line in iter_tool_calls(text, schema):
            bad.extend(
                f"{where}:{line}: {name}({arg}=...) - schema has {sorted(schema[name])}"
                for arg, _ in keywords
                if arg not in schema[name]
            )
    return bad


# The whole value up to the next delimiter: a prefix match would let ``fire=prompt2`` pass as ``prompt``.
_DESC_VALUE = re.compile(r"\b(action|fire|visibility)\s*=\s*[`'\"]*([A-Za-z0-9_\-]+)")


def _probe_supported(registry: ToolRegistry, scratch: Path):
    """Ask the live tool whether it accepts a value, from a scratch workspace and agent root.

    The tools reject an unknown value before touching anything, and every supported value but the
    harmless ones fails name validation on the empty ``skill_name`` / ``schedule_name``, so nothing is written.
    """
    (scratch / "workspace").mkdir(parents=True, exist_ok=True)
    (scratch / "agent").mkdir(parents=True, exist_ok=True)
    cache: dict[tuple[str, str, str], bool] = {}

    def supported(tool: str, param: str, value: str) -> bool:
        key = (tool, param, value)
        if key not in cache:

            async def call() -> str:
                with runtime_scope(
                    session_id="probe", workspace=str(scratch / "workspace"), agent=str(scratch / "agent")
                ):
                    return str(await _tool(registry, tool)(**{param: value}))

            cache[key] = not _REJECTED_VALUE.search(anyio.run(call))
        return cache[key]

    return supported


def find_unsupported_values(texts: Iterable[Text], registry: ToolRegistry, supported) -> list[str]:
    """``action=`` / ``fire=`` / ``visibility=`` values the live tool rejects.

    Two sources: call examples in the prompt and skills (``schedule_manage(action="x")``, owner is the
    tool in the call), and the tool's own description (``action=create`` next to its parameters).
    """
    bad: list[str] = []
    for where, text in texts:
        for name, keywords, line in iter_tool_calls(text, _PROBED_PARAMS):
            for arg, raw in keywords:
                literal = _LITERAL.match(raw)
                if arg in _PROBED_PARAMS[name] and literal:
                    value = literal.group(1) or literal.group(2)
                    if value and not supported(name, arg, value):
                        bad.append(f"{where}:{line}: {name}({arg}={value!r}) is rejected by the tool")
    for name, params in _PROBED_PARAMS.items():
        for param, value in _DESC_VALUE.findall(registry.tools[name].description):
            if param in params and not supported(name, param, value):
                bad.append(f"tool `{name}` description: {param}={value} is rejected by the tool")
    return bad


def test_every_call_example_uses_real_parameter_names(
    pack: Path, registry: ToolRegistry, rendered_prompts: dict[str, str]
) -> None:
    bad = find_unknown_call_arguments(_all_texts(rendered_prompts, pack / "skills"), registry)
    assert not bad, "call examples with parameters the tool does not have:\n" + "\n".join(bad)


def test_the_real_multiline_create_example_is_parsed(pack: Path, registry: ToolRegistry) -> None:
    """The check must actually see the multi-line ``skill_manage(...)`` example, not skip it as unparsable."""
    text = (pack / "skills" / "skill-authoring-how" / "SKILL.md").read_text(encoding="utf-8")
    creates = [
        {arg for arg, _ in keywords}
        for name, keywords, _ in iter_tool_calls(text, registry.tools)
        if name == "skill_manage" and ("action", '"create"') in keywords
    ]
    assert creates, "the create example in skill-authoring-how/SKILL.md was not parsed"
    assert {"action", "skill_name", "description", "category", "content"} <= creates[0]


def test_every_enumerated_value_is_accepted_by_the_tool(
    pack: Path, registry: ToolRegistry, rendered_prompts: dict[str, str], tmp_path: Path
) -> None:
    supported = _probe_supported(registry, tmp_path)
    bad = find_unsupported_values(_all_texts(rendered_prompts, pack / "skills"), registry, supported)
    assert not bad, "guidance uses values the tool rejects:\n" + "\n".join(bad)


# --------------------------------------------------------------------------
# 4. relative paths
# --------------------------------------------------------------------------

_BACKTICK_SPAN = re.compile(r"`([^`\n]+)`")
_PATH_ROOTS = ("skills/", "tools/", "bin/", "docs/")
_FRONTMATTER_PATH = re.compile(r"^generated_by:\s*(\S+)", re.MULTILINE)


def _path_candidates(line: str) -> list[str]:
    """Relative paths in a line: inside backticks (also as part of a command) and ``generated_by:``."""
    found = [tok for span in _BACKTICK_SPAN.findall(line) for tok in span.split() if tok.startswith(_PATH_ROOTS)]
    found += [tok for tok in _FRONTMATTER_PATH.findall(line) if tok.startswith(_PATH_ROOTS)]
    return found


def find_missing_paths(texts: Iterable[Text], roots: Iterable[Path]) -> list[str]:
    roots = list(roots)
    bad: list[str] = []
    for where, text in texts:
        # Frontmatter lines are outside fences too, so ``_prose_lines`` covers them.
        for number, line in _prose_lines(text):
            for raw in _path_candidates(line):
                path = raw.rstrip(".,;:)")
                if any(ch in path for ch in "<>*{}") or path in {"skills/", "tools/"}:
                    continue
                if any(path.startswith(prefix) for prefix in _PATH_EXEMPT_PREFIXES):
                    continue
                if not any((root / path).exists() for root in roots):
                    bad.append(f"{where}:{number}: `{path}`")
    return bad


def test_every_relative_path_exists(pack: Path, rendered_prompts: dict[str, str]) -> None:
    bad = find_missing_paths(_all_texts(rendered_prompts, pack / "skills"), (pack, _REPO))
    assert not bad, "relative paths that exist neither in agents/desktop nor in the repo:\n" + "\n".join(bad)


# --------------------------------------------------------------------------
# 5. first-run help
# --------------------------------------------------------------------------

_PATH_START = re.compile(r"(?:(?<![\w/.\\-])(?:[A-Za-z]:[\\/]|/|skills[\\/]))")


def extract_help_targets(prompt: str, skill: str = _HELP_TAIL) -> list[list[str]]:
    """For each place the prompt names ``skills/<skill>/SKILL.md``: every path it could be reading.

    A path may contain spaces, so the start of the path is not found by splitting on whitespace.
    Every plausible start on the line before the match (a drive, a leading ``/``, ``skills/``) yields
    one candidate and the caller keeps whichever resolves. Nothing here depends on the sentence
    around the path.
    """
    groups: list[list[str]] = []
    tail = re.compile(rf"skills[\\/]{re.escape(skill)}[\\/]SKILL\.md")
    for line in prompt.splitlines():
        for hit in tail.finditer(line):
            head = line[: hit.end()]
            candidates = [head[start.start() :] for start in _PATH_START.finditer(head) if start.start() <= hit.start()]
            groups.append(candidates or [hit.group(0)])
    return groups


def test_first_run_help_resolves(
    pack: Path, registry: ToolRegistry, rendered_prompts: dict[str, str], tmp_path: Path
) -> None:
    """Every path the first-run prompt gives for the help skill opens through the real ``read`` tool.

    Workspace and agent root differ (the agent root even has a space in its name), so a relative
    ``skills/...`` path only works through ``read``'s fallback to the agent root, and an absolute
    path only works if it survives the space. The content ``read`` returns must be the shipped file.
    """
    prompt = rendered_prompts["layered"]
    groups = extract_help_targets(prompt)
    kinds = {"relative" if candidates[-1].startswith("skills") else "absolute" for candidates in groups}
    assert kinds == {"relative", "absolute"}, f"expected both a relative and an absolute help path, found {kinds}"

    workspace = tmp_path / "another workspace"
    workspace.mkdir()
    shipped = (pack / "skills" / _HELP_TAIL / "SKILL.md").read_text(encoding="utf-8", errors="replace")

    async def open_help(path: str) -> str:
        with runtime_scope(session_id="help", workspace=str(workspace), agent=str(pack)):
            return str(await _tool(registry, "read")(path))

    for candidates in groups:
        results = {candidate: anyio.run(open_help, candidate) for candidate in candidates}
        assert shipped in results.values(), (
            f"none of {candidates} opens the shipped {_HELP_TAIL}/SKILL.md; got "
            + "; ".join(f"{k!r} -> {v[:60]!r}" for k, v in results.items())
        )


# --------------------------------------------------------------------------
# 6. sharing: the [SEND:] marker the prompt teaches is the one the channel decodes
# --------------------------------------------------------------------------

_MARKER_LIKE = re.compile(r"\[\s*SEND\b[^\]\n]*\]?", re.IGNORECASE)
_PLACEHOLDER = re.compile(r"<[^>]*>|绝对路径|absolute|\.\.\.|^path$", re.IGNORECASE)


def find_marker_examples(texts: Iterable[Text]) -> list[tuple[str, int, str]]:
    return [
        (where, number, marker.group(0))
        for where, text in texts
        for number, line in enumerate(text.splitlines(), 1)
        for marker in _MARKER_LIKE.finditer(line)
        if marker.group(0) != "[SEND:]"  # the bare form is how the text names the protocol
    ]


def find_undecodable_markers(texts: Iterable[Text]) -> list[str]:
    """Marker examples the decoder would not read as written, or would read as something else."""
    bad: list[str] = []
    for where, number, marker in find_marker_examples(texts):
        match = SEND_RE.fullmatch(marker)
        if match is None:
            bad.append(f"{where}:{number}: {marker!r} is not a marker the channel decodes")
            continue
        decoded = [path for path, _ in iter_send_paths(marker)]
        if decoded != [match.group(1).strip()]:
            bad.append(f"{where}:{number}: {marker!r} decodes to {decoded!r}")
    return bad


def test_send_marker_syntax_matches_the_decoder(pack: Path, rendered_prompts: dict[str, str]) -> None:
    texts = _all_texts(rendered_prompts, pack / "skills")
    examples = find_marker_examples(texts)
    assert any(where.startswith(_PROMPT) for where, _, _ in examples), "the prompt no longer shows a [SEND:] example"
    bad = find_undecodable_markers(texts)
    assert not bad, "\n".join(bad)


def test_send_marker_delivery_contract(pack: Path, rendered_prompts: dict[str, str], tmp_path: Path) -> None:
    """The prompt's rule (absolute path, inside the workspace) is what the Session gate and Channel enforce.

    The rule lives in the workspace section, built for the session's own workspace. So the check is
    that this section, rendered for that workspace, ships whole in the prompt the session gets, and
    then that the gate and the channel do what it says.
    """
    prompt = rendered_prompts["layered"]
    assert "[SEND:<absolute-path>]" in prompt
    workspace = tmp_path / "user workspace"
    workspace.mkdir()
    rendered = anyio.run(_render_with_production_loader, pack, workspace, "send-contract")
    sections = _pack_module(pack, "prompt_sections")
    workspace_section = sections.build_workspace_section(str(workspace.resolve()))
    assert workspace_section in rendered, "the workspace section carrying the [SEND:] path rule is not in the prompt"
    inside = workspace / "report final.md"
    inside.write_text("x", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("x", encoding="utf-8")

    marker = f"[SEND:{inside}]"
    assert anyio.run(authorize_send_text, marker, workspace) == marker
    scanner = SendMarkerScanner()
    chunks = scanner.feed(marker[:8]) + scanner.feed(marker[8:] + "\n")
    assert [chunk.path for chunk in chunks] == [str(inside)]

    refused = anyio.run(authorize_send_text, f"[SEND:{outside}]", workspace)
    assert "not sent" in refused and str(outside) not in refused


def test_share_brief_guard_is_draft_preparation_only(registry: ToolRegistry) -> None:
    """``share_brief_guard`` prepares and freezes a brief; delivery goes through [SEND:], not through this tool.

    Its description tells the model it never sends or publishes. That holds only while the module makes
    no network-capable call, so check the calls rather than the sentence.
    """
    assert "share_brief_guard" in registry.tools
    source = (_AGENT / "tools" / "share_brief_guard.py").read_text(encoding="utf-8")
    found = _network_capable_calls(source)
    assert not found, f"share_brief_guard can now reach the network: {found}"


#: Call targets that open a connection or send a request, whatever module they come from
#: (``anyio.connect_tcp``, ``asyncio.open_connection``, ``aiohttp.ClientSession``, ...).
_NETWORK_CALLS = frozenset(
    {
        "connect_tcp",
        "connect_unix",
        "open_connection",
        "open_unix_connection",
        "create_connection",
        "create_datagram_endpoint",
        "create_udp_socket",
        "getaddrinfo",
        "urlopen",
        "request",
        "ClientSession",
        "AsyncClient",
        "Client",
        "socket",
        "HTTPConnection",
        "HTTPSConnection",
    }
)
#: Modules that exist only to talk to the network; importing one at all is a capability.
_NETWORK_MODULES = frozenset({"aiohttp", "httpx", "requests", "urllib3", "socket", "http"})


def _network_capable_calls(source: str) -> list[str]:
    """Calls by name in :data:`_NETWORK_CALLS` and imports of :data:`_NETWORK_MODULES`, as ``line:name``."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
            if name in _NETWORK_CALLS:
                found.append(f"{node.lineno}:{name}()")
        elif isinstance(node, ast.Import):
            found += [f"{node.lineno}:import {a.name}" for a in node.names if a.name.split(".")[0] in _NETWORK_MODULES]
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in _NETWORK_MODULES:
            found.append(f"{node.lineno}:from {node.module}")
    return found


@pytest.mark.parametrize(
    "snippet",
    [
        "import anyio\nasync def f():\n    await anyio.connect_tcp('example.invalid', 80)\n",
        "import asyncio\nasync def f():\n    await asyncio.open_connection('example.invalid', 80)\n",
        "from urllib.request import urlopen\ndef f():\n    urlopen('https://example.invalid')\n",
        "import aiohttp\n",
    ],
)
def test_the_network_check_catches_a_network_call(snippet: str) -> None:
    """Reverse control: each of these would let the tool send something, so each must be reported."""
    assert _network_capable_calls(snippet)


# --------------------------------------------------------------------------
# Reverse controls: the checks must catch what they claim to catch
# --------------------------------------------------------------------------


@pytest.fixture
def skills_copy(pack: Path, tmp_path: Path) -> Path:
    copy = tmp_path / "skills"
    shutil.copytree(pack / "skills", copy)
    return copy


def _plant(skills_copy: Path, text: str) -> list[Text]:
    target = skills_copy / "psi-agent-help" / "SKILL.md"
    target.write_text(target.read_text(encoding="utf-8") + "\n" + text + "\n", encoding="utf-8")
    return _skill_texts(skills_copy)


def test_reverse_control_planted_reference_fails(skills_copy: Path) -> None:
    texts = _plant(skills_copy, "用 `no-such-skill` 技能 处理。")

    missing = find_missing_skill_refs(texts, skills_copy)

    assert any("no-such-skill" in item and "psi-agent-help" in item for item in missing), missing


def test_reverse_control_planted_tool_path_and_argument_fail(skills_copy: Path, registry: ToolRegistry) -> None:
    texts = _plant(
        skills_copy,
        'call `no_such_tool` first, then `read(path="x")`, see `skills/ghost/SKILL.md` and `docs/ghost.md`.',
    )

    assert any("no_such_tool" in item for item in find_unregistered_tool_refs(texts, registry, skills_copy))
    assert any("read(path=...)" in item for item in find_unknown_call_arguments(texts, registry))
    assert any("`ghost`" in item for item in find_missing_skill_refs(texts, skills_copy))
    assert any("docs/ghost.md" in item for item in find_missing_paths(texts, (skills_copy.parent, _REPO)))


def test_reverse_control_prose_tool_in_a_skill_that_was_wholly_exempt(
    skills_copy: Path, registry: ToolRegistry
) -> None:
    """The document skill is not skipped: a dead tool name in its prose must be reported."""
    target = skills_copy / "document-report-authoring" / "SKILL.md"
    target.write_text(
        target.read_text(encoding="utf-8") + "\nPrefer `write_pdf_report` for PDFs, or call `write_word_doc`.\n",
        encoding="utf-8",
    )

    bad = find_unregistered_tool_refs(_skill_texts(skills_copy), registry, skills_copy)

    assert any("document-report-authoring" in item and "write_pdf_report" in item for item in bad), bad
    assert any("document-report-authoring" in item and "write_word_doc" in item for item in bad), bad


def test_reverse_control_multiline_call_with_invalid_keyword(skills_copy: Path, registry: ToolRegistry) -> None:
    texts = _plant(
        skills_copy,
        'skill_manage(\n  action="create",\n  skill_nam="kebab-case-name",\n  content="<body, with, commas>"\n)',
    )

    bad = find_unknown_call_arguments(texts, registry)

    assert any("skill_manage(skill_nam=...)" in item for item in bad), bad
    assert not any("skill_manage(content=...)" in item for item in bad), bad


def test_reverse_control_unsupported_action_and_fire(skills_copy: Path, registry: ToolRegistry, tmp_path: Path) -> None:
    texts = _plant(
        skills_copy,
        'skill_manage(\n  action="delete",\n  skill_name="x"\n)\nschedule_manage(action="create", fire="cron")',
    )
    description_probe = _probe_supported(registry, tmp_path)

    bad = find_unsupported_values(texts, registry, description_probe)

    assert any("skill_manage(action='delete')" in item for item in bad), bad
    assert any("schedule_manage(fire='cron')" in item for item in bad), bad
    assert description_probe("schedule_manage", "action", "create"), "a supported value must pass"
    assert not description_probe("schedule_manage", "action", "run_once")


def test_reverse_control_help_inventory_bare_name_typo(pack: Path, registry: ToolRegistry) -> None:
    """The snake_case scan cannot see ``raed``; the inventory check must."""
    original = (pack / "skills" / _HELP_TAIL / "SKILL.md").read_text(encoding="utf-8")
    assert "**Files** — `read`, " in original, "the Files line of the help inventory changed; update this control"
    assert find_unregistered_help_inventory(original, registry) == []

    broken = original.replace("**Files** — `read`, ", "**Files** — `raed`, ", 1)

    bad = find_unregistered_help_inventory(broken, registry)
    assert len(bad) == 1 and "`raed`" in bad[0], bad


def test_reverse_control_description_value_must_match_completely(registry: ToolRegistry, tmp_path: Path) -> None:
    """``fire=prompt2`` in a description must not be accepted because its prefix ``prompt`` is."""
    schedule = registry.tools["schedule_manage"]
    original = schedule.description
    assert "fire=tool" in original
    supported = _probe_supported(registry, tmp_path)
    assert find_unsupported_values([], registry, supported) == []
    try:
        schedule.description = original.replace("fire=tool", "fire=prompt2", 1)
        bad = find_unsupported_values([], registry, supported)
    finally:
        schedule.description = original
    assert any("fire=prompt2" in item for item in bad), bad
    assert find_unsupported_values([], registry, supported) == []


def test_skill_labels_are_posix_on_every_os() -> None:
    """``_owner`` splits on ``/``; a Windows label would be ``skill\\SKILL.md`` and miss every exemption."""
    label = _skill_label(PureWindowsPath("C:/pack/skills/method/SKILL.md"), PureWindowsPath("C:/pack/skills"))
    assert label == "method/SKILL.md"
    assert _owner(label) == "method"
    assert "max_attempts" in _NOT_TOOLS_IN_SKILL[_owner(label)][0]


def test_reverse_control_planted_help_path_and_marker_fail(pack: Path, rendered_prompts: dict[str, str]) -> None:
    prompt = rendered_prompts["layered"]
    # The injected absolute path uses the OS separator (backslashes on Windows), the BOOTSTRAP one uses
    # "/": misspell the skill directory whichever separator follows it, and prove the plant took effect.
    broken = re.sub(rf"{re.escape(_HELP_TAIL)}([\\/])SKILL\.md", r"psi-agent-hepl\1SKILL.md", prompt)
    assert broken != prompt and "psi-agent-hepl" in broken, "the misspelling was not planted"
    assert extract_help_targets(prompt), "the unbroken prompt must name the help skill"
    assert extract_help_targets(broken) == [], "a misspelled help path must not be found as the help skill"

    texts = [("planted", "send it with [SEND /tmp/a.txt] or (SEND:/tmp/a.txt) or [SEND:<absolute-path>]")]
    bad = find_undecodable_markers(texts)
    assert len(bad) == 1 and "[SEND /tmp/a.txt]" in bad[0], bad


def test_help_targets_allow_spaces_and_do_not_pin_prose() -> None:
    sentence = "Load the guide from C:\\Users\\Jo Doe\\agent pack\\skills\\psi-agent-help\\SKILL.md whenever asked."
    [candidates] = extract_help_targets(sentence)
    assert "C:\\Users\\Jo Doe\\agent pack\\skills\\psi-agent-help\\SKILL.md" in candidates
    assert extract_help_targets("read `skills/psi-agent-help/SKILL.md` first") == [["skills/psi-agent-help/SKILL.md"]]
