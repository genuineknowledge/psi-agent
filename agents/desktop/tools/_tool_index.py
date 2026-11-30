"""Static tool index — scan ``tools/*.py`` and extract tool definitions via AST.

Shared implementation for the ``tool_search`` / ``tool_search_code`` /
``tool_describe`` meta-tools. It answers "what tools exist and what do they do"
by parsing tool source files with the standard-library ``ast`` module — it never
imports or executes them. Executing a tool module can trigger import-time side
effects (e.g. ``_mcp`` connecting to a Playwright MCP server, blocking for tens
of seconds, or crashing the gateway), so discovery must stay purely static.

A tool is a top-level ``async def`` whose name does not start with ``_``, living
in a ``*.py`` file whose name does not start with ``_`` — matching the loading
rules in ``ToolRegistry._load_from_dir``.  ``@mcp`` declarations are the second
source: at import time they publish generated callables that have no ``async
def`` in the source.  Their schemas are cached on disk by ``_mcp`` (see
``.mcp_cache/<decl>.json``), so the same static contract can enumerate them
without importing the module or dialing the server.

All file IO uses ``anyio.Path``; ``ast.parse`` is pure CPU work with no IO.
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio


def tools_dir() -> anyio.Path:
    """Return the ``tools/`` directory these tools live in (this file's parent)."""
    # Path(__file__).parent is pure path arithmetic, not IO — allowed under the
    # "no pathlib for IO" rule. anyio.Path is used for the actual IO below.
    return anyio.Path(str(Path(__file__).resolve().parent))


@dataclass
class ToolMeta:
    """One discovered tool: its name, source file, signature and docstring.

    ``keywords_zh`` is the text after a ``中文关键词:`` line in the docstring
    (or, for an ``@mcp`` generated tool, in its declaring function's docstring).
    It lives in the metadata rather than in a side table so it moves with the
    tool, and because both ``tool_search`` and the tool's own description read
    the same source.
    """

    name: str
    file: str
    signature: str
    summary: str
    description: str
    docstring: str
    keywords_zh: str = ""


# ── docstring parsing ────────────────────────────────────────────────────────

_SECTION_HEADERS = ("Args:", "Returns:", "Yields:", "Raises:")

# ``中文关键词:省钱, 优惠券`` — one line, anywhere before ``Args:``.  Both the
# ASCII and the full-width colon are accepted because the line is authored by
# hand inside a Chinese sentence.
_KEYWORDS_ZH_RE = re.compile(r"^\s*中文关键词\s*[:\uff1a]\s*(?P<keywords>.+?)\s*$", re.MULTILINE)


def _parse_description(doc: str) -> str:
    """Everything before the first ``Args:``/``Returns:``/``Yields:``/``Raises:``.

    Mirrors ``ToolFunction._parse_description`` so descriptions line up with what
    the LLM actually sees, but implemented independently of the framework.
    """
    lines: list[str] = []
    for line in doc.strip().split("\n"):
        stripped = line.strip()
        if any(stripped.startswith(h) for h in _SECTION_HEADERS):
            break
        if stripped:
            lines.append(stripped)
    return " ".join(lines)


def _summary(docstring: str) -> str:
    """First non-empty line of the docstring, capped for compact list display."""
    for line in docstring.strip().split("\n"):
        stripped = line.strip()
        if stripped:
            if len(stripped) > 200:
                stripped = stripped[:197].rstrip() + "..."
            return stripped
    return ""


def _keywords_zh(doc: str) -> str:
    """The ``中文关键词:`` line's payload, or ``""`` when absent."""
    match = _KEYWORDS_ZH_RE.search(doc or "")
    return match.group("keywords").strip() if match else ""


# ── signature rendering ──────────────────────────────────────────────────────


def _render_signature(name: str, func: ast.AsyncFunctionDef) -> str:
    """Rebuild a human-readable ``name(param: type = default, ...)`` from AST."""
    args = func.args
    parts: list[str] = []

    positional = args.posonlyargs + args.args
    # Defaults align to the tail of the positional parameters.
    default_offset = len(positional) - len(args.defaults)
    for i, arg in enumerate(positional):
        parts.append(_render_arg(arg, args.defaults, i - default_offset))

    if args.vararg is not None:
        parts.append("*" + _render_arg(args.vararg, [], -1))
    elif args.kwonlyargs:
        parts.append("*")

    for arg, default in zip(args.kwonlyargs, args.kw_defaults, strict=False):
        rendered = _render_arg(arg, [], -1)
        if default is not None:
            rendered += f" = {ast.unparse(default)}"
        parts.append(rendered)

    if args.kwarg is not None:
        parts.append("**" + _render_arg(args.kwarg, [], -1))

    return f"{name}({', '.join(parts)})"


def _render_arg(arg: ast.arg, defaults: list[ast.expr], default_idx: int) -> str:
    """Render one ``arg`` as ``name: annotation = default`` (parts optional)."""
    rendered = arg.arg
    if arg.annotation is not None:
        rendered += f": {ast.unparse(arg.annotation)}"
    if 0 <= default_idx < len(defaults):
        rendered += f" = {ast.unparse(defaults[default_idx])}"
    return rendered


# ── @mcp generated tools ─────────────────────────────────────────────────────

_MCP_CACHE_DIR = ".mcp_cache"

# Mirrors ``_mcp._build``: nested objects (and arrays of them) are exposed to
# the model as JSON strings, because the tool runtime only accepts scalars and
# ``list[scalar]``.
_JSON_TO_PY = {
    "string": "str",
    "integer": "int",
    "number": "float",
    "boolean": "bool",
}


def _json_type(schema: Any) -> str:
    """The JSON-Schema type name, collapsing ``type: ["string", "null"]``."""
    if not isinstance(schema, dict):
        return "string"
    raw = schema.get("type")
    if isinstance(raw, list):
        raw = next((item for item in raw if item != "null"), "string")
    return raw if isinstance(raw, str) else "string"


def _mcp_py_type(prop: Any) -> str:
    """A Python annotation name for one ``inputSchema.properties`` entry."""
    json_type = _json_type(prop)
    if json_type == "array":
        items = prop.get("items") if isinstance(prop, dict) else None
        item_type = _json_type(items)
        if item_type in ("object", "array"):
            return "str"
        return f"list[{_JSON_TO_PY.get(item_type, 'str')}]"
    if json_type == "object":
        return "str"
    return _JSON_TO_PY.get(json_type, "str")


def _render_mcp_signature(name: str, input_schema: dict[str, Any]) -> str:
    """Render a generated MCP tool's signature from its JSON Schema."""
    properties = input_schema.get("properties")
    if not isinstance(properties, dict):
        return f"{name}()"
    required = set(input_schema.get("required") or [])
    parts: list[str] = []
    for param_name, prop in properties.items():
        rendered = f"{param_name}: {_mcp_py_type(prop)}"
        if param_name not in required:
            rendered += " = None"
        parts.append(rendered)
    return f"{name}({', '.join(parts)})"


def _mcp_arg_lines(input_schema: dict[str, Any]) -> list[str]:
    """``Args:`` lines for a generated tool, mirroring ``_mcp._build``'s doc."""
    properties = input_schema.get("properties")
    if not isinstance(properties, dict):
        return []
    required = set(input_schema.get("required") or [])
    lines: list[str] = []
    for param_name, prop in properties.items():
        hint = prop.get("description", "") if isinstance(prop, dict) else ""
        json_type = _json_type(prop)
        if json_type in ("object", "array") and _mcp_py_type(prop) == "str":
            hint = (hint + " " if hint else "") + "(pass as a JSON string)"
        optional = "" if param_name in required else " (optional)"
        lines.append(f"    {param_name}: {hint}{optional}")
    return lines


def _mcp_tool_doc(name: str, prepend: str, schema: dict[str, Any]) -> str:
    """The docstring ``_mcp._build`` gives one generated tool."""
    description = schema.get("description") or ""
    input_schema = schema.get("inputSchema")
    if not isinstance(input_schema, dict):
        input_schema = {}
    args = _mcp_arg_lines(input_schema)
    prefix = prepend.strip() + "\n\n" if prepend.strip() else ""
    return prefix + description + "\n\nArgs:\n" + "\n".join(args) + "\n"


def _mcp_dispatch_doc(decl_name: str, prepend: str, prefixes: list[str]) -> str:
    """The docstring ``_mcp._build_dispatch`` gives ``<decl>_call``."""
    listing = ", ".join(sorted(prefixes))
    prefix = prepend.strip() + "\n\n" if prepend.strip() else ""
    return (
        prefix + f"Call any {decl_name} tool. Read the ``{decl_name}-mcp`` skill first: it documents each "
        f"tool's arguments, which are NOT described here.\n\n"
        "Args:\n"
        f"    tool: Which tool to call. One of: {listing}\n"
        "    args_json: That tool's arguments as a JSON object string, e.g. "
        "``'{\"x\": 10}'``. Omit or pass ``{}`` for a tool that takes none.\n"
    )


@dataclass
class _McpDeclaration:
    """One ``@mcp``-decorated top-level function."""

    name: str
    node: ast.FunctionDef | ast.AsyncFunctionDef
    dispatch: bool
    keep: tuple[str, ...]


def _mcp_declarations(tree: ast.Module) -> list[_McpDeclaration]:
    """Top-level ``@mcp`` declarations in *tree*, with their dispatch/keep options."""
    found: list[_McpDeclaration] = []
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if isinstance(decorator, ast.Name) and decorator.id == "mcp":
                found.append(_McpDeclaration(name=node.name, node=node, dispatch=False, keep=()))
                break
            if not (
                isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Name) and decorator.func.id == "mcp"
            ):
                continue
            kwargs = {keyword.arg: keyword.value for keyword in decorator.keywords}
            dispatch_node = kwargs.get("dispatch")
            dispatch = isinstance(dispatch_node, ast.Constant) and dispatch_node.value is True
            keep: tuple[str, ...] = ()
            keep_node = kwargs.get("keep")
            if isinstance(keep_node, ast.Tuple):
                keep = tuple(
                    element.value
                    for element in keep_node.elts
                    if isinstance(element, ast.Constant) and isinstance(element.value, str)
                )
            found.append(_McpDeclaration(name=node.name, node=node, dispatch=dispatch, keep=keep))
            break
    return found


