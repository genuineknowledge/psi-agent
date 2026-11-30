import { useState } from 'react'
import HubDialog from '../components/user-hub/HubDialog'
import { useI18n } from '../i18n'
import type { ApprovalRequest } from '../services/chatStream'

type Props = {
  request: ApprovalRequest | null
  onAnswer: (approve: boolean) => Promise<void> | void
}

/**
 * Asks the user before a tool with an ``ask`` rule runs. The Session waits until it is
 * answered; closing the dialog declines, so nothing runs without an explicit yes.
 */
export function ToolApprovalDialog({ request, onAnswer }: Props) {
  const { t } = useI18n()
  const [busy, setBusy] = useState(false)
  if (!request) return null
  const answer = async (approve: boolean) => {
    if (busy) return
    setBusy(true)
    try {
      await onAnswer(approve)
    } finally {
      setBusy(false)
    }
  }
  const args = JSON.stringify(request.args, null, 2)

  return (
    <HubDialog
      show
      title={t('approval.title')}
      width={520}
      onClose={() => void answer(false)}
      actions={
        <>
          <button type="button" className="hub-btn ghost" disabled={busy} onClick={() => void answer(false)}>
            {t('approval.deny')}
          </button>
          <button type="button" className="hub-btn primary" disabled={busy} onClick={() => void answer(true)}>
            {t('approval.allow')}
          </button>
        </>
      }
    >
      <p className="hub-approval-intro">{t('approval.intro', { tool: request.tool })}</p>
      {args !== '{}' ? <pre className="hub-approval-args">{args}</pre> : null}
      <p className="hub-approval-hint">{t('approval.hint')}</p>
    </HubDialog>
  )
}
