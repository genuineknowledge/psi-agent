"""Write tool - create or overwrite files."""

from __future__ import annotations

import _runtime_paths as _paths


async def write(file_path: str, content: str) -> str:
    """Create or overwrite a file with the given content.

    Relative paths resolve under the current Session workspace
    (``get_workspace()``). Absolute paths are used as-is, except paths inside
    the agent package, which are refused.

    Args:
        file_path: Path to the file to write.
        content: Content to write to the file.

    Returns:
        Success message or error message.
    """
    path = _paths.resolve_user_path(file_path)
    refusal = _paths.refuse_agent_write(str(path))
    if refusal is not None:
        return refusal
    parent = path.parent
    if not await parent.exists():
        await parent.mkdir(parents=True, exist_ok=True)

    await path.write_text(content, encoding="utf-8")
    size = len(content.encode("utf-8"))
    return f"[OK] Written {size} bytes to {path}"