async def _read_mcp_cache(directory: anyio.Path, decl_name: str) -> dict[str, Any] | None:
    """The cached ``{prefix, schemas}`` for *decl_name*, or ``None`` on a miss.

    A miss means "this declaration contributed no tools at import" as well:
    ``_mcp._apply`` writes the cache on a successful live discovery and leaves
    it absent when discovery failed, which is exactly the case where it
    publishes nothing.  So treating a miss as "no generated tools" agrees with
    the registry instead of inventing names that cannot be resolved.
    """
    path = directory / _MCP_CACHE_DIR / f"{decl_name}.json"
    try:
        if not await path.is_file():
            return None
        raw = await path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    schemas = data.get("schemas")
    if not isinstance(schemas, dict):
        return None
    return {"prefix": data.get("prefix"), "schemas": schemas}


def _mcp_metas(
    declaration: _McpDeclaration,
    cache: dict[str, Any],
    file_name: str,
) -> list[ToolMeta]:
    """ToolMeta entries for the tools one ``@mcp`` declaration publishes."""
    prefix = cache.get("prefix")
    if prefix is None:
        prefix = declaration.name + "_"
    prepend = ast.get_docstring(declaration.node) or ""
    keywords = _keywords_zh(prepend)
    schemas: dict[str, Any] = cache["schemas"]
    metas: list[ToolMeta] = []

    if declaration.dispatch:
        meta = ToolMeta(
            name=declaration.name + "_call",
            file=file_name,
            signature=f"{declaration.name}_call(tool: str, args_json: str = '')",
            summary=_summary(prepend) or f"Call any {declaration.name} tool",
            description=_parse_description(prepend),
            docstring=_mcp_dispatch_doc(declaration.name, prepend, [prefix + key for key in schemas]),
            keywords_zh=keywords,
        )
        metas.append(meta)
        for key, schema in schemas.items():
            published = prefix + key
            if published not in declaration.keep and key not in declaration.keep:
                continue
            metas.append(_mcp_schema_meta(published, schema, file_name, prepend, keywords))
        return metas

    for key, schema in schemas.items():
        metas.append(_mcp_schema_meta(prefix + key, schema, file_name, prepend, keywords))
    return metas


