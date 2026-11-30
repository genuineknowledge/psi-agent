import { streamChat, type RecipientsGuard } from './api'
import { appendChatFilesToFormData } from './chatFiles'
import { readSSE } from './sse'
import type { ChatFile } from '../haitun-agent/model'

export type StreamHandlers = {
  onText?: (delta: string) => void
  onBlob?: (name: string, data: string, path?: string) => void
  /** ``kind`` is reasoning provenance: thinking | tool_call | tool_result. */
  onReasoning?: (delta: string, kind?: string) => void
  onError?: (message: string) => void
  /** The Session is waiting for a yes/no before running ``tool``; answer with ``answerToolApproval``. */
  onApproval?: (request: ApprovalRequest) => void
}

export type ApprovalRequest = { id: string; tool: string; args: Record<string, unknown> }

/** Matches ``psi_agent.protocol.REASONING_KIND_APPROVAL``. */
export const APPROVAL_KIND = 'approval_request'

export function parseApprovalRequest(toolArgs: unknown): ApprovalRequest | null {
  if (typeof toolArgs !== 'string') return null
  let raw: unknown
  try {
    raw = JSON.parse(toolArgs)
  } catch {
    return null
  }
  if (!raw || typeof raw !== 'object') return null
  const { id, tool, args } = raw as Record<string, unknown>
  if (typeof id !== 'string' || !id || typeof tool !== 'string' || !tool) return null
  const safeArgs = args && typeof args === 'object' && !Array.isArray(args) ? (args as Record<string, unknown>) : {}
  return { id, tool, args: safeArgs }
}

/** POST multipart chat and stream assistant text/blobs into handlers. */
export async function streamSessionChat(
  sessionId: string,
  text: string,
  files: Array<File | ChatFile> = [],
  signal?: AbortSignal,
  handlers: StreamHandlers = {},
  guard: RecipientsGuard = {},
): Promise<{ text: string; blobs: ChatFile[] }> {
  const fd = new FormData()
  const chunks: { type: string; text?: string }[] = []
  if (text.trim()) chunks.push({ type: 'text', text: text.trim() })
  fd.append('chunks', JSON.stringify(chunks))
  // The Gateway checks these before it forwards anything (``409 recipients_changed``).
  if (guard.expected) fd.append('expected_recipients', guard.expected)
  if (guard.approve) fd.append('approve_recipients', guard.approve)
  // This client answers ``approval_request`` chunks, so the Session may wait for it.
  fd.append('approvals', 'true')
  appendChatFilesToFormData(fd, files)

  let full = ''
  const blobs: ChatFile[] = []
  const reader = await streamChat(sessionId, fd, signal)
  const cancelReader = () => {
    void reader.cancel().catch(() => {})
  }
  if (signal) {
    if (signal.aborted) {
      cancelReader()
      throw new DOMException('Aborted', 'AbortError')
    }
    signal.addEventListener('abort', cancelReader, { once: true })
  }
  try {
    for await (const chunk of readSSE(reader)) {
      if (signal?.aborted) {
        throw new DOMException('Aborted', 'AbortError')
      }
      if (chunk.type === 'text' && typeof chunk.text === 'string') {
        full += chunk.text
        handlers.onText?.(chunk.text)
      } else if (chunk.type === 'blob' && typeof chunk.name === 'string') {
        const data = typeof chunk.data === 'string' ? chunk.data : ''
        const path = typeof chunk.path === 'string' ? chunk.path : undefined
        blobs.push({ name: chunk.name, data, ...(path ? { path } : {}) })
        handlers.onBlob?.(chunk.name, data, path)
      } else if (chunk.type === 'reasoning' && chunk.kind === APPROVAL_KIND) {
        const request = parseApprovalRequest(chunk.tool_args)
        if (request) handlers.onApproval?.(request)
      } else if (chunk.type === 'reasoning' && typeof chunk.text === 'string') {
        const kind = typeof chunk.kind === 'string' ? chunk.kind : undefined
        handlers.onReasoning?.(chunk.text, kind)
      } else if (chunk.type === 'error' && typeof chunk.error === 'string') {
        handlers.onError?.(chunk.error)
        throw new Error(chunk.error)
      }
    }
    if (signal?.aborted) {
      throw new DOMException('Aborted', 'AbortError')
    }
    return { text: full, blobs }
  } finally {
    signal?.removeEventListener('abort', cancelReader)
  }
}
