"""Manage workspace scheduled tasks (schedules/<name>/TASK.md).

Workspace-layer tool: creates/updates files under the current session workspace.
Session's ``ScheduleRegistry`` loads those files and runs them on cron.
"""

from __future__ import annotations

import json
import os
import re
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import _runtime_paths as _paths
import anyio
import yaml
from croniter import croniter
from loguru import logger


def _schedules_dir(workspace: str = "") -> anyio.Path:
    """Schedule directory; the workspace can be passed explicitly.

    Schedules are user data under the workspace, not the agent pack: the Gateway runs many Sessions in one
    process and each chat user has their own workspace, so the agent pack would be shared by everyone.

    The workspace must be passable: when a session creates a schedule for another user, the default
    ``resolve_workspace()`` resolves to the caller's directory, and the scheduled tool would then read the
    caller's state instead of the target user's.
    """
    return _paths.resolve_workspace(workspace) / "schedules"


def _validate_schedule_name(schedule_name: str) -> str | None:
    if not schedule_name.strip():
        return "Invalid schedule name: name cannot be empty."
    if "/" in schedule_name or "\\" in schedule_name:
        return f"Invalid schedule name {schedule_name!r}: must not contain path separators."
    if ".." in schedule_name:
        return f"Invalid schedule name {schedule_name!r}: must not contain '..'."
    if "\x00" in schedule_name:
        return f"Invalid schedule name {schedule_name!r}: must not contain null characters."
    if not re.fullmatch(r"[A-Za-z0-9_-]+", schedule_name):
        return f"Invalid schedule name {schedule_name!r}: only letters, digits, hyphens, and underscores are allowed."
    return None


def _validate_cron(cron: str) -> str | None:
    if not cron.strip():
        return "Invalid cron: expression cannot be empty."
    try:
        croniter(cron)
    except Exception as e:  # croniter raises assorted error types
        return f"Invalid cron expression {cron!r}: {e}"
    return None


def _validate_visibility(visibility: str) -> str | None:
    v = visibility.strip().casefold()
    if v not in {"", "display", "silent"}:
        return f"Invalid visibility {visibility!r}: use 'display' or 'silent'."
    return None


def _schedule_tz() -> ZoneInfo | None:
    """Resolve the zone cron fields are interpreted in, exactly as Session does.

    This mirrors ``ScheduleRegistry._schedule_tz`` instead of importing it: workspace tools are loaded
    standalone and must not depend on psi_agent internals. Only the env var (``TZ``) and the fallback
    (``None`` -> machine-local naive clock) have to match.
    """
    name = os.environ.get("TZ", "").strip()
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _now_local() -> datetime:
    """Now as a naive value on the same clock ``once_at`` / cron fields are read on.

    Plain ``datetime.now()`` is wrong here: Session fires cron against ``datetime.now(ZoneInfo(TZ))``.
    With a UTC machine clock and ``TZ=Asia/Shanghai`` the two differ by 8 hours, so a moment already past
    in the schedule zone could pass the future check, be written as a bare cron, and fire next year.
    """
    tz = _schedule_tz()
    return datetime.now(tz).replace(tzinfo=None) if tz is not None else datetime.now()


def _parse_once_at(once_at: str) -> tuple[datetime | None, str | None]:
    """Parse once_at into a naive local datetime. Returns (dt, error)."""
    raw = once_at.strip()
    if not raw:
        return None, "once_at cannot be empty."
    dt: datetime | None = None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(raw, fmt)
            break
        except ValueError:
            continue
    if dt is None:
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None, (f"Invalid once_at {once_at!r}: use 'YYYY-MM-DD HH:MM' (local time) or an ISO-8601 datetime.")
        if parsed.tzinfo is not None:
            # Convert into the schedule zone, not the machine's — astimezone()
            # with no argument would reintroduce the UTC/Beijing skew above.
            tz = _schedule_tz()
            parsed = parsed.astimezone(tz) if tz is not None else parsed.astimezone()
            dt = parsed.replace(tzinfo=None)
        else:
            dt = parsed
    now = _now_local()
    if dt <= now:
        return None, (
            f"once_at {once_at!r} is not in the future — it is {dt:%Y-%m-%d %H:%M} "
            f"but the current schedule-zone time is {now:%Y-%m-%d %H:%M} "
            f"({os.environ.get('TZ', '').strip() or 'machine-local'})."
        )
    return dt, None


