"""Edit tool - make precise string replacements in files."""

from __future__ import annotations

import _runtime_paths as _paths


async def edit(file_path: str, old_string: str, new_string: str) -> str:
    """Make a precise string replacement in a file.

    The old_string must appear exactly once in the file. If it appears
    zero or more than once, the edit is rejected to prevent ambiguous changes.

    Relative paths resolve under the current Session workspace
    (``get_workspace()``). Absolute paths are used as-is, except paths inside
    the agent package, which are refused.

    Args:
        file_path: Path to the file to edit.
        old_string: The exact string to find and replace.
        new_string: The string to replace it with.

    Returns:
        Success message or error message describing what went wrong.
    """
    path = _paths.resolve_user_path(file_path)
    refusal = _paths.refuse_agent_write(str(path))
    if refusal is not None:
        return refusal
    if not await path.exists():
        return f"[Error] File not found: {path}"

    content = await path.read_text(encoding="utf-8", errors="replace")
    count = content.count(old_string)

    if count == 0:
        return "[Error] old_string not found in file"
    if count > 1:
        return f"[Error] old_string appears {count} times; must be unique to edit safely"

    new_content = content.replace(old_string, new_string, 1)
    await path.write_text(new_content, encoding="utf-8")
    return f"[OK] Replaced 1 occurrence in {path}"
