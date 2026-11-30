from psi_agent.compaction import compact_history

__all__ = ["compact_history", "system_prompt_builder"]


async def system_prompt_builder() -> str:
    return "You are a helpful assistant. Use fetch_title to look up the title of a web page."
