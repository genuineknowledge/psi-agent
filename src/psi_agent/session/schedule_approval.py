"""Scheduled-task approval — the trust decision a project needs before it runs unattended tools.

**Why (deliberate)**

``{workspace}/schedules`` is *untrusted input*. A folder from someone else can carry
``schedules/*/TASK.md``, and without this gate creating a chat session for that folder
would be enough to run them: ``SchedulerManager.ensure`` spawns the fully-activated scheduler Session, which
starts a runner per entry, which fires ``tool_name(**tool_args)`` at the cron minute --
before the user ever sends a first message. With a general-purpose tool like
``python_run`` in the pack, the project author decides *when and what* code runs under the
user's account. This module holds the decision that has to come first.

**Where the record lives: AppData, not the workspace.** The workspace is the untrusted
side, so a record kept there would let the project ship its own approval
(``{workspace}/.psi/approved.json`` in the tarball) and walk straight through the gate.
It is also kept out of ``state/latest.json``: that snapshot is rewritten from the live
ai/session registries, while an approval outlives any one session -- the user approved
*the plan in this folder*, and closing the chat must not mean approving it again.

**Fail-closed.** Every read failure (missing file, corrupt JSON, unreadable) degrades to
"nothing is approved", which stops runners rather than starting them. A lost approval
costs the user one re-approval; a lost *rejection* would silently re-run.

**Three-way binding: plan x workspace x capability pack.** Any one of them changing
requires a new decision -- see ``ApprovalRecord.matches``.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import anyio
from loguru import logger

from psi_agent._appdata import appdata_schedule_approvals_path, resolve_appdata_root

if TYPE_CHECKING:
    from psi_agent.session.schedule_registry import Schedule

# Decisions persisted per workspace. ``rejected`` is written explicitly rather than left
# absent: "no record" means "never asked", and the watcher would then re-offer a refused
# task every cycle, which is indistinguishable from not having refused it.
DECISION_APPROVED = "approved"
DECISION_REJECTED = "rejected"

# Where the entry came from. ``seed`` marks the agent package's own tasks that
# ``SchedulerManager`` seeded into the deployment-designated seed workspace; ``user``
# marks everything else (``schedule_manage`` writes, project-supplied files).
SOURCE_SEED = "seed"
SOURCE_USER = "user"

# How a ``source=user`` entry came to exist. ``create`` is written only by
# ``schedule_manage create`` (and by ``patch`` carrying over an approval that ``create`` gave
# the same plan), i.e. the user asked for this very reminder in their own chat. Entries
# written before this marker existed carry ``source=user`` and nothing else: the old
# ``patch`` also wrote those on tasks somebody else had dropped into ``schedules/``, so
# they cannot be told apart from a real reminder and are not honoured (see ``matches``).
ORIGIN_CREATE = "create"

_SCHEMA_VERSION = 1


def workspace_key(path: str) -> str:
    """Normalize a workspace/pack path into a stable dict key.

    Matches ``SchedulerManager._workspace_key`` (``normcase`` of the resolved path) so
    ``F:\\A`` and ``f:/a`` cannot be approved twice -- or, worse, approved once and
    gated separately. Resolution is synchronous ``os.path`` work here because this is
    also called from ``is_active`` on the hot path; the async variant in
    ``SchedulerManager`` stays as it is.
    """
    if not path.strip():
        return ""
    return os.path.normcase(os.path.realpath(path))


def plan_digest(schedule: Schedule) -> str:
    """Digest the fields that decide *what runs*, not the bytes of the file.

    ``ScheduleEntry.file_hash`` already hashes raw content, but it is the wrong input for
    a trust decision in both directions: it changes when a comment or a blank line moves
    (which would bounce an approved reminder back to pending for no semantic reason), and
    it says nothing about *which* of the parsed fields moved. The fields below are exactly
    the ones that reach execution -- ``cron`` (when), ``tool``/``tool_args`` (what),
    ``task_content`` (the prose handed to the model on ``fire=prompt``), plus ``run_once``
    and ``visibility`` for what happens afterwards.
    """
    payload = {
        "name": schedule.name,
        "cron": schedule.cron,
        "fire": schedule.fire,
        "tool": schedule.tool_name,
        "tool_args": schedule.tool_args,
        "task_content": schedule.task_content,
        "run_once": schedule.run_once,
        "visibility": schedule.visibility,
    }
    # sort_keys so a reordered YAML mapping is not treated as a new plan; default=str so
    # an exotic tool_args value cannot raise on a security path.
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def describe(schedule: Schedule, *, single_root: bool = False) -> dict[str, Any]:
    """The plan, tool, arguments and timing shown to the user before activation.

    This *is* the "inspect an untrusted folder with restricted tools" path: the kernel
    parses the YAML and reports it, so a user can read what a strange project intends to
    run without any of that project's code executing. Deliberately no runner is started
    and no tool is loaded to produce this.
    """
    # Lazy to break the cycle: ``schedule_registry`` imports this module to reach the
    # gate, so it cannot be imported back at this module's top level.
    from psi_agent.session.schedule_registry import ScheduleRegistry  # noqa: PLC0415

    try:
        next_fire = ScheduleRegistry._seconds_until_next(schedule.cron)
    except Exception:  # an unparseable cron must not break the listing
        next_fire = -1.0
    info: dict[str, Any] = {
        "name": schedule.name,
        "cron": schedule.cron,
        "next_fire_seconds": next_fire,
        "fire": schedule.fire,
        "tool": schedule.tool_name,
        "tool_args": schedule.tool_args,
        "run_once": schedule.run_once,
        "visibility": schedule.visibility,
        "task_path": schedule.task_path,
        "task_content": schedule.task_content[:2000],
        "plan_digest": plan_digest(schedule),
    }
    if single_root:
        # The compatibility mode where the workspace doubles as the capability pack: the
        # project supplies the executable Python *as well as* the schedule that calls it,
        # so approving here is strictly broader than "run the tools I installed".
        info["warning_single_root"] = (
            "This project is its own capability pack (single-root mode): the folder may "
            "supply executable Python tool code in addition to these schedules."
        )
    return info


@dataclass(frozen=True)
class ApprovalRecord:
    """One workspace's decision, bound to a capability pack and per-entry plan digests."""

    decision: str = ""
    agent_key: str = ""
    decided_at: str = ""
    # schedule name -> {"plan_digest": ..., "source": ...}
    entries: dict[str, dict[str, Any]] = field(default_factory=dict)

    def matches(self, *, schedule: Schedule, agent_key: str) -> bool:
        """Whether this record approves *schedule* under capability pack *agent_key*.

        All three legs must hold:

        * **capability pack** -- a pack change is a capability change. The same
          ``tool: python_run`` line is inert in a calendar-only pack and arbitrary code
          execution in the desktop pack, so what the user approved was "this plan *with
          these tools*".
        * **plan contents** -- compared per entry, not per workspace: editing task A must
          not bounce an already-approved task B back to pending, or users learn to click
          through a whole-folder prompt. An entry absent from ``entries`` is a newly
          discovered task and is therefore unapproved.
        * **workspace** -- implicit: the record is looked up by ``workspace_key``, so a
          moved or copied folder has no record at all.
        """
        if self.decision != DECISION_APPROVED:
            return False
        if self.agent_key != agent_key:
            return False
        entry = self.entries.get(schedule.name)
        if not isinstance(entry, dict):
            return False
        if not self._has_trusted_provenance(entry):
            return False
        return entry.get("plan_digest") == plan_digest(schedule)

    @staticmethod
    def _has_trusted_provenance(entry: dict[str, Any]) -> bool:
        """Whether the entry says who approved it in a way this release honours.

        Deliberate: ``source=user`` alone is not enough. This release offers no way to approve a
        task somebody else put in ``schedules/``, yet the old ``schedule_manage patch`` wrote
        ``source=user`` entries for exactly such tasks, and those cannot be told apart from a
        real reminder by their fields. So a user entry counts only with ``origin="create"``
        (written by ``schedule_manage create``). A pre-existing reminder with no ``origin`` is
        held until the user recreates it (or deletes and recreates it); the cost is one
        re-creation, the alternative is keeping a back door open. ``source=seed`` entries are the
        operator's own deployment decision (see ``SchedulerManager._approve_seeded``).
        """
        source = entry.get("source")
        if source == SOURCE_SEED:
            return True
        return source == SOURCE_USER and entry.get("origin") == ORIGIN_CREATE


