import { useState } from "react";
import { Check, ChevronRight } from "lucide-react";
import type { TaskStep } from "./model";
import { useI18n } from "../i18n";

/**
 * Standalone collapsible panel below the chat messages and above the input.
 * With a todo list it shows the execution steps for the task; without one the caller hides it.
 */
export function ExecutionStepsPanel({
  steps,
}: {
  steps: TaskStep[];
}) {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);

  return (
    <section className={`execution-steps-panel${open ? " is-open" : ""}`} aria-label={t("steps.execution")}>
      <button
        type="button"
        className="execution-steps-toggle"
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
      >
        <ChevronRight size={14} className="execution-steps-chevron" aria-hidden />
        <span className="execution-steps-title">{t("steps.execution")}</span>
        <em>
          {steps.length > 0 ? t("steps.count", { count: steps.length }) : t("steps.none")}
        </em>
      </button>
      <div className="execution-steps-body" role="list" aria-label={t("steps.listAria")} aria-live="polite">
        {steps.length > 0 ? (
          steps.map((step, index) => (
            <div className={`execution-steps-card ${step.state}`} role="listitem" key={`${index}-${step.label}`}>
              <div className="execution-steps-main">
                <span className="execution-steps-name">{step.label}</span>
                {step.detail?.trim() ? <em className="execution-steps-detail">{step.detail.trim()}</em> : null}
              </div>
              <span className="execution-steps-check" aria-hidden="true">
                {step.state === "done" ? <Check size={12} /> : null}
              </span>
            </div>
          ))
        ) : (
          <div className="execution-steps-empty">{t("steps.empty")}</div>
        )}
      </div>
    </section>
  );
}