_WEEKDAY_ZH = ("一", "二", "三", "四", "五", "六", "日")


def _describe_instant(dt: datetime) -> str:
    """``2026-08-03 20:30 Monday 周一`` — the weekday spelled out, not implied."""
    return f"{dt:%Y-%m-%d %H:%M} {dt:%A} 周{_WEEKDAY_ZH[dt.weekday()]}"


def _cron_from_once_at(dt: datetime) -> str:
    """5-field cron for that local minute (fires annually without run_once cleanup)."""
    return f"{dt.minute} {dt.hour} {dt.day} {dt.month} *"


def _once_at_requires_tool_fire(*, fire: str, tool: str, tool_args: dict[str, object]) -> str | None:
    """one-shot (once_at) must be fire=tool so Session does not depend on LLM at fire time."""
    mode = fire.strip().casefold() or "prompt"
    if mode != "tool":
        return (
            "one-shot (once_at) requires fire='tool' + tool= (a tool this session has loaded) "
            "+ tool_args JSON in the same create call. Do not use fire=prompt."
        )
    return _validate_fire_tool(fire=mode, tool=tool, tool_args=tool_args)


def _parse_tool_args(tool_args: str) -> tuple[dict[str, object] | None, str | None]:
    raw = tool_args.strip()
    if not raw:
        return {}, None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        return None, f"tool_args must be a JSON object string: {e}"
    if not isinstance(parsed, dict):
        return None, "tool_args must be a JSON object (dict), not a list/string."
    return parsed, None


def _stored_tool_args(raw: object) -> tuple[dict[str, object], str | None]:
    """Read the ``tool_args`` already in a TASK.md the way ``ScheduleRegistry._load_from_dir`` does.

    The registry accepts a mapping, or a JSON-object string; anything else is read as no
    arguments. ``patch`` must carry exactly what the registry would run, so a string
    is parsed rather than dropped (dropping it would let a description-only patch empty it). A string that is
    not a JSON object makes the registry skip the whole task, so ``patch`` stops with an error
    instead of guessing and rewriting the file.
    """
    if isinstance(raw, dict):
        return {str(key): value for key, value in raw.items()}, None
    if isinstance(raw, str) and raw.strip():
        parsed, err = _parse_tool_args(raw)
        if err or parsed is None:
            return {}, f"The stored tool_args cannot be read, so patch left the file unchanged: {err}"
        return parsed, None
    return {}, None


def _validate_fire_tool(*, fire: str, tool: str, tool_args: dict[str, object]) -> str | None:
    mode = fire.strip().casefold() or "prompt"
    if mode not in {"prompt", "tool"}:
        return f"Invalid fire {fire!r}: use 'prompt' or 'tool'."
    if mode != "tool":
        return None
    if not tool.strip():
        return "fire='tool' requires tool= set to a tool this session has loaded."
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", tool.strip()):
        return f"Invalid tool name {tool!r}."
    return None


def _parse_header(content: str) -> tuple[dict[str, object], str]:
    """Parse the YAML front matter the same way the schedule registry does."""
    match = re.match(r"^---\s*\n(.*?)\n---\s*\n", content, re.DOTALL)
    if not match:
        return {}, content
    try:
        header = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return {}, content
    if not isinstance(header, dict):
        return {}, content
    return header, content[match.end() :]


def _format_task_document(
    *,
    schedule_name: str,
    cron: str,
    description: str,
    content: str,
    created_by: str = "agent",
    created_at: str = "",
    updated_at: str = "",
    visibility: str = "display",
    run_once: bool = False,
    fire: str = "prompt",
    tool: str = "",
    tool_args: dict[str, object] | None = None,
) -> str:
    fire_mode = fire.strip().casefold() or "prompt"
    header: dict[str, object] = {
        "name": schedule_name,
        "description": description or "(no description)",
        "cron": cron,
        "visibility": visibility if visibility in {"display", "silent"} else "display",
        "run_once": bool(run_once),
        "created_by": created_by,
        "fire": fire_mode,
    }
    if created_at:
        header["created_at"] = created_at
    if updated_at:
        header["updated_at"] = updated_at
    if fire_mode == "tool":
        header["tool"] = tool.strip()
        header["tool_args"] = tool_args or {}
    dumped = yaml.safe_dump(header, allow_unicode=True, sort_keys=False, default_flow_style=False)
    # Force double-quoted cron so spaces / * / are unambiguous across PyYAML versions.
    if "cron:" in dumped and cron:
        lines = []
        for line in dumped.splitlines(keepends=True):
            if line.startswith("cron:"):
                lines.append(f'cron: "{cron}"\n')
            else:
                lines.append(line)
        dumped = "".join(lines)
    body = content.strip()
    return f"---\n{dumped}---\n\n" + (f"{body}\n" if body else "")


