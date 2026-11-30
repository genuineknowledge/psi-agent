import { AlertCircle } from "lucide-react";
import { useState } from "react";
import { useI18n } from "../i18n";
import { buildPendingAnswerMessage } from "../services/sessionBridge";
import type { Task } from "./model";
import { pendingEntries } from "./taskSignals";

/**
 * The 「待您处理」 (needs your action) list: one row per waiting Method question, click to answer.
 * Answers use no new route: the caller sends the body from `buildPendingAnswerMessage` as a normal chat message.
 */
export function PendingList({
  tasks,
  busyTaskIds = [],
  onAnswer,
  onOpenTask,
}: {
  tasks: Task[];
  /** Sessions with a turn running; answering is held until the turn ends. */
  busyTaskIds?: string[];
  onAnswer: (task: Task, message: string) => void;
  onOpenTask?: (task: Task) => void;
}) {
  const { t } = useI18n();
  const [openKey, setOpenKey] = useState<string | null>(null);
  const [drafts, setDrafts] = useState<Record<string, string>>({});

  return (
    <>
      {pendingEntries(tasks).map((entry) => {
        if (entry.kind === "task") {
          return (
            <div className="pending-item" data-testid="pending-item" key={`task:${entry.task.id}`}>
              <button type="button" className="pending-open" onClick={() => onOpenTask?.(entry.task)}>
                <span className="mini-alert"><AlertCircle size={13} /></span>
                <span className="pending-text">
                  <strong>{entry.task.title}</strong>
                  <span>{entry.task.summary}</span>
                </span>
              </button>
            </div>
          );
        }
        const { task, item, blocked } = entry;
        const key = `${task.workspace ?? task.id}|${item.run_id}|${item.request_id}`;
        const open = openKey === key;
        const draft = drafts[key] ?? "";
        const busy = busyTaskIds.includes(task.id);
        const canSubmit = draft.trim() !== "" && !busy && !blocked;
        const blockedText = blocked === "open-original-task" ? t("pending.openOriginal") : t("pending.blocked");
        return (
          <div className={`pending-item${open ? " open" : ""}`} data-testid="pending-item" key={key}>
            <button
              type="button"
              className="pending-open"
              aria-expanded={open}
              onClick={() => setOpenKey(open ? null : key)}
            >
              <span className="mini-alert"><AlertCircle size={13} /></span>
              <span className="pending-text">
                <strong>{task.title}</strong>
                <span>{item.question}</span>
              </span>
            </button>
            {open ? (
              <form
                className="pending-answer"
                onSubmit={(event) => {
                  event.preventDefault();
                  if (!canSubmit) return;
                  onAnswer(task, buildPendingAnswerMessage(item, draft));
                  setDrafts((current) => {
                    const next = { ...current };
                    delete next[key];
                    return next;
                  });
                  setOpenKey(null);
                }}
              >
                <textarea
                  rows={2}
                  value={draft}
                  placeholder={t("pending.answerPlaceholder")}
                  aria-label={t("pending.answerAria", { question: item.question })}
                  onChange={(event) => setDrafts((current) => ({ ...current, [key]: event.target.value }))}
                />
                {blocked ? <p className="pending-hint">{blockedText}</p> : null}
                {busy && !blocked ? <p className="pending-hint">{t("pending.busy")}</p> : null}
                <button type="submit" disabled={!canSubmit}>{t("pending.submit")}</button>
              </form>
            ) : null}
          </div>
        );
      })}
    </>
  );
}
