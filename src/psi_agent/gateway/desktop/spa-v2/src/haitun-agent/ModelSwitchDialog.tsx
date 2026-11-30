import { createPortal } from 'react-dom'
import { useI18n } from '../i18n'
import type { Recipient } from '../services/api'

type Props = {
  show: boolean
  /** ``rebind``: the task's model is gone and another one takes over. ``changed``: the
   *  backend is still there but now sends to a different set of receivers. ``fresh-changed``:
   *  a clean-start task's receivers moved after the user confirmed; it has no history, so no count. */
  reason?: 'rebind' | 'changed' | 'fresh-changed'
  /** The pool or the Gateway moved while the user was deciding: this is a second look. */
  stale?: boolean
  /** Who has received the conversation so far. */
  current: Recipient[]
  /** Who receives it from the next turn on. */
  next: Recipient[]
  /** Rows of history (user, assistant and tool rows) that would be resent. */
  historyMessages: number
  /** Switch the model and keep the conversation. */
  onContinue: () => void
  /** Open an empty task on the new model; the old task is left as it is. */
  onFreshStart: () => void
  onCancel: () => void
}

/**
 * Shown before a task's conversation is moved to a different model. States who
 * receives it, that the earlier messages and tool output go along, and offers a
 * clean-context start. With no history there is nothing to reuse, so it stays
 * closed. It shows hostnames only: the Gateway never sends a key or a full URL.
 */
export default function ModelSwitchDialog({
  show,
  reason = 'rebind',
  stale = false,
  current,
  next,
  historyMessages,
  onContinue,
  onFreshStart,
  onCancel,
}: Props) {
  const { t } = useI18n()
  // Nothing to reuse and nothing changed = nothing to say. A clean start whose receivers moved
  // has no history but must still be shown.
  if (!show || (historyMessages <= 0 && reason !== 'fresh-changed') || typeof document === 'undefined') return null

  const row = (r: Recipient, i: number) => (
    <li key={`${r.role}-${r.host}-${r.label}-${i}`} className="model-switch-recipient">
      <span className="model-switch-role">{t(`modelSwitch.role.${r.role}`)}</span>
      <span className="model-switch-label">{r.label || r.model}</span>
      {r.host ? <span className="model-switch-host">{r.host}</span> : null}
    </li>
  )

  return createPortal(
    <div
      className="hub-dialog-layer model-switch-layer"
      role="dialog"
      aria-modal="true"
      aria-labelledby="model-switch-title"
      aria-describedby="model-switch-body"
    >
      <div className="hub-dialog-backdrop" aria-hidden="true" />
      <div className="hub-dialog model-switch-dialog">
        <div className="hub-dialog-body">
          <p id="model-switch-title" className="model-switch-title">
            {t(reason === 'rebind' ? 'modelSwitch.title' : 'modelSwitch.titleChanged')}
          </p>
          {stale ? <p className="model-switch-text">{t('modelSwitch.staleNotice')}</p> : null}
          <p id="model-switch-body" className="model-switch-text">
            {reason === 'fresh-changed'
              ? t('modelSwitch.bodyFreshChanged')
              : t(reason === 'changed' ? 'modelSwitch.bodyChanged' : 'modelSwitch.body', { count: historyMessages })}
          </p>
          <p className="model-switch-heading">{t('modelSwitch.nextHeading')}</p>
          <ul className="model-switch-list">{next.map(row)}</ul>
          {current.length > 0 ? (
            <>
              <p className="model-switch-heading">{t('modelSwitch.currentHeading')}</p>
              <ul className="model-switch-list muted">{current.map(row)}</ul>
            </>
          ) : null}
          <p className="model-switch-text">{t('modelSwitch.freshHint')}</p>
        </div>
        <footer className="hub-dialog-actions">
          <button type="button" className="hub-btn ghost" onClick={onCancel}>
            {t('modelSwitch.cancel')}
          </button>
          <button type="button" className="hub-btn ghost" onClick={onFreshStart}>
            {t('modelSwitch.fresh')}
          </button>
          <button type="button" className="hub-btn primary" onClick={onContinue}>
            {t('modelSwitch.continue')}
          </button>
        </footer>
      </div>
    </div>,
    document.body,
  )
}