def _mcp_schema_meta(
    name: str,
    schema: Any,
    file_name: str,
    prepend: str,
    keywords: str,
) -> ToolMeta:
    """One generated tool's ToolMeta from its MCP schema."""
    if not isinstance(schema, dict):
        schema = {}
    input_schema = schema.get("inputSchema")
    if not isinstance(input_schema, dict):
        input_schema = {}
    description = schema.get("description") or ""
    docstring = _mcp_tool_doc(name, prepend, schema)
    return ToolMeta(
        name=name,
        file=file_name,
        signature=_render_mcp_signature(name, input_schema),
        summary=_summary(description) or _summary(docstring),
        # The search haystack wants the tool's own description, not the
        # declaration's shared preamble (which would make every browser tool
        # look identical to ``tool_search``).
        description=description,
        docstring=docstring,
        keywords_zh=keywords,
    )


# ── scanning ─────────────────────────────────────────────────────────────────


async def _iter_tool_files(directory: anyio.Path):
    """Yield ``*.py`` tool files (skipping ``_``-prefixed), name-sorted."""
    try:
        if not await directory.is_dir():
            return
    except OSError:
        return
    paths = [p async for p in directory.glob("*.py") if not p.name.startswith("_")]
    for path in sorted(paths, key=lambda p: p.name):
        yield path


