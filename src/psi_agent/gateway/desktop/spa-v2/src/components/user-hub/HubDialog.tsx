import type { ReactNode } from 'react'
import { ChevronLeft, X } from 'lucide-react'
import { useI18n } from '../../i18n'

type Props = {
  show: boolean
  title: ReactNode
  width?: number
  onClose: () => void
  children: ReactNode
  actions?: ReactNode
  /** When set, show a back arrow left of the title (for sub-screens). */
  onBack?: () => void
  /**
   * Hide the close button and ignore backdrop clicks. Used while finishing account creation, which must not be
   * interrupted, or a verified but uncreated account is left dangling.
   */
  blocking?: boolean
}

/** Simple modal shell. */
export default function HubDialog({
  show,
  title,
  width = 480,
  onClose,
  children,
  actions,
  onBack,
  blocking = false,
}: Props) {
  const { t } = useI18n();
  if (!show) return null
  return (
    <div className="hub-dialog-layer" role="dialog" aria-modal="true">
      {/* When blocking, the backdrop is not a close control: an aria-label would make screen readers
          announce a close action that does nothing. It is an aria-hidden decoration instead. */}
      {blocking ? (
        <div className="hub-dialog-backdrop" aria-hidden="true" />
      ) : (
        <button type="button" className="hub-dialog-backdrop" aria-label={t('app.close')} onClick={onClose} />
      )}
      <div className="hub-dialog" style={{ width: `min(${width}px, 94vw)` }}>
        <header className="hub-dialog-header">
          {onBack ? (
            <button type="button" className="hub-dialog-close" onClick={onBack} aria-label={t('auth.back')}>
              <ChevronLeft size={18} />
            </button>
          ) : null}
          <div className="hub-dialog-title" style={onBack ? { flex: 1 } : undefined}>
            {title}
          </div>
          {blocking ? null : (
            <button type="button" className="hub-dialog-close" onClick={onClose} aria-label={t('app.close')}>
              <X size={18} />
            </button>
          )}
        </header>
        <div className="hub-dialog-body">{children}</div>
        {actions ? <footer className="hub-dialog-actions">{actions}</footer> : null}
      </div>
    </div>
  )
}