async def _atomic_write(path: anyio.Path, content: str) -> None:
    await path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f"{path.name}.tmp"
    await tmp.write_text(content, encoding="utf-8")
    # replace(), not rename() — os.rename can't overwrite an existing file on Windows.
    await tmp.replace(path)


async def _record_user_approval(task_md: anyio.Path, workspace: str) -> None:
    """Record the schedule this call just wrote as approved by the user.

    Schedules must pass the approval gate (``session/schedule_approval``) before firing, otherwise a
    prepared workspace could run ``fire=tool`` on open. The gate is fail-closed, so a reminder the user
    created must be recorded here or it never fires (the log only shows "not approved").

    This counts as user approval because the tool runs only inside a tool call of the user's own session.
    A file copied into ``schedules/`` by someone else never passes through here.

    The record holds a digest of the content just written, so any later change re-enters the pending state.
    A failure is only logged and does not fail the create; the worst case is waiting for explicit approval.

    Callers: ``create``, and ``patch`` when ``_was_user_approved`` is true. No other path may call this.
    """
    try:
        # Lazy import: tool files are compiled and exec'd on every reload_tools, and this path is rare.
        from psi_agent.session.schedule_approval import (  # noqa: PLC0415
            DECISION_APPROVED,
            ORIGIN_CREATE,
            SOURCE_USER,
            ApprovalStore,
        )
        from psi_agent.session.schedule_registry import ScheduleRegistry  # noqa: PLC0415

        files = await ScheduleRegistry._load_from_dir(Path(str(task_md.parent.parent)))
        schedules = [entry.schedule for path, entry in files.items() if Path(path) == Path(str(task_md))]
        if not schedules:
            return
        store = await ApprovalStore.from_appdata()
        await store.decide(
            workspace=_paths.workspace_dir(workspace),
            agent=_paths.agent_dir(),
            schedules=schedules,
            decision=DECISION_APPROVED,
            source=SOURCE_USER,
            origin=ORIGIN_CREATE,
        )
    except Exception as e:
        logger.warning(f"schedule_manage: could not record approval for {task_md}: {e!r}")


async def _was_user_approved(task_md: anyio.Path, workspace: str) -> bool:
    """Whether the file as it stands now is a plan the user created through this tool.

    ``patch`` may only keep an approval that ``create`` gave this very content. Re-recording an approval for
    whatever ``patch`` wrote would approve a task someone else dropped into ``schedules/``.

    True only when the record has an entry for this name with ``source == "user"`` and
    ``origin == "create"`` (entries from before the marker do not count) and its digest still matches the
    file (``ApprovalStore.is_approved``). Seed entries, hand-edited files, a missing record and any failure
    read as False, so the patched schedule waits like an imported one.
    """
    try:
        from psi_agent.session.schedule_approval import (  # noqa: PLC0415
            ORIGIN_CREATE,
            SOURCE_USER,
            ApprovalStore,
        )
        from psi_agent.session.schedule_registry import ScheduleRegistry  # noqa: PLC0415

        files = await ScheduleRegistry._load_from_dir(Path(str(task_md.parent.parent)))
        schedules = [entry.schedule for path, entry in files.items() if Path(path) == Path(str(task_md))]
        if not schedules:
            return False
        store = await ApprovalStore.from_appdata()
        ws = _paths.workspace_dir(workspace)
        record = await store.record_for(ws)
        entry = record.entries.get(schedules[0].name)
        if not isinstance(entry, dict) or entry.get("source") != SOURCE_USER or entry.get("origin") != ORIGIN_CREATE:
            return False
        return await store.is_approved(workspace=ws, agent=_paths.agent_dir(), schedule=schedules[0])
    except Exception as e:
        logger.warning(f"schedule_manage: could not read approval for {task_md}: {e!r}")
        return False


