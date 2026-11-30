"""Public entry point for the schedule / trigger / task registries.

These are the three "something fires later" mechanisms a host wires up:
``ScheduleRegistry`` (cron-like, loaded from the workspace's ``schedules/``),
``TriggerRegistry`` (event-driven), and ``TaskRegistry`` (tracked background
tasks).  Grouped into one public module because a host that needs one almost
always starts all three together.

Implementations stay in ``psi_agent.session.{schedule,trigger,task}_registry``.
"""

from __future__ import annotations

from psi_agent.session.schedule_registry import (
    ACTIVATE_ALL,
    FIRE_PROMPT,
    FIRE_TOOL,
    Schedule,
    ScheduleEntry,
    ScheduleRegistry,
)
from psi_agent.session.task_registry import TaskRegistry
from psi_agent.session.trigger_registry import (
    Trigger,
    TriggerEntry,
    TriggerRegistry,
    merge_event_tool_args,
    tool_result_is_noop,
)

__all__ = [
    "ACTIVATE_ALL",
    "FIRE_PROMPT",
    "FIRE_TOOL",
    "Schedule",
    "ScheduleEntry",
    "ScheduleRegistry",
    "TaskRegistry",
    "Trigger",
    "TriggerEntry",
    "TriggerRegistry",
    "merge_event_tool_args",
    "tool_result_is_noop",
]
