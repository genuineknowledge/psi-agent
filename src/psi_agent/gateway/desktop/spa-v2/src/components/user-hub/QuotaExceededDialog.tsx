import { createPortal } from 'react-dom'
import { useI18n } from '../../i18n'

type Props = {
  show: boolean
  onClose: () => void
}

/**
 * Centered notice when the cloud free-model quota is exhausted (402
 * ``free_quota_exceeded``). Deliberately informational only: no retry, no model
 * switch, no automatic key fallback — those are the user's decisions, made in
 * the model pool.
 */
export default function QuotaExceededDialog({ show, onClose }: Props) {
  const { t } = useI18n()
  if (!show || typeof document === 'undefined') return null

  return createPortal(
    <div
      className="hub-dialog-layer hub-auth-expired-layer"
      role="dialog"
      aria-modal="true"
      aria-labelledby="quota-exceeded-title"
      aria-describedby="quota-exceeded-body"
    >
      <div className="hub-dialog-backdrop hub-auth-expired-backdrop" aria-hidden="true" />
      <div className="hub-dialog hub-auth-expired-dialog">
        <div className="hub-dialog-body">
          <p id="quota-exceeded-title" className="hub-auth-expired-title">
            {t('quota.exceededTitle')}
          </p>
          <p id="quota-exceeded-body" className="hub-auth-expired-text">
            {t('quota.exceededBody')}
          </p>
        </div>
        <footer className="hub-dialog-actions">
          <button
            type="button"
            className="hub-btn primary hub-auth-expired-cta hub-quota-exceeded-cta"
            onClick={onClose}
          >
            {t('quota.exceededOk')}
          </button>
        </footer>
      </div>
    </div>,
    document.body,
  )
}
