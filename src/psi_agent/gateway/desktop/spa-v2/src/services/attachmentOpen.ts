import { WorkspaceFileError } from './api'
import type { TranslateFn } from '../i18n'

/** Why a reopened attachment cannot be shown. Each maps to one i18n sentence. */
export type AttachmentOpenReason = 'changed' | 'missing' | 'tooLarge' | 'unverifiable' | 'forbidden'

/**
 * The reason a failed ``GET /workspace/file`` should be explained to the user, or
 * ``null`` when the failure is not one of the known file states (network, timeout,
 * server error): those keep their own message.
 *
 * Uses the same ``WorkspaceFileError`` codes as the retry flow; a bare 404 with no
 * code (a workspace file that was moved away) and a 413 are told apart by status.
 */
export function attachmentOpenReason(error: unknown): AttachmentOpenReason | null {
  if (!(error instanceof WorkspaceFileError)) return null
  if (error.code === 'upload_changed') return 'changed'
  if (error.code === 'upload_missing' || error.status === 404) return 'missing'
  if (error.code === 'upload_unverifiable') return 'unverifiable'
  if (error.status === 413) return 'tooLarge'
  if (error.code === 'forbidden') return 'forbidden'
  return null
}

/** The sentence shown in the preview drawer for *error*, or ``null`` when it has no known reason. */
export function attachmentOpenMessage(error: unknown, name: string, t: TranslateFn): string | null {
  const reason = attachmentOpenReason(error)
  return reason ? t(`chat.attachmentUnresolved.open.${reason}`, { name }) : null
}
