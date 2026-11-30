"""Manage reusable method assets."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import _runtime_paths as _paths
import anyio
from _method_path_compat import method_roots as _method_roots_from_workspace


def _method_roots() -> tuple[anyio.Path, anyio.Path]:
    return _method_roots_from_workspace(_paths.resolve_workspace())


def _task_roots(roots: tuple[anyio.Path, anyio.Path]) -> tuple[anyio.Path, ...]:
    methods_dir, flows_dir = roots
    return (methods_dir, methods_dir / "registry", flows_dir, flows_dir / "workflows")


async def _find_curated_document(
    roots: tuple[anyio.Path, ...],
    method_name: str,
) -> anyio.Path | None:
    for root in roots:
        for filename in ("METHOD.md", "FLOW.md"):
            candidate = root / "curated" / method_name / filename
            if await candidate.exists():
                return candidate
    return None


def _validate_method_name(method_name: str) -> str | None:
    if not method_name.strip():
        return "Invalid method name: name cannot be empty."
    if "/" in method_name or "\\" in method_name:
        return f"Invalid method name {method_name!r}: must not contain path separators."
    if ".." in method_name:
        return f"Invalid method name {method_name!r}: must not contain '..'."
    if "\x00" in method_name:
        return f"Invalid method name {method_name!r}: must not contain null characters."
    if not re.fullmatch(r"[A-Za-z0-9_-]+", method_name):
        return f"Invalid method name {method_name!r}: only letters, digits, hyphens, and underscores are allowed."
    return None


def _parse_frontmatter(content: str) -> tuple[dict[str, str], str]:
    if not content.startswith("---\n"):
        return {}, content
    end = content.find("\n---", 4)
    if end == -1:
        return {}, content

    frontmatter: dict[str, str] = {}
    for line in content[4:end].splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        frontmatter[key.strip()] = value.strip().strip("\"'")
    return frontmatter, content[end + 4 :].lstrip("\n")


async def _atomic_write(path: anyio.Path, content: str) -> None:
    await path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f"{path.name}.tmp"
    await tmp.write_text(content, encoding="utf-8")
    await tmp.replace(path)


async def _find_task_method(methods_dir: anyio.Path, method_name: str) -> anyio.Path | None:
    task_dir = methods_dir / method_name
    if not await task_dir.is_dir():
        return None
    for filename in (
        f"{method_name}.method",
        f"{method_name}.g4",
        f"{method_name}.workflow",
    ):
        preferred = task_dir / filename
        if await preferred.exists():
            return preferred
    for pattern in ("*.method", "*.g4", "*.workflow"):
        async for candidate in task_dir.glob(pattern):
            return candidate
    return None


async def _find_adhoc_method(methods_dir: anyio.Path, method_name: str) -> anyio.Path | None:
    adhoc_dir = methods_dir / "adhoc" / method_name
    for filename in ("method.method", "method.g4", "flow.workflow", "flow.g4"):
        candidate = adhoc_dir / filename
        if await candidate.exists():
            return candidate
    return None


def _format_method_document(
    *,
    method_name: str,
    description: str,
    category: str,
    body: str,
    method_source: str,
    source: str = "",
) -> str:
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = [
        "---",
        f"name: {method_name}",
        f"description: {description or '(no description)'}",
        f"category: {category or 'general'}",
        "created_by: agent",
        f"created_at: {now}",
    ]
    if source:
        lines.append(f"source: {source}")
    lines.append("---")

    sections = ["\n".join(lines), body.strip()]
    if method_source.strip():
        sections.append("```method\n" + method_source.strip() + "\n```")
    return "\n\n".join(section for section in sections if section).rstrip() + "\n"


async def method_manage(
    action: str = "list",
    method_name: str = "",
    description: str = "",
    category: str = "general",
    body: str = "",
    target: str = "curated",
    method_source: str = "",
) -> str:
    """Create, patch, view, list, or promote reusable method assets.

    中文关键词: 方法, method, 管理方法, 方法资产
    Args:
        action: One of "list", "view", "create", "patch", or "promote".
        method_name: Method name for view/create/patch/promote.
        description: One-line description for created or promoted methods.
        category: Category tag for created or promoted methods.
        body: METHOD.md body text, excluding frontmatter and source block.
        target: For list/view/create. Use "curated", "tasks", "adhoc", or "all".
        method_source: G4 source to store in METHOD.md.

    Returns:
        A result message, list output, or method content.
    """
    method_roots = _method_roots()
    methods_dir = method_roots[0]
    action = action.strip().lower()
    target = target.strip().lower() or "curated"

    if action == "list":
        lines: list[str] = []

        if target in {"curated", "all"}:
            curated_by_name: dict[str, str] = {}
            for root in method_roots:
                curated_dir = root / "curated"
                if not await curated_dir.exists():
                    continue
                async for entry in curated_dir.iterdir():
                    if not await entry.is_dir() or entry.name.startswith(".") or entry.name in curated_by_name:
                        continue
                    method_md = await _find_curated_document((root,), entry.name)
                    if method_md is None:
                        continue
                    raw = await method_md.read_text(encoding="utf-8", errors="replace")
                    frontmatter, _body = _parse_frontmatter(raw)
                    desc = frontmatter.get("description") or "(no description)"
                    tag = " [agent]" if frontmatter.get("created_by") == "agent" else ""
                    curated_by_name[entry.name] = f"  - {entry.name}{tag}: {desc}"
            curated_entries = list(curated_by_name.values())
            if curated_entries:
                lines.append("curated/")
                lines.extend(sorted(curated_entries))

        if target in {"tasks", "all"}:
            task_by_name: dict[str, str] = {}
            for task_root in _task_roots(method_roots):
                if not await task_root.exists():
                    continue
                async for entry in task_root.iterdir():
                    if (
                        not await entry.is_dir()
                        or entry.name.startswith(".")
                        or entry.name in {"curated", "adhoc", "registry", "workflows"}
                        or entry.name in task_by_name
                    ):
                        continue
                    task_method = await _find_task_method(task_root, entry.name)
                    if task_method is not None:
                        task_by_name[entry.name] = f"  - {entry.name}: {task_method.name}"
            task_entries = list(task_by_name.values())
            if task_entries:
                lines.append("tasks/")
                lines.extend(sorted(task_entries))

        if target in {"adhoc", "all"}:
            adhoc_by_name: dict[str, str] = {}
            for root in method_roots:
                adhoc_dir = root / "adhoc"
                if not await adhoc_dir.exists():
                    continue
                async for entry in adhoc_dir.iterdir():
                    if not await entry.is_dir() or entry.name.startswith(".") or entry.name in adhoc_by_name:
                        continue
                    method_file = await _find_adhoc_method(root, entry.name)
                    if method_file is not None:
                        adhoc_by_name[entry.name] = f"  - {entry.name}: {method_file.name}"
            adhoc_entries = list(adhoc_by_name.values())
            if adhoc_entries:
                lines.append("adhoc/")
                lines.extend(sorted(adhoc_entries))

        return "\n".join(lines) if lines else "No methods found."

    if action == "view":
        if err := _validate_method_name(method_name):
            return f"[Error] {err}"

        if target in {"curated", "all"}:
            method_md = await _find_curated_document(method_roots, method_name)
            if method_md is not None:
                return await method_md.read_text(encoding="utf-8", errors="replace")

        if target in {"tasks", "all"}:
            for task_root in _task_roots(method_roots):
                task_method = await _find_task_method(task_root, method_name)
                if task_method is not None:
                    return await task_method.read_text(encoding="utf-8", errors="replace")

        if target in {"adhoc", "all"}:
            for root in method_roots:
                adhoc_method = await _find_adhoc_method(root, method_name)
                if adhoc_method is not None:
                    return await adhoc_method.read_text(encoding="utf-8", errors="replace")

        return f"[Error] Method not found: {method_name!r}"

    if action == "create":
        if err := _validate_method_name(method_name):
            return f"[Error] {err}"
        if target not in {"curated", "adhoc"}:
            return "[Error] Create target must be 'curated' or 'adhoc'."

        if target == "adhoc":
            if not method_source.strip():
                return "[Error] Adhoc create needs method_source."
            method_path = methods_dir / "adhoc" / method_name / "method.method"
            for root in method_roots:
                if await _find_adhoc_method(root, method_name) is not None:
                    return f"[Error] Adhoc method already exists: {method_name!r}"
            await _atomic_write(method_path, method_source.strip() + "\n")
            return f"Adhoc method created: {method_name!r}"

        method_md = methods_dir / "curated" / method_name / "METHOD.md"
        if await _find_curated_document(method_roots, method_name) is not None:
            return f"[Error] Curated method already exists: {method_name!r}. Use action='patch' to update it."
        await _atomic_write(
            method_md,
            _format_method_document(
                method_name=method_name,
                description=description,
                category=category,
                body=body,
                method_source=method_source,
            ),
        )
        return f"Curated method created: {method_name!r}"

    if action == "patch":
        if err := _validate_method_name(method_name):
            return f"[Error] {err}"

        method_md = await _find_curated_document(method_roots, method_name)
        if method_md is None:
            return f"[Error] Curated method not found: {method_name!r}"

        raw = await method_md.read_text(encoding="utf-8", errors="replace")
        frontmatter, existing_body = _parse_frontmatter(raw)
        if frontmatter.get("created_by") != "agent":
            return f"[Error] Method {method_name!r} is user-authored or unmanaged; patch is read-only."

        frontmatter["updated_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines = ["---", *(f"{key}: {value}" for key, value in frontmatter.items()), "---"]
        next_body = body.strip() or existing_body.strip()
        if method_source.strip():
            next_body = re.sub(
                r"```(?:method|g4|fusionflow)\s*\n.*?```",
                "```method\n" + method_source.strip() + "\n```",
                next_body,
                flags=re.DOTALL,
            )
            if not re.search(r"```(?:method|g4|fusionflow)\b", next_body):
                next_body += "\n\n```method\n" + method_source.strip() + "\n```"

        await _atomic_write(method_md, "\n".join(lines) + "\n\n" + next_body.strip() + "\n")
        return f"Curated method patched: {method_name!r}"

    if action == "promote":
        if err := _validate_method_name(method_name):
            return f"[Error] {err}"

        source_path: anyio.Path | None = None
        for task_root in _task_roots(method_roots):
            source_path = await _find_task_method(task_root, method_name)
            if source_path is not None:
                break
        if source_path is None:
            for root in method_roots:
                source_path = await _find_adhoc_method(root, method_name)
                if source_path is not None:
                    break

        if source_path is None:
            return f"[Error] No task or adhoc method found for: {method_name!r}"

        if await _find_curated_document(method_roots, method_name) is not None:
            return f"[Error] Curated method already exists: {method_name!r}"

        method_md = methods_dir / "curated" / method_name / "METHOD.md"
        source_text = await source_path.read_text(encoding="utf-8", errors="replace")
        workspace = await anyio.Path(_paths.resolve_workspace()).resolve()
        source_path = await source_path.resolve()
        source_label = Path(str(source_path)).relative_to(Path(str(workspace))).as_posix()
        await _atomic_write(
            method_md,
            _format_method_document(
                method_name=method_name,
                description=description,
                category=category,
                body=body,
                method_source=source_text,
                source=source_label,
            ),
        )
        return f"Method promoted to curated: {method_name!r}"

    return "[Error] Unknown action. Use 'list', 'view', 'create', 'patch', or 'promote'."