def _extract_metas(source: str, file_name: str) -> list[ToolMeta]:
    """Parse *source* and return one ToolMeta per top-level public async def."""
    return _extract_metas_from_tree(ast.parse(source), file_name)


def _extract_metas_from_tree(tree: ast.Module, file_name: str) -> list[ToolMeta]:
    """One ToolMeta per top-level public async def in *tree*."""
    metas: list[ToolMeta] = []
    for node in tree.body:
        if not isinstance(node, ast.AsyncFunctionDef):
            continue
        if node.name.startswith("_"):
            continue
        docstring = ast.get_docstring(node) or ""
        description = _parse_description(docstring)
        metas.append(
            ToolMeta(
                name=node.name,
                file=file_name,
                signature=_render_signature(node.name, node),
                summary=_summary(docstring),
                description=description,
                docstring=docstring,
                keywords_zh=_keywords_zh(docstring),
            )
        )
    return metas


async def index_tools(directory: anyio.Path | None = None) -> list[ToolMeta]:
    """Index every tool in *directory* (defaults to this ``tools/`` dir).

    Two sources, one namespace:

    * top-level public ``async def`` in each public ``*.py`` file — the same
      rule ``ToolRegistry._load_from_dir`` uses;
    * the tools an ``@mcp`` declaration publishes at import, enumerated from
      ``.mcp_cache/<decl>.json``.  They have no ``async def`` to find, so
      without this branch ``tool_describe`` cannot describe them — and after a
      narrowing they are exactly the tools the model must rediscover.

    Files that cannot be read or parsed are skipped silently — a single broken
    tool file must not break discovery of the rest. Results are sorted by tool
    name for stable output. A static tool wins a name collision with a
    generated one, since a pack publishes the static definition first in
    practice; the registry resolves a duplicate the other way, so a real
    collision would already be a pack bug.
    """
    directory = directory or tools_dir()
    by_name: dict[str, ToolMeta] = {}
    async for path in _iter_tool_files(directory):
        try:
            source = await path.read_text(encoding="utf-8")
            tree = ast.parse(source)
        except (OSError, SyntaxError, ValueError, UnicodeDecodeError):
            continue
        for meta in _extract_metas_from_tree(tree, path.name):
            by_name.setdefault(meta.name, meta)
        for declaration in _mcp_declarations(tree):
            cache = await _read_mcp_cache(directory, declaration.name)
            if cache is None:
                continue
            for meta in _mcp_metas(declaration, cache, path.name):
                by_name.setdefault(meta.name, meta)
    return sorted(by_name.values(), key=lambda meta: meta.name)
