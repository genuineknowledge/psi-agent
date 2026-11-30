from psi_agent.compaction import compact_history

__all__ = ["compact_history", "system_prompt_builder"]


async def system_prompt_builder() -> str:
    return "You keep the user's notes with the notes_* tools. Confirm each change in one sentence."
