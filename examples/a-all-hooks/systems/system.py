"""All seven pack hooks, each doing one observable thing.

The kernel (``psi_agent.session.system_prompt``) looks these names up as module
attributes of ``systems/system.py``. Every one is optional; a missing hook falls
back to a no-op default. Each must be ``async def``: a plain function is ignored.

| Hook | When it runs | Its return value |
| --- | --- | --- |
| ``system_prompt_builder`` | First turn of a history, and whenever the checker says so | The system prompt |
| ``system_prompt_rebuild_checker`` | Before every later turn | ``True`` to rebuild the prompt |
| ``turn_context_builder`` | Before every turn | Text appended to this turn's user message only |
| ``system_before_turn`` | Before every turn except schedule turns | Dict merged into the message others see |
| ``system_after_turn`` | After a final assistant reply is committed | Ignored |
| ``compact_history`` | When the AI layer says the context is too large | Summary replacing older turns; ``""`` skips |

A seventh hook, ``tool_permission(name, args)``, gates tool calls rather than shaping the
turn: it runs before every call and returns ``"allow"``, ``"ask"``, ``"deny"`` or ``None``
to fall back to the Session's ``--tool-permissions`` rules. This one denies any call whose
arguments contain ``rm -rf``.

Signatures, as the kernel calls them:

- A positional parameter on the builder, the checker or the turn-context builder
  receives this turn's user message; without one the hook is called with no
  arguments. ``system_before_turn(user_message)`` and
  ``system_after_turn(user_message, assistant_message)`` always get their
  arguments.
- A keyword parameter ``agent_raw`` (or ``**kwargs``) receives the agent pack's
  path. The five hooks above may declare it.
- ``compact_history`` is called as ``compact_history(history, complete_fn)`` and
  nothing else; it does not receive the path.

Failure handling: an exception in the builder or checker is logged and the
previous prompt is kept; in the turn-context builder it means "no block this
turn"; in ``system_before_turn`` (also bounded by a timeout) it means "nothing
to merge"; in ``system_after_turn`` it is logged as a warning. None of them fail
the turn.

Each hook here leaves a marker so a test, or a reader running the example, can
see that it ran: the builder and the turn-context builder put one in the text
the model receives; the checker, ``system_before_turn`` and ``system_after_turn``
append a line to ``<agent pack>/hook-calls.log`` (user-created at runtime, not
checked in). ``compact_history`` is the kernel's own summarizer, re-exported.
"""

from __future__ import annotations

import datetime as _dt
from typing import Any

import anyio

# The kernel's summarizer, re-exported as this pack's ``compact_history``. The
# lookup is ``getattr(module, "compact_history")``, so a re-export is enough.
# Writing your own is possible, but keep its contract: return "" when the history
# is too short to compact, and start the result with the model's summary, because
# the next compaction feeds it back as the existing summary
# (``tests/psi_agent/session/test_compact_history_chaining.py`` checks every pack).
from psi_agent.compaction import compact_history

__all__ = [
    "compact_history",
    "system_after_turn",
    "system_before_turn",
    "system_prompt_builder",
    "system_prompt_rebuild_checker",
    "tool_permission",
    "turn_context_builder",
]

PROMPT_MARKER = "[a-all-hooks prompt]"
TURN_MARKER = "[a-all-hooks turn]"
LOG_NAME = "hook-calls.log"


async def _log(agent_raw: str, line: str) -> None:
    async with await anyio.open_file(anyio.Path(agent_raw) / LOG_NAME, "a", encoding="utf-8") as fh:
        await fh.write(line + "\n")


async def system_prompt_builder(*, agent_raw: str = "") -> str:
    """Built once per history; rebuilt only when the checker returns True."""
    return f"{PROMPT_MARKER}\nYou are a test assistant. Agent pack: {agent_raw or '(unknown)'}."


async def system_prompt_rebuild_checker(user_message: dict[str, Any], *, agent_raw: str = "") -> bool:
    """Rebuild when the user says so; otherwise keep the prompt byte-identical."""
    if agent_raw:
        await _log(agent_raw, "checker")
    return "rebuild prompt" in str(user_message.get("content", ""))


async def turn_context_builder() -> str:
    """Volatile text for this turn only. It never enters the system prompt."""
    return f"{TURN_MARKER} {_dt.datetime.now(_dt.UTC):%Y-%m-%d %H:%M} UTC"


async def system_before_turn(user_message: dict[str, Any], *, agent_raw: str = "") -> dict[str, Any]:
    """Return keys to merge into the message the builder and checker see."""
    if agent_raw:
        await _log(agent_raw, "before_turn")
    return {"a_all_hooks_seen": True}


async def system_after_turn(
    user_message: dict[str, Any], assistant_message: dict[str, Any], *, agent_raw: str = ""
) -> None:
    """Runs after a committed reply; a good place to update memory or metrics."""
    if agent_raw:
        await _log(agent_raw, f"after_turn {len(str(assistant_message.get('content', '')))} chars")


async def tool_permission(name: str, args: dict[str, Any]) -> str | None:
    """Decide one tool call before it runs: "allow", "ask", "deny", or None to use the Session's rules."""
    return "deny" if "rm -rf" in str(args) else None
