"""Resolve current Method paths and their persisted Flow-era locations."""

from __future__ import annotations

from pathlib import Path, PurePosixPath

import anyio

_SOURCE_SUFFIXES = {".method", ".g4", ".workflow"}


def method_roots(workspace: str | Path | anyio.Path) -> tuple[anyio.Path, anyio.Path]:
    root = anyio.Path(workspace)
    return root / "methods", root / "flows"


def _candidates(relative: PurePosixPath) -> tuple[PurePosixPath, ...]:
    parts = relative.parts
    if len(parts) < 2 or parts[0] not in {"methods", "flows"}:
        raise ValueError("method_path must be under workspace methods/ or legacy flows/")

    if parts[0] == "methods":
        mapped = (
            PurePosixPath("flows", "workflows", *parts[2:])
            if parts[1] == "registry"
            else PurePosixPath("flows", *parts[1:])
        )
        candidates = [relative, mapped]
        if relative.suffix == ".method":
            candidates.append(mapped.with_suffix(".workflow"))
        if parts[1] == "adhoc" and parts[-1] == "method.method":
            candidates.append(PurePosixPath("flows", "adhoc", *parts[2:-1], "flow.workflow"))
    else:
        mapped = (
            PurePosixPath("methods", "registry", *parts[2:])
            if parts[1] == "workflows"
            else PurePosixPath("methods", *parts[1:])
        )
        candidates = [relative, mapped]
        if relative.suffix == ".workflow":
            candidates.append(mapped.with_suffix(".method"))
        if parts[1] == "adhoc" and parts[-1] == "flow.workflow":
            candidates.append(PurePosixPath("methods", "adhoc", *parts[2:-1], "method.method"))

    return tuple(dict.fromkeys(candidates))


async def resolve_method_path(workspace_root: str | Path | anyio.Path, method_path: str) -> anyio.Path:
    workspace = await anyio.Path(workspace_root).resolve()
    normalized = method_path.replace("\\", "/")
    if Path(normalized).is_absolute():
        raise ValueError("method_path must be relative to the workspace")
    relative = PurePosixPath(normalized)
    if relative.suffix.lower() not in _SOURCE_SUFFIXES:
        raise ValueError("method_path must name a .method, .g4, or legacy .workflow file")

    for candidate_path in _candidates(relative):
        candidate = await anyio.Path(workspace, *candidate_path.parts).resolve()
        root = await anyio.Path(workspace, candidate_path.parts[0]).resolve()
        if not Path(str(candidate)).is_relative_to(Path(str(root))):
            raise ValueError("method_path must stay inside the workspace methods or flows directory")
        if await candidate.is_file():
            return candidate

    raise ValueError(f"method file not found: {method_path}")
