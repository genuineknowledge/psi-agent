import type { ChatMessage, FailedReason } from '../haitun-agent/model'
import { LANGUAGES, translate } from '../i18n'

/** The UI writes ``app.errorPrefix`` in the language active at the time; history keeps it. */
const ERROR_PREFIXES = [...new Set(LANGUAGES.map((language) => translate(language, 'app.errorPrefix').trim()))]
const ERROR_LINE = new RegExp(`\\n?(?:${ERROR_PREFIXES.map((p) => p.replace(/[[\]]/g, '\\$&')).join('|')})[^\\n]*`, 'g')

/** Remove trailing/inline `[Error: …]` annotations. */
export function stripErrorAnnotations(text: string): string {
  if (!text) return ''
  return String(text)
    .replace(/\n?\[Error:[^\]]*\]/g, '')
    .replace(ERROR_LINE, '')
    .replace(/\n{3,}/g, '\n\n')
    .trim()
}

/** Whether an agent message counts as a complete reply. */
export function isCompleteAgent(msg: ChatMessage | null | undefined): boolean {
  if (!msg || msg.role !== 'agent') return false
  if (msg.stopped) return false
  const text = typeof msg.text === 'string' ? msg.text : ''
  const hasFiles = Array.isArray(msg.files) && msg.files.length > 0
  const clean = stripErrorAnnotations(text)
  return !!clean || hasFiles
}

/**
 * Infer why a user turn failed from the trailing agent stub (if any).
 */
export function inferFailedReason(agentMsg: ChatMessage | null | undefined): FailedReason {
  if (!agentMsg || agentMsg.role !== 'agent') return 'incomplete'
  if (agentMsg.stopped) return 'stopped'
  const text = typeof agentMsg.text === 'string' ? agentMsg.text : ''
  const hasFiles = Array.isArray(agentMsg.files) && agentMsg.files.length > 0
  const clean = stripErrorAnnotations(text)
  if (!clean && !hasFiles && (text.includes('[Error:') || ERROR_PREFIXES.some((p) => text.includes(p)))) return 'error'
  return 'incomplete'
}

/**
 * Mark orphaned user turns failed and drop incomplete agent stubs.
 * Used after `/history` projection so refresh surfaces a retry control when
 * Session committed the user message but never a displayable assistant reply.
 */
export function normalizeFailedTurns(msgs: ChatMessage[]): ChatMessage[] {
  if (!Array.isArray(msgs) || !msgs.length) return []

  const out: ChatMessage[] = []
  for (let i = 0; i < msgs.length; i++) {
    const m = msgs[i]
    if (!m || typeof m !== 'object') continue

    if (m.role === 'agent') {
      if (isCompleteAgent(m)) out.push({ ...m, failed: false })
      continue
    }

    if (m.role !== 'user') {
      out.push(m)
      continue
    }

    const next = msgs[i + 1]
    if (isCompleteAgent(next)) {
      out.push({ ...m, failed: false })
      out.push({ ...next!, failed: false })
      i++
      continue
    }

    out.push({
      ...m,
      failed: true,
      failedReason: inferFailedReason(next?.role === 'agent' ? next : null),
    })
    if (next?.role === 'agent') i++
  }
  return out
}
