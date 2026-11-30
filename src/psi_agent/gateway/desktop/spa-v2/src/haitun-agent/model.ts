import type { LucideIcon } from "lucide-react";
import type { PendingQuestion } from "../services/api";

export type TaskStatus = "working" | "attention" | "completed" | "continuous";
export type DeliveryState = "none" | "generating" | "ready" | "saved";

/** Upper-level card lifecycle — see ``taskProgress.resolveTaskProgress``. */
export type TaskPhase = "advance" | "deliver" | "done";

export type TaskStep = {
  label: string;
  state: "done" | "working" | "waiting";
  /** Secondary text (e.g. current todo content under ``2/5``). */
  detail?: string;
};

export type TaskTodoItem = {
  id: string;
  content: string;
  status: string;
};

export type Task = {
  id: string;
  title: string;
  shortTitle: string;
  category: string;
  summary: string;
  /** 0–100 from todo completed/total, or 100 when done; ignore when ``progressIndeterminate``. */
  progress: number;
  /** No todo list + in-flight — pulse UI, do not show a fake %. */
  progressIndeterminate?: boolean;
  /** Corner text when ``hasTodoTrack`` (e.g. ``2/5``). */
  progressLabel?: string;
  /** Session has an active todo list — sidebar shows real steps / N/M. */
  hasTodoTrack?: boolean;
  status: TaskStatus;
  statusLabel: string;
  eta: string;
  updated: string;
  accent: string;
  /** All deliverables generated in this session (survives refresh via history ``sends``). */
  deliverables: string[];
  /** Unacknowledged new deliverables (chest gold); cleared when the user opens the chest to view them. */
  newDeliverables: string[];
  /** Basename → absolute/relative path from ``[SEND:]`` (for reload preview). */
  deliverablePaths: Record<string, string>;
  deliveryState: DeliveryState;
  steps: TaskStep[];
  /** Layer-1 phase from ``applyTaskProgress`` (advance / deliver / done). */
  phase?: TaskPhase;
  /** True after a successful agent turn (or history rehydrate with a reply). */
  turnSettled?: boolean;
  /** Last fetched workspace todos — feed for phase resolver. */
  todoItems?: TaskTodoItem[];
  /** Method questions waiting on this session's workspace, oldest first. */
  attentions?: PendingQuestion[];
  /** Workspace this session was opened on. Questions are read per workspace. */
  workspace?: string;
  /** Resolved capability pack path this session runs; compared with a run's `origin_agent`. */
  agentId?: string;
  /**
   * The live session has the `run_method_resume` tool loaded (from the Gateway). `undefined`
   * means it could not be verified (an older Gateway, or no live session to ask), which is
   * not the same as `false`.
   */
  methodResume?: boolean;
  /** Recorded capability pack is gone: the Gateway refuses chat turns for this session. */
  agentMissing?: boolean;
};

export type ChatFile = {
  name: string
  /** Base64 payload (with or without data-URL prefix). Empty after history rehydrate until lazy-loaded. */
  data: string
  /** Disk path from ``[SEND:]`` — used to reload preview after refresh. */
  path?: string
  /** Loaded from a legacy path-only upload record: no digest, so the original cannot be verified. */
  unverified?: boolean
}

export type MessageFeedback = "up" | "down" | "";

/** Why a user turn failed (parity with spa v1 `failedReason`). */
export type FailedReason = "error" | "stopped" | "incomplete";

/**
 * One move a failed/stopped turn already made (from Session
 * ``turn_effects``). ``uncertain`` means the UI must ask the user to reconcile
 * before a retry repeats it.
 */
export type TurnEffect = {
  tool: string;
  kind: string;
  category: string;
  text: string;
  certainty: "confirmed" | "uncertain";
  destination: string;
  receipt_id: string;
  count: number;
};

/** An attachment named by upload id, so Retry survives a refresh. */
export type RetryAttachment = {
  upload_id: string;
  name: string;
  path: string;
};

/** Editable draft for retrying a failed/stopped turn. */
export type RetryDraft = {
  text: string;
  attachments: RetryAttachment[];
  /** A legacy/path-only attachment could not be resolved; ask the user to pick it. */
  needs_reselect: boolean;
};

export type ChatMessage = {
  role: "agent" | "user";
  text: string;
  /**
   * Live-only: concatenated step-between prose (sealed on each tool_call).
   * Shown as a temporary bubble under the process log; cleared when the turn
   * settles — not kept in ``processNotes`` / tools disclosures.
   */
  interimText?: string;
  files?: ChatFile[];
  /**
   * Thinking prose for this assistant turn (may still contain live SSE tool markers;
   * display strips them). History refresh uses prose-only ``reasoning`` plus ``tools``.
   */
  reasoning?: string;
  /**
   * Cursor-style tool activity one-liners for this turn (from the live progress log
   * and/or the history ``tools`` projection). Rendered separately from the thinking label.
   */
  tools?: string[];
  /** ISO-8601 UTC from Session JSONL ``created_at`` (or live optimistic stamp). */
  createdAt?: string;
  /** Whole-turn wall ms from Session ``thinking_ms`` (the Cursor-style "thought for Ns" label). */
  thinkingMs?: number;
  /** Local-only: like / dislike on agent replies (spa v1 parity). */
  feedback?: MessageFeedback;
  /** User turn did not get a complete agent reply. */
  failed?: boolean;
  failedReason?: FailedReason;
  /** Structured record of what this failed/stopped turn already did. */
  effects?: TurnEffect[];
  /** Editable retry draft, including upload-id attachments. */
  retryDraft?: RetryDraft;
  /** Agent reply was aborted mid-stream. */
  stopped?: boolean;
};

export type SidebarPanel = "working" | "pending" | "deliveries" | "history" | null;
export type MainView = "workspace" | "new-task" | "templates";

export type TaskTemplate = {
  id: string;
  title: string;
  category: string;
  description: string;
  starterPrompt: string;
  deliverables: string[];
  cadence: string;
  icon: LucideIcon;
};

export type CardTransition = {
  from: number;
  direction: "next" | "previous";
  token: number;
  fromExpanded: boolean;
};

export type FocusHistoryItem = {
  id: string;
  kind: "status" | "attention" | "delivery" | "update" | "conversation" | "segment";
  title: string;
  detail: string;
  time: string;
  /** When kind=segment: todo segment id, or ``live`` for current checklist. */
  segmentId?: string;
};