async def _forget_user_approval(schedule_name: str, workspace: str) -> None:
    """Drop the approval record for a schedule the user just deleted.

    Without TASK.md nothing fires, but a file with the same content put back later would match the old
    digest and run without a new decision.
    """
    try:
        from psi_agent.session.schedule_approval import ApprovalStore  # noqa: PLC0415

        store = await ApprovalStore.from_appdata()
        await store.forget(workspace=_paths.workspace_dir(workspace), name=schedule_name)
    except Exception as e:
        logger.warning(f"schedule_manage: could not drop approval for {schedule_name!r}: {e!r}")


_HOLD_FILE = "HELD.json"
# Wake-up marker the runner polls for (``schedule_registry.RETRY_FILE``). Duplicated on purpose:
# a workspace tool is loaded standalone and must not import kernel modules. Without it a
# one-shot whose ``once_at`` has passed would wait for the cron's next match, a year away.
_RETRY_FILE = "RETRY"
_HOLD_STATUSES = ("failed", "uncertain")


async def _read_hold(task_dir: anyio.Path) -> dict[str, str] | None:
    """The hold the runner left next to a one-shot's TASK.md, or ``None`` when it is not held.

    The runner (``ScheduleRegistry._is_held``) treats the existence of ``HELD.json`` as the hold, whatever it
    contains, so an unreadable or unknown-status file is still a hold (``status`` = ``unknown``). ``reason``
    is shown when present, and ``at`` is the file's mtime (when the fire failed).
    """
    path = task_dir / _HOLD_FILE
    if not await path.is_file():
        return None
    status = "unknown"
    reason = ""
    try:
        data = json.loads(await path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        data = None
    if isinstance(data, dict):
        raw_status = data.get("status")
        if isinstance(raw_status, str) and raw_status in _HOLD_STATUSES:
            status = raw_status
        raw_reason = data.get("reason")
        if isinstance(raw_reason, str):
            reason = raw_reason.strip()
    at = ""
    try:
        stat = await path.stat()
        at = datetime.fromtimestamp(stat.st_mtime, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except OSError:
        pass
    return {"status": status, "reason": reason, "at": at}


def _is_confirmed(value: object) -> bool:
    """True only for the boolean ``True`` or the exact string ``"true"``.

    The flag permits repeating an effect that may already have happened, so non-empty strings such as
    ``"false"`` or ``"0"`` must not count as consent.
    """
    return value is True or value == "true"


def _describe_hold(hold: dict[str, str]) -> str:
    """One line: what state, since when, why, and how to get out of it."""
    status = hold["status"]
    meaning = {
        "failed": "the fire failed before any effect; TASK.md is kept and will not fire again by itself",
        "uncertain": "the fire may already have had an external effect; it will not be retried by itself",
    }.get(status, "the hold file is unreadable; it will not fire again by itself")
    parts = [f"HELD ({status}): {meaning}"]
    if hold["at"]:
        parts.append(f"since {hold['at']}")
    parts.append(f"reason: {hold['reason'] or 'not recorded'}")
    parts.append("retry deliberately with action='retry'" + (", confirm_uncertain=true" if status != "failed" else ""))
    return "; ".join(parts)


async def schedule_manage(
    action: str = "list",
    schedule_name: str = "",
    cron: str = "",
    description: str = "",
    content: str = "",
    once_at: str = "",
    visibility: str = "",
    fire: str = "",
    tool: str = "",
    tool_args: str = "",
    workspace: str = "",
    confirm_uncertain: bool = False,
) -> str:
    """Create, patch, view, list, retry, or delete workspace scheduled tasks.

    Scheduled tasks live in ``schedules/<name>/TASK.md``. Session loads them and
    fires on cron. Use either:

    - **Recurring**: ``action=create`` + ``cron`` (5-field cron), ``run_once: false``.
    - **One-shot**: ``action=create`` + ``once_at`` ('YYYY-MM-DD HH:MM' local time);
      writes a matching cron and ``run_once: true`` so Session deletes the task
      after the first successful fire. **Must** also pass ``fire=tool`` + ``tool`` +
      ``tool_args`` in the same call (prompt-fire one-shots are rejected).

    **Fire modes** (YAML ``fire``):

    - ``fire=prompt`` (default for recurring ``cron`` only): Session injects TASK body;
      LLM may call tools. Not allowed for ``once_at``.
    - ``fire=tool``: Session calls ``tool(**tool_args)`` directly at fire time —
      no LLM. Required for one-shot.

    Do not pass both ``cron`` and ``once_at`` on create.

    **Only reminders created here run.** A ``TASK.md`` that was already in ``schedules/``
    (copied in, or from someone else's folder) is listed but never fires, and ``patch`` does
    not make it fire: its result then ends with "not approved". ``patch`` leaves every field
    you omit unchanged, including ``fire``, ``tool`` and ``tool_args``.

    **Held one-shots**: when a one-shot fails, Session keeps its TASK.md and writes
    ``HELD.json``; it will not fire again by itself, even after a restart. ``list`` tags such
    a task ``held:failed`` or ``held:uncertain`` and ``view`` prints the state, time and reason
    first. ``failed`` means it failed before any effect. ``uncertain`` means the action may
    already have happened (a message may already be sent). ``action=retry`` clears the hold so
    the task fires once on its next tick. Retrying an ``uncertain`` task can repeat the effect,
    so it is refused unless the user has explicitly agreed and you pass
    ``confirm_uncertain=true``. Never set it on your own. ``retry`` approves nothing: a task
    that is not approved (for example one copied into ``schedules/``) stays unapproved after
    a retry and still does not fire.

    中文关键词: 定时任务, 日程, 计划任务, 提醒
    Args:
        action: One of "list", "view", "create", "patch", "retry", or "delete".
        schedule_name: Schedule directory name for view/create/patch/delete.
        cron: Cron expression for recurring create, or to change it on patch.
        description: One-line description used on create/patch.
        content: Optional TASK.md body notes (ignored for tool execution).
        once_at: One-shot fire time — 'YYYY-MM-DD HH:MM' (local) or ISO-8601.
        visibility: ``display`` or ``silent``. Empty means ``display`` on create and
            "leave unchanged" on patch.
        fire: ``prompt`` (LLM turn) or ``tool`` (direct tool call). Empty means
            ``prompt`` on create and "leave unchanged" on patch.
        tool: Tool name when ``fire=tool``. It must be a tool this session has loaded.
        workspace: Whose schedules to operate on. Empty = the calling session's own
            (the normal case). Pass another user's workspace dir when creating a
            schedule **on their behalf** — e.g. a reminder for another person must go
            under their workspace, or the fired tool reads the creator's state and
            acts for the wrong person.
        tool_args: JSON object string of kwargs when ``fire=tool``.
        confirm_uncertain: Only for ``action=retry`` on an ``uncertain`` hold: set true after
            the user explicitly agrees to risk repeating an effect that may already have
            happened. Must be the boolean true (or the string "true"); "false", "0" and any
            other value do not confirm. Ignored for ``failed`` holds.

    Returns:
        A result message, list output, or TASK.md content.
    """
    schedules_dir = _schedules_dir(workspace)
    action = action.strip().lower()

    if err := _validate_visibility(visibility):
        return f"[Error] {err}"
    vis = visibility.strip().casefold() or "display"

    parsed_args, aerr = _parse_tool_args(tool_args)
    if aerr or parsed_args is None:
        return f"[Error] {aerr}"
    fire_mode = fire.strip().casefold() or "prompt"
    if ferr := _validate_fire_tool(fire=fire_mode, tool=tool, tool_args=parsed_args):
        return f"[Error] {ferr}"

    if action == "list":
        if not await schedules_dir.exists():
            return "No schedules found."

        entries: list[str] = []
        async for task_dir in schedules_dir.iterdir():
            if not await task_dir.is_dir() or task_dir.name.startswith("."):
                continue
            task_md = task_dir / "TASK.md"
            if not await task_md.exists():
                continue

            raw = await task_md.read_text(encoding="utf-8", errors="replace")
            header, _body = _parse_header(raw)
            name = header.get("name") or task_dir.name
            desc = header.get("description") or "(no description)"
            cron_expr = header.get("cron") or "(no cron)"
            tags: list[str] = []
            if header.get("created_by") == "agent":
                tags.append("agent")
            if header.get("run_once") in (True, "true", "True", "yes", "1"):
                tags.append("once")
            if str(header.get("fire") or "").casefold() == "tool":
                tags.append(f"tool:{header.get('tool') or '?'}")
            if hold := await _read_hold(task_dir):
                tags.append(f"held:{hold['status']}")
            tag = f" [{', '.join(tags)}]" if tags else ""
            entries.append(f"- {name} [{cron_expr}]{tag}: {desc}")

        return "Schedules:\n" + "\n".join(sorted(entries)) if entries else "No schedules found."

    if action == "view":
        if err := _validate_schedule_name(schedule_name):
            return f"[Error] {err}"
        task_md = schedules_dir / schedule_name / "TASK.md"
        if not await task_md.exists():
            return f"[Error] Schedule not found: {schedule_name!r}"
        text = await task_md.read_text(encoding="utf-8", errors="replace")
        if hold := await _read_hold(task_md.parent):
            return f"[{_describe_hold(hold)}]\n\n{text}"
        return text

    if action == "create":
        if err := _validate_schedule_name(schedule_name):
            return f"[Error] {err}"

        once_raw = once_at.strip()
        cron_raw = cron.strip()
        if once_raw and cron_raw:
            return "[Error] Pass either once_at (one-shot) or cron (recurring), not both."

        run_once = False
        fires_at: datetime | None = None
        if once_raw:
            dt, perr = _parse_once_at(once_raw)
            if perr or dt is None:
                return f"[Error] {perr}"
            cron_raw = _cron_from_once_at(dt)
            run_once = True
            fires_at = dt
        elif not cron_raw:
            return "[Error] Provide cron (recurring) or once_at (one-shot) when creating."

        if err := _validate_cron(cron_raw):
            return f"[Error] {err}"
        # once_at always fire=tool; reject prompt + prose/pseudocode creates.
        if run_once and (cerr := _once_at_requires_tool_fire(fire=fire_mode, tool=tool, tool_args=parsed_args)):
            return f"[Error] {cerr}"
        task_dir = schedules_dir / schedule_name
        if await task_dir.exists():
            return f"[Error] Schedule already exists: {schedule_name!r}. Use action='patch' to update it."

        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        await _atomic_write(
            task_dir / "TASK.md",
            _format_task_document(
                schedule_name=schedule_name,
                cron=cron_raw,
                description=description,
                content=content,
                created_at=now,
                visibility=vis,
                run_once=run_once,
                fire=fire_mode,
                tool=tool,
                tool_args=parsed_args,
            ),
        )
        await _record_user_approval(task_dir / "TASK.md", workspace)
        kind = "one-shot" if run_once else "recurring"
        extra = f", fire={fire_mode!r}"
        if fire_mode == "tool":
            extra += f", tool={tool.strip()!r}"
        if fires_at is not None:
            # Echo the resolved instant with its weekday: the caller supplied an
            # absolute date it had to derive from something like "Monday evening", and
            # this is the one place a wrong derivation is still cheap to catch.
            extra += f", fires at {_describe_instant(fires_at)}"
        return f"Schedule created: {schedule_name!r} ({kind}, cron: {cron_raw!r}, visibility: {vis!r}{extra})"

    if action == "patch":
        if err := _validate_schedule_name(schedule_name):
            return f"[Error] {err}"
        if once_at.strip():
            return "[Error] once_at is only valid on create; delete and recreate for a new one-shot time."
        task_md = schedules_dir / schedule_name / "TASK.md"
        if not await task_md.exists():
            return f"[Error] Schedule not found: {schedule_name!r}"

        raw = await task_md.read_text(encoding="utf-8", errors="replace")
        header, body = _parse_header(raw)
        # Read before the write below changes the digest: "was this approved as it stood".
        keep_approval = await _was_user_approved(task_md, workspace)

        next_cron = cron.strip() or str(header.get("cron") or "")
        if err := _validate_cron(next_cron):
            return f"[Error] {err}"

        prev_once = header.get("run_once", False)
        if isinstance(prev_once, str):
            run_once = prev_once.strip().casefold() in {"1", "true", "yes", "on"}
        else:
            run_once = bool(prev_once)

        next_vis = vis if visibility.strip() else str(header.get("visibility") or "display")
        if next_vis not in {"display", "silent"}:
            next_vis = "display"

        next_fire = fire_mode if fire.strip() else str(header.get("fire") or "prompt")
        next_tool = tool.strip() if tool.strip() else str(header.get("tool") or "")
        if tool_args.strip():
            next_args = parsed_args
        else:
            next_args, prev_err = _stored_tool_args(header.get("tool_args", {}))
            if prev_err:
                return f"[Error] {prev_err}"
        if ferr := _validate_fire_tool(fire=next_fire, tool=next_tool, tool_args=next_args):
            return f"[Error] {ferr}"

        await _atomic_write(
            task_md,
            _format_task_document(
                schedule_name=str(header.get("name") or schedule_name),
                cron=next_cron,
                description=description or str(header.get("description") or ""),
                content=content.strip() or body.strip(),
                created_by=str(header.get("created_by") or "agent"),
                created_at=str(header.get("created_at") or ""),
                updated_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                visibility=next_vis,
                run_once=run_once,
                fire=next_fire,
                tool=next_tool,
                tool_args=next_args,
            ),
        )
        result = f"Schedule patched: {schedule_name!r} (cron: {next_cron!r}, fire: {next_fire!r})"
        if keep_approval:
            # The user created this very plan through ``create``; the patch moved the digest,
            # so carry the approval over to the content just written.
            await _record_user_approval(task_md, workspace)
            return result
        # A patch never approves. This schedule was not created by the user through
        # this tool (or was changed since), and this release has no way to approve such a
        # task, so it stays pending and does not run.
        logger.info(f"schedule_manage: patched {schedule_name!r} without approving it (not created by the user here)")
        return (
            f"{result}. This schedule was not created through schedule_manage, so it is not approved and will not run."
        )

    if action == "retry":
        if err := _validate_schedule_name(schedule_name):
            return f"[Error] {err}"
        task_dir = schedules_dir / schedule_name
        if not await (task_dir / "TASK.md").exists():
            return f"[Error] Schedule not found: {schedule_name!r}"
        hold = await _read_hold(task_dir)
        if hold is None:
            return f"[Error] Schedule {schedule_name!r} is not held; there is nothing to retry."
        # Anything that is not a proven pre-effect ``failed`` (including an unreadable
        # hold file) needs the explicit flag; the safe direction is to refuse.
        if hold["status"] != "failed" and not _is_confirmed(confirm_uncertain):
            return (
                f"[Error] Schedule {schedule_name!r} is held as {hold['status']!r}: its last fire may "
                "already have had an effect, and a retry can repeat it (for example send the "
                "message twice). Ask the user; only if they explicitly agree, call retry again "
                "with confirm_uncertain=true (the boolean true, not 'false' or '0')."
            )
        await (task_dir / _HOLD_FILE).unlink(missing_ok=True)
        # After the hold is gone: the runner that wakes on this marker must find it cleared.
        await (task_dir / _RETRY_FILE).write_text("retry\n", encoding="utf-8")
        logger.info(f"schedule_manage: cleared {hold['status']} hold on {schedule_name!r} (retry)")
        return (
            f"Schedule retry armed: {schedule_name!r} (was {hold['status']}); it will fire once "
            "on its next tick (within about a second, even if its cron is far away), and be held "
            "again if that fails."
        )

    if action == "delete":
        if err := _validate_schedule_name(schedule_name):
            return f"[Error] {err}"
        task_dir = schedules_dir / schedule_name
        task_md = task_dir / "TASK.md"
        if not await task_md.exists():
            return f"[Error] Schedule not found: {schedule_name!r}"

        await task_md.unlink()
        await (task_dir / _RETRY_FILE).unlink(missing_ok=True)
        # Remove the now-empty task directory; ignore if other files remain.
        with suppress(OSError):
            await task_dir.rmdir()
        await _forget_user_approval(schedule_name, workspace)
        return f"Schedule deleted: {schedule_name!r}"

    return "[Error] Unknown action. Use 'list', 'view', 'create', 'patch', 'retry', or 'delete'."
