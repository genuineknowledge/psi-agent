import HubDialog from '../components/user-hub/HubDialog'
import { useI18n } from '../i18n'
import type { TurnEffect } from './model'

type Props = {
  show: boolean
  effects: TurnEffect[]
  onContinue: () => void
  onCancel: () => void
}

/**
 * Shown before a failed or stopped turn is retried. Lists what the turn
 * already did, with destination and receipt when the effect has one, and whether
 * each result is confirmed or unknown.
 *
 * Presentational only: opening, cancelling and closing it send nothing. The
 * caller reads attachments and restores the draft in ``onContinue`` and not before.
 */
export function RetryReconcileDialog({ show, effects, onContinue, onCancel }: Props) {
  const { t } = useI18n()
  if (!show) return null
  const hasUncertain = effects.some((effect) => effect.certainty === 'uncertain')

  return (
    <HubDialog
      show
      title={t('chat.reconcile.title')}
      width={520}
      onClose={onCancel}
      actions={
        <>
          <button type="button" className="hub-btn ghost" onClick={onCancel}>
            {t('chat.reconcile.cancel')}
          </button>
          <button type="button" className="hub-btn primary" onClick={onContinue}>
            {t('chat.reconcile.continue')}
          </button>
        </>
      }
    >
      <p className="hub-reconcile-intro">{t('chat.reconcile.intro')}</p>
      <ul className="hub-reconcile-list">
        {effects.map((effect, index) => (
          <li key={`${effect.tool}-${index}`} className="hub-reconcile-item">
            <div className="hub-reconcile-head">
              <span className="hub-reconcile-text">{effect.text}</span>
              <span className={`hub-reconcile-badge ${effect.certainty}`}>
                {t(effect.certainty === 'uncertain' ? 'chat.reconcile.uncertain' : 'chat.reconcile.confirmed')}
              </span>
            </div>
            {effect.destination ? (
              <div className="hub-reconcile-meta">
                {t('chat.reconcile.destination')}: {effect.destination}
              </div>
            ) : null}
            {effect.receipt_id ? (
              <div className="hub-reconcile-meta">
                {t('chat.reconcile.receipt')}: {effect.receipt_id}
              </div>
            ) : null}
          </li>
        ))}
      </ul>
      {hasUncertain ? <p className="hub-reconcile-hint">{t('chat.reconcile.uncertainHint')}</p> : null}
    </HubDialog>
  )
}
