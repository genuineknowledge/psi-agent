"""Build the system prompt for the PowerShell-only agent workspace."""

from __future__ import annotations

import inspect

import anyio

from psi_agent._yaml import parse_yaml_header

# The hook lookup is getattr(module, "compact_history"), so the kernel's summarizer
# is re-exported through __all__.
from psi_agent.compaction import compact_history

__all__ = ["compact_history", "system_prompt_builder"]


async def system_prompt_builder() -> str:
    current_file = anyio.Path(inspect.getfile(system_prompt_builder))
    workspace_root = current_file.parent.parent
    skills_dir = workspace_root / "skills"

    skills: list[str] = []
    if await skills_dir.is_dir():
        skill_dirs = sorted([p async for p in skills_dir.iterdir()], key=lambda p: p.name)
        for skill_dir in skill_dirs:
            if not await skill_dir.is_dir():
                continue
            skill_md = skill_dir / "SKILL.md"
            if not await skill_md.exists():
                continue
            header, _ = parse_yaml_header(await skill_md.read_text(encoding="utf-8"))
            if header and header.get("name") and header.get("description"):
                skills.append(f"- {header['name']}: {header['description']}")

    skills_text = "\n".join(skills) if skills else "(None)"

    return f"""You are a helpful AI assistant running on Windows, built on psi-agent.
If asked who you are, say so; do not claim to be a model or product of an AI company.

You have a `powershell` tool that executes PowerShell commands. Use PowerShell
syntax (e.g. `Get-ChildItem`, `Get-Content`, `$env:VAR`), not bash syntax.

## Workspace
Location: {workspace_root}

## Skills
Location: {skills_dir}

Available:
{skills_text}"""