@dataclass
class ApprovalStore:
    """Reads and writes ``{appdata}/schedule-approvals.json``.

    Sits beside ``ui-prefs.json`` at the AppData root rather than under ``state/``, which
    holds manager snapshots plus a timestamped copy per startup; an approval is neither a
    snapshot nor worth versioning per boot.

    The in-process cache is invalidated by mtime+size so ``is_active`` -- called for every
    entry on every refresh -- does not read the disk each time, while an approval granted
    by another process still takes effect. ``_mtime`` of ``None`` means "never loaded".
    """

    _path: anyio.Path = field(default_factory=lambda: anyio.Path("schedule-approvals.json"))
    _cache: dict[str, ApprovalRecord] = field(default_factory=dict)
    _stamp: tuple[float, int] | None = None

    @classmethod
    async def from_appdata(cls, appdata_root: str = "") -> ApprovalStore:
        """Build a store rooted at *appdata_root* (empty → ``PSI_APPDATA`` / platformdirs)."""
        root = appdata_root.strip() or await resolve_appdata_root()
        return cls(_path=appdata_schedule_approvals_path(root))

    async def _stat_stamp(self) -> tuple[float, int] | None:
        try:
            st = await self._path.stat()
        except OSError:
            return None
        return (st.st_mtime, st.st_size)

    async def _load(self) -> dict[str, ApprovalRecord]:
        """Whole-file read, cached by mtime+size. Any failure yields no approvals.

        Fail-closed on purpose: a corrupt file must not be read as "everything is
        allowed". The cost of being wrong here is that the user re-approves a task.
        """
        stamp = await self._stat_stamp()
        if stamp is None:
            self._cache, self._stamp = {}, None
            return self._cache
        if self._stamp == stamp:
            return self._cache

        records: dict[str, ApprovalRecord] = {}
        try:
            raw = await self._path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except FileNotFoundError:
            data = {}
        except (OSError, json.JSONDecodeError) as e:
            logger.warning(f"Schedule approvals {self._path} unreadable ({e!r}); treating all schedules as unapproved")
            data = {}
        if isinstance(data, dict):
            workspaces = data.get("workspaces")
            if isinstance(workspaces, dict):
                for key, blob in workspaces.items():
                    if not isinstance(blob, dict):
                        continue
                    entries = blob.get("entries")
                    records[key] = ApprovalRecord(
                        decision=str(blob.get("decision") or ""),
                        agent_key=str(blob.get("agent_key") or ""),
                        decided_at=str(blob.get("decided_at") or ""),
                        entries=dict(entries) if isinstance(entries, dict) else {},
                    )
        self._cache, self._stamp = records, stamp
        return records

    async def record_for(self, workspace: str) -> ApprovalRecord:
        """The decision recorded for *workspace* (empty record when never decided)."""
        records = await self._load()
        return records.get(workspace_key(workspace), ApprovalRecord())

    async def is_approved(self, *, workspace: str, agent: str, schedule: Schedule) -> bool:
        """Whether *schedule* may fire — the single predicate both gate layers call."""
        record = await self.record_for(workspace)
        return record.matches(schedule=schedule, agent_key=workspace_key(agent or workspace))

    async def _write(self, records: dict[str, ApprovalRecord]) -> None:
        """Atomic replace — a half-written approvals file must not read as a grant.

        Temp file in the same directory then ``replace``: a concurrent approval from
        another session can lose the race and be re-applied, but no reader ever sees a
        truncated file (which, being unparseable, would fail closed anyway).
        """
        payload = {
            "version": _SCHEMA_VERSION,
            "workspaces": {
                key: {
                    "decision": rec.decision,
                    "agent_key": rec.agent_key,
                    "decided_at": rec.decided_at,
                    "entries": rec.entries,
                }
                for key, rec in records.items()
            },
        }
        await self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(self._path.name + f".tmp{os.getpid()}")
        await tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        await tmp.replace(self._path)
        self._cache, self._stamp = records, await self._stat_stamp()

    async def decide(
        self,
        *,
        workspace: str,
        agent: str,
        schedules: list[Schedule],
        decision: str,
        source: str = SOURCE_USER,
        origin: str = "",
    ) -> None:
        """Record *decision* for *schedules* under (*workspace*, *agent*).

        Merges into any existing record for the workspace so approving a newly discovered
        task does not drop the decisions already made for its siblings. A capability-pack
        change replaces the record wholesale -- the previous entries were approved against
        a different tool set and must not survive the swap.
        """
        if decision not in {DECISION_APPROVED, DECISION_REJECTED}:
            raise ValueError(f"Unknown decision {decision!r}")
        key = workspace_key(workspace)
        if not key:
            return
        agent_key = workspace_key(agent or workspace)
        records = dict(await self._load())
        previous = records.get(key)
        entries: dict[str, dict[str, Any]] = {}
        if previous is not None and previous.agent_key == agent_key and previous.decision == decision:
            entries = dict(previous.entries)
        for schedule in schedules:
            entries[schedule.name] = {"plan_digest": plan_digest(schedule), "source": source}
            if origin:
                entries[schedule.name]["origin"] = origin
        records[key] = ApprovalRecord(
            decision=decision,
            agent_key=agent_key,
            decided_at=datetime.now(UTC).isoformat(),
            entries=entries,
        )
        await self._write(records)
        logger.info(
            f"Schedule approval: {decision} for {len(schedules)} entry(ies) in {workspace!r} "
            f"(pack={agent or workspace!r}, source={source})"
        )

    async def forget(self, *, workspace: str, name: str) -> None:
        """Drop the decision for a single entry, leaving its siblings alone.

        Called when a schedule is deleted. The stale entry would not fire by itself -- a
        name with no ``TASK.md`` behind it has no runner -- but leaving it behind means a
        file with byte-identical content dropped back into ``schedules/`` later would match
        the old digest and start firing with no new decision. Deleting is also the clearest
        statement that the user no longer wants this one, so the record should not outlive
        it.
        """
        key = workspace_key(workspace)
        records = dict(await self._load())
        previous = records.get(key)
        if previous is None or name not in previous.entries:
            return
        entries = {n: e for n, e in previous.entries.items() if n != name}
        if entries:
            records[key] = replace(previous, entries=entries)
        else:
            records.pop(key, None)
        await self._write(records)
        logger.info(f"Schedule approval forgotten: {name!r} in {workspace!r}")

    async def revoke(self, *, workspace: str) -> None:
        """Drop the whole decision for *workspace* — everything returns to unapproved."""
        key = workspace_key(workspace)
        records = dict(await self._load())
        if records.pop(key, None) is None:
            return
        await self._write(records)
        logger.info(f"Schedule approval revoked for {workspace!r}")
