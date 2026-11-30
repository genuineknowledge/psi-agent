import type { ChatFile, ChatMessage } from '../haitun-agent/model'
import { mimeType } from '../services/renderMd'
import { readWorkspaceFile, revealWorkspacePath } from '../services/api'

/** A failure the UI shows through the i18n catalog; ``message`` is the catalog key. */
export class FileErrorKey extends Error {}

export function fileErrorText(err: unknown, t: (key: string) => string): string {
  if (err instanceof FileErrorKey) return t(err.message)
  return err instanceof Error ? err.message : String(err)
}

export { mimeType }

export function decodeBase64Utf8(data: string): string {
  const raw = data.includes(',') ? data.split(',')[1]! : data
  const binary = atob(raw)
  const bytes = Uint8Array.from(binary, (c) => c.charCodeAt(0))
  return new TextDecoder('utf-8', { fatal: false }).decode(bytes)
}

export function dataUrlForChatFile(file: ChatFile): string {
  const mime = mimeType(file.name)
  if (file.data.startsWith('data:')) return file.data
  return `data:${mime};base64,${file.data}`
}

export function downloadChatFile(file: ChatFile): void {
  const a = document.createElement('a')
  a.download = file.name
  const ext = (file.name.split('.').pop() || '').toLowerCase()
  // Browsers often navigate to text/html data URLs instead of downloading —
  // that opens Edge with the file's own modal chrome (an ugly auto-popup). Force
  // a binary Blob so Download always saves.
  if (ext === 'html' || ext === 'htm') {
    const raw = (file.data.includes(',') ? file.data.split(',')[1]! : file.data).replace(/\s/g, '')
    const bytes = Uint8Array.from(atob(raw), (c) => c.charCodeAt(0))
    const url = URL.createObjectURL(new Blob([bytes], { type: 'application/octet-stream' }))
    a.href = url
    a.click()
    URL.revokeObjectURL(url)
    return
  }
  a.href = dataUrlForChatFile(file)
  a.click()
}

/** Absolute Windows / POSIX / UNC path — SEND markers are usually absolute. */
export function isAbsoluteFsPath(path: string): boolean {
  const p = path.trim()
  return /^([a-zA-Z]:[\\/]|\\\\|\/)/.test(p)
}

/** Join relative SEND path under workspace; leave absolute paths unchanged. */
export function resolveDeliverablePath(path: string, workspaceRoot = ''): string {
  const raw = path.trim()
  if (!raw) return raw
  if (isAbsoluteFsPath(raw)) return raw
  const root = workspaceRoot.replace(/[\\/]+$/, '')
  const rel = raw.replace(/^[\\/]+/, '')
  if (!root) return rel
  return `${root}/${rel}`.replace(/\\/g, '/')
}

/**
 * Ask Gateway to open the OS file manager at ``path`` (select file when possible).
 */
export async function revealDeliverableInFolder(
  path: string,
  workspaceRoot = '',
): Promise<void> {
  const full = resolveDeliverablePath(path, workspaceRoot)
  if (!full) {
    throw new FileErrorKey('fileError.noPath')
  }
  await revealWorkspacePath(full)
}

/**
 * Ensure a chat/deliverable file has base64 ``data`` for preview/download.
 * After refresh, history only has ``path`` from ``[SEND:]`` — load via Gateway.
 *
 * **Deliberate**: no ``root`` constraint. SEND paths come from this session's history and may be inside
 * the workspace or at an absolute location such as ``Downloads/.psi/``; a workspace root would wrongly 403.
 * ``sessionId`` only lets the Gateway check the upload ledger that the attachment belongs to this session.
 */
export async function ensureChatFileData(
  file: ChatFile,
  workspaceRoot = '',
  sessionId = '',
): Promise<ChatFile> {
  if (file.data.trim()) return file
  const src = file.path?.trim()
  if (!src) {
    throw new FileErrorKey('fileError.readPath')
  }
  const full = resolveDeliverablePath(src, workspaceRoot)
  const res = await readWorkspaceFile(full, sessionId, '')
  // The Gateway flags a legacy path-only upload it could open but not verify.
  const unverified = 'unverified' in res && res.unverified === true
  return {
    name: res.name || file.name,
    data: res.data,
    path: full,
    ...(unverified ? { unverified: true } : {}),
  }
}

/** Latest ChatFile per basename from message attachments (live SSE blobs). */
export function collectDeliverableFiles(
  deliverableNames: string[],
  messages: ChatMessage[],
): ChatFile[] {
  const byBase = new Map<string, ChatFile>()
  for (const msg of messages) {
    for (const f of msg.files ?? []) {
      const base = f.name.split(/[/\\]/).pop() || f.name
      byBase.set(base, f)
      byBase.set(f.name, f)
    }
  }
  const out: ChatFile[] = []
  const seen = new Set<string>()
  for (const name of deliverableNames) {
    const base = name.split(/[/\\]/).pop() || name
    const file = byBase.get(name) ?? byBase.get(base)
    if (!file) continue
    const key = file.name
    if (seen.has(key)) continue
    seen.add(key)
    out.push(file)
  }
  return out
}

export function findDeliverableFile(
  name: string,
  files: ChatFile[],
): ChatFile | undefined {
  const base = name.split(/[/\\]/).pop() || name
  return files.find((f) => f.name === name || f.name.split(/[/\\]/).pop() === base)
}
