import type { RetryDraft } from '../haitun-agent/model'
import { WorkspaceFileError, type readWorkspaceFile } from './api'
import { chatFileToFile } from './chatFiles'

/** Why a retried attachment could not be put back into the composer. */
export type UnresolvedAttachment = {
  name: string
  reason: 'changed' | 'missing' | 'forbidden' | 'reselect'
}

function reasonFor(error: unknown): UnresolvedAttachment['reason'] {
  if (error instanceof WorkspaceFileError) {
    if (error.code === 'upload_changed') return 'changed'
    if (error.code === 'upload_missing') return 'missing'
    if (error.code === 'forbidden') return 'forbidden'
  }
  // Oversize (413), timeout, network: nothing the user can fix except attaching it again.
  return 'reselect'
}

/**
 * Re-read a retry draft's attachments through the authorized endpoint.
 *
 * Every attachment ends up in exactly one of ``files`` or ``unresolved``: a read
 * that fails is reported with its reason, never dropped. ``needs_reselect`` (the
 * backend lost an attachment it could not name by upload id) adds one
 * ``reselect`` entry. Only call this after the user confirmed the retry.
 */
export async function restoreRetryAttachments(
  draft: RetryDraft,
  sessionId: string,
  read: typeof readWorkspaceFile,
): Promise<{ files: File[]; unresolved: UnresolvedAttachment[] }> {
  const files: File[] = []
  const unresolved: UnresolvedAttachment[] = []
  for (const attachment of draft.attachments ?? []) {
    try {
      const res = await read(attachment.path, sessionId)
      files.push(chatFileToFile({ name: attachment.name || res.name, data: res.data, path: res.path }))
    } catch (error) {
      unresolved.push({ name: attachment.name, reason: reasonFor(error) })
    }
  }
  if (draft.needs_reselect) unresolved.push({ name: '', reason: 'reselect' })
  return { files, unresolved }
}

/** The i18n key of the block message while *cardId* still has an attachment the user
 *  must reselect or remove; ``null`` when the card may submit. */
export function submitBlockedReason(
  cardId: string,
  unresolved: Record<string, UnresolvedAttachment[]>,
): string | null {
  return (unresolved[cardId] ?? []).length ? 'chat.attachmentUnresolved.blocked' : null
}
