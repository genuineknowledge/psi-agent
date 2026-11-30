import type { PendingQuestion } from "../services/api";
import type { Task } from "./model";

/**
 * Shared inbox signals for overview metrics + sidebar topline.
 *
 * **pending**: tasks with `status === "attention"`, which `sessionToTask` sets when
 * `GET /sessions` returns non-empty `attentions`. Each waiting question is one row in the list
 * (`pendingEntries`), so the count is by rows, not tasks.
 */
export type TaskSignalKind = "working" | "pending" | "deliveries";

export function filterTasksBySignal(tasks: Task[], kind: TaskSignalKind): Task[] {
  switch (kind) {
    case "working":
      return tasks.filter((task) => task.status === "working" || task.status === "continuous");
    case "pending":
      return tasks.filter((task) => task.status === "attention");
    case "deliveries":
      return tasks.filter((task) => task.newDeliverables.length > 0);
  }
}

/** Why a pending question cannot be answered from the list right now. */
export type BlockReason = "no-usable-session" | "open-original-task";

/** One row of the 「待您处理」 (needs your action) list. */
export type PendingEntry =
  | {
      kind: "question";
      /** The session an answer is sent to (the first candidate when `blocked`). */
      task: Task;
      item: PendingQuestion;
      /** Set when no session can safely take the answer from the list. */
      blocked?: BlockReason;
    }
  | { kind: "task"; task: Task };

/**
 * Which session an answer for *item* goes to, or why none can take it.
 *
 * Questions are read per workspace, so every session opened on that workspace carries the
 * same ones, and any of them can reach the run (it lives in the workspace). But not every
 * session can take the turn: the Gateway refuses one whose recorded pack is gone, and a pack
 * may not ship `run_method_resume`. A session counts as having the tool only on evidence,
 * never by guess:
 *
 * - it started the run (`origin_session_id`): its pack ran `run_method`, so it has the tool
 *   by construction, provided the pack still exists;
 * - it runs the pack the run started under (`agentId` equals `origin_agent`) **and** the
 *   Gateway reports the live session has the tool loaded (`methodResume === true`);
 * - for a run that records no provenance (written before it existed), the only usable
 *   session on the workspace, **and** only when the Gateway confirms it has the tool.
 *   Without that confirmation (the tool is missing, or the Gateway could not ask), nothing
 *   says this session's pack is the one that provides the method skill, so the row is blocked.
 *
 * Order: origin session; same-pack session with the tool; the lone confirmed session of a
 * legacy run. Otherwise nobody, and the row says why: `open-original-task` when the run is
 * legacy and could not be matched safely (the user opens the task that started it),
 * `no-usable-session` when it records where it started and no usable session matches.
 */
export function pickAnswerTarget(
  item: PendingQuestion,
  candidates: Task[],
): { task: Task; blocked?: BlockReason } {
  const usable = candidates.filter((task) => !task.agentMissing);
  const origin = candidates.find((task) => task.id === item.origin_session_id);
  if (origin && !origin.agentMissing) return { task: origin };
  if (item.origin_agent) {
    const samePack = usable.find((task) => task.agentId === item.origin_agent && task.methodResume === true);
    if (samePack) return { task: samePack };
  }
  const hasProvenance = Boolean(item.origin_session_id || item.origin_agent);
  if (!hasProvenance) {
    if (usable.length === 1 && usable[0].methodResume === true) return { task: usable[0] };
    if (usable.length > 0) return { task: candidates[0], blocked: "open-original-task" };
  }
  return { task: candidates[0], blocked: "no-usable-session" };
}

/**
 * Rows for the pending list: one per waiting Method question, plus one row for an attention
 * task that has no question (e.g. its capability pack is missing).
 *
 * Deliberate: `attentions` is read per workspace, so sessions that share a workspace carry the
 * same questions. Rows are de-duplicated **within a workspace** on `run_id`+`request_id` and
 * each is bound to one answering session by `pickAnswerTarget`, not to whichever session
 * happens to be first in the list. Identical question ids on different workspaces are
 * different rows.
 */
export function pendingEntries(tasks: Task[]): PendingEntry[] {
  const entries: PendingEntry[] = [];
  const groups = new Map<string, Task[]>();
  for (const task of tasks) {
    if (!task.attentions?.length) continue;
    const key = task.workspace ?? `session:${task.id}`;
    groups.set(key, [...(groups.get(key) ?? []), task]);
  }
  const emitted = new Set<string>();
  for (const task of tasks) {
    if (!task.attentions?.length) {
      if (task.status === "attention") entries.push({ kind: "task", task });
      continue;
    }
    const workspaceKey = task.workspace ?? `session:${task.id}`;
    if (emitted.has(workspaceKey)) continue;
    emitted.add(workspaceKey);
    const candidates = groups.get(workspaceKey) ?? [task];
    const seen = new Set<string>();
    for (const candidate of candidates) {
      for (const item of candidate.attentions ?? []) {
        const key = `${item.run_id}|${item.request_id}`;
        if (seen.has(key)) continue;
        seen.add(key);
        entries.push({ kind: "question", item, ...pickAnswerTarget(item, candidates) });
      }
    }
  }
  return entries;
}
