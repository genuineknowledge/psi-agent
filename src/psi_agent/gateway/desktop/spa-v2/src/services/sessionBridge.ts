import type { ChatFile, ChatMessage, DeliveryState, Task } from '../haitun-agent/model'
import type { HistoryMessage, HistoryToolCall, PendingQuestion, SessionInfo, SessionTodo } from './api'
import { stripTransferMarkers } from './sendMarkers'
import { applyTaskProgress } from './taskProgress'
import { summarizeToolCall } from './turnProgress'
import { translate, DEFAULT_LANGUAGE, LANGUAGES, type Language } from '../i18n'

const ACCENTS = ['#007bff', '#27a06b', '#d8a62a', '#ff6b57', '#4d8eff', '#7c5cfc']

export function shortTitleOf(title: string, max = 10, language: Language = DEFAULT_LANGUAGE): string {
  const t = title.trim() || translate(language, 'app.newTaskDefault')
  return t.length > max ? `${t.slice(0, max)}…` : t
}

export function titleFromPrompt(description: string, language: Language = DEFAULT_LANGUAGE): string {
  const clean = description.split(/[。！？\n]/)[0]?.trim() || translate(language, 'app.newTaskDefault')
  return clean.slice(0, 30)
}

/**
 * Task title from chat history — DeepSeek-style: first user message.
 * Withdrawn / abandoned turns must not appear in history, so they cannot
 * become the title either.
 */
export function titleFromHistoryMessages(
  messages: Array<{ role: string; text?: string }>,
  language: Language = DEFAULT_LANGUAGE,
): string {
  const firstUser = messages.find((m) => m.role === 'user' && (m.text ?? '').trim())
  if (!firstUser?.text?.trim()) return translate(language, 'app.newTaskDefault')
  return titleFromPrompt(firstUser.text, language)
}

export function workspaceLabel(path: string, language: Language = DEFAULT_LANGUAGE): string {
  const p = path.replace(/\\/g, '/').replace(/\/+$/, '')
  const parts = p.split('/').filter(Boolean)
  return parts[parts.length - 1] || p || translate(language, 'session.workspaceFallback')
}

export function basenameOf(path: string): string {
  const n = path.replace(/\\/g, '/').split('/').filter(Boolean)
  return n[n.length - 1] || path
}

/** Extract ``[SEND:path]`` values in order (parity with backend ``extract_send_paths``). */
export function extractSendPaths(text: string): string[] {
  const out: string[] = []
  const re = /\[\s*SEND\s*:\s*([^\]]*?)\s*\]/gi
  let m: RegExpExecArray | null
  while ((m = re.exec(text ?? '')) !== null) {
    const p = m[1]?.trim()
    if (p) out.push(p)
  }
  return out
}

/** Map file basenames to their absolute paths for preview reload. */
export function pathsByName(paths: string[]): Record<string, string> {
  const out: Record<string, string> = {}
  for (const p of paths) out[basenameOf(p)] = p
  return out
}

/**
 * Project Gateway `/history` rows into workspace chat bubbles.
 * Server already whitelists by ``kind``; still strip transfer markers and drop empties
 * (parity with spa v1 useSession / historyReconcile).
 * Assistant ``sends`` and user ``recvs`` become file stubs (name + path, empty data)
 * so chat chips survive refresh and can lazy-load via ``GET /workspace/file``.
 *
 * **Deliberate**: consecutive `assistant` rows merge into one agent bubble (files de-duplicated).
 * The Session writes an assistant row with text on every `tool_calls` round, so a multi-step todo
 * leaves "Step N ✅ …" and short plans on separate rows; the streaming UI keeps only the last
 * segment, and the merge on refresh does the same, dropping the earlier step narration.
 */
export function historyToChat(
  messages: HistoryMessage[],
  language: Language = DEFAULT_LANGUAGE,
): ChatMessage[] {
  const out: ChatMessage[] = []
  for (const m of messages) {
    // Defense in depth: never surface silent schedule rows if a proxy leaks them.
    if (m.kind === 'schedule.silent') continue
    const text = stripTransferMarkers(typeof m.text === 'string' ? m.text : '')
    const files = filesFromHistoryAttachments(m)
    const role = m.role === 'assistant' ? 'agent' : 'user'
    const effects = role === 'user' && Array.isArray(m.turn_effects) ? m.turn_effects : undefined
    const retryDraft = role === 'user' && m.retry_draft ? m.retry_draft : undefined
    // Empty text + no files → skip, unless the failed turn carries turn-effects evidence.
    // Attachment-only rows (user recvs / assistant sends with no prose) keep a
    // chip bubble — DeepSeek-style, chest still lists assistant deliverables separately.
    if (!text.trim() && !files.length && !effects?.length && !retryDraft) continue
    const reasoning =
      role === 'agent' && typeof m.reasoning === 'string' && m.reasoning.trim()
        ? m.reasoning
        : undefined
    const tools = role === 'agent' ? toolSummariesFromHistory(m.tools, language) : []
    const createdAt =
      typeof m.created_at === 'string' && m.created_at.trim() ? m.created_at.trim() : undefined
    const thinkingMs =
      role === 'agent' && typeof m.thinking_ms === 'number' && Number.isFinite(m.thinking_ms)
        ? Math.max(0, Math.floor(m.thinking_ms))
        : undefined
    const last = out[out.length - 1]
    if (role === 'agent' && last?.role === 'agent') {
      const mergedFiles = mergeChatFiles(last.files, files)
      const mergedReasoning = [last.reasoning, reasoning]
        .filter((r): r is string => typeof r === 'string' && !!r.trim())
        .join('\n')
      const mergedTools = mergeToolLines(last.tools, tools)
      const mergedThinkingMs = maxOptionalMs(last.thinkingMs, thinkingMs)
      const { interimText: _dropInterim, ...rest } = last
      out[out.length - 1] = {
        ...rest,
        // Only the last tool-round prose remains as the bubble body.
        text,
        ...(mergedFiles.length ? { files: mergedFiles } : {}),
        ...(mergedReasoning ? { reasoning: mergedReasoning } : {}),
        ...(mergedTools.length ? { tools: mergedTools } : {}),
        // Later assistant row wins for wall-clock + thinking duration.
        ...(createdAt ? { createdAt } : {}),
        ...(mergedThinkingMs !== undefined ? { thinkingMs: mergedThinkingMs } : {}),
      }
      continue
    }
    out.push({
      role,
      text,
      ...(files.length ? { files } : {}),
      ...(reasoning ? { reasoning } : {}),
      ...(tools.length ? { tools } : {}),
      ...(createdAt ? { createdAt } : {}),
      ...(thinkingMs !== undefined ? { thinkingMs } : {}),
      ...(effects?.length ? { effects } : {}),
      ...(retryDraft ? { retryDraft } : {}),
    })
  }
  return out
}

function maxOptionalMs(a: number | undefined, b: number | undefined): number | undefined {
  if (typeof a === 'number' && typeof b === 'number') return Math.max(a, b)
  if (typeof a === 'number') return a
  if (typeof b === 'number') return b
  return undefined
}

function toolSummariesFromHistory(
  tools: HistoryToolCall[] | undefined,
  language: Language,
): string[] {
  if (!Array.isArray(tools) || !tools.length) return []
  const out: string[] = []
  for (const t of tools) {
    if (!t || typeof t.name !== 'string' || !t.name.trim()) continue
    const args = typeof t.arguments === 'string' ? t.arguments : '{}'
    const line = summarizeToolCall(t.name, args, language)
    if (out[out.length - 1] === line) continue
    out.push(line)
  }
  return out
}

function mergeToolLines(
  a: string[] | undefined,
  b: string[] | undefined,
): string[] {
  const out: string[] = []
  for (const line of [...(a ?? []), ...(b ?? [])]) {
    if (!line.trim()) continue
    if (out[out.length - 1] === line) continue
    out.push(line)
  }
  return out
}

/** Merge history file stubs by basename (later path wins). */
function mergeChatFiles(
  a: ChatFile[] | undefined,
  b: ChatFile[] | undefined,
): ChatFile[] {
  const map = new Map<string, ChatFile>()
  for (const f of [...(a ?? []), ...(b ?? [])]) {
    if (!f?.name) continue
    map.set(f.name, f)
  }
  return [...map.values()]
}

/** Build chat file stubs from history ``sends`` / ``recvs`` (no base64 until preview load). */
export function filesFromHistoryAttachments(m: HistoryMessage): ChatFile[] {
  const rawPaths =
    m.role === 'assistant' && Array.isArray(m.sends)
      ? m.sends
      : m.role === 'user' && Array.isArray(m.recvs)
        ? m.recvs
        : []
  const out: ChatFile[] = []
  const seen = new Set<string>()
  for (const raw of rawPaths) {
    if (typeof raw !== 'string' || !raw.trim()) continue
    const path = raw.trim()
    const name = basenameOf(path)
    if (seen.has(name)) continue
    seen.add(name)
    out.push({ name, data: '', path })
  }
  return out
}

/** @deprecated Prefer ``filesFromHistoryAttachments`` (also projects user ``recvs``). */
export function filesFromHistorySends(m: HistoryMessage): ChatFile[] {
  return filesFromHistoryAttachments(m)
}

/** Collect session deliverables from history ``sends`` (order preserved, unique by basename). */
export function historyToDeliverables(messages: HistoryMessage[]): {
  names: string[]
  paths: Record<string, string>
} {
  const names: string[] = []
  const paths: Record<string, string> = {}
  const seen = new Set<string>()
  for (const m of messages) {
    if (m.role !== 'assistant' || !Array.isArray(m.sends)) continue
    for (const raw of m.sends) {
      if (typeof raw !== 'string' || !raw.trim()) continue
      const path = raw.trim()
      const name = basenameOf(path)
      if (seen.has(name)) {
        paths[name] = path
        continue
      }
      seen.add(name)
      names.push(name)
      paths[name] = path
    }
  }
  return { names, paths }
}

/** Map a Gateway session + title into the task-card UI model.
 * A waiting Method question becomes attention. An explicit opts.status wins,
 * so a task created in this tab stays working.
 */
export function applySessionAttention(task: Task, session: SessionInfo, language: Language): Task {
  const attentions = pendingQuestionsOf(session)
  if (attentions.length) {
    return {
      ...task,
      attentions,
      workspace: session.workspace,
      agentId: session.agent_id ?? '',
      methodResume: session.method_resume ?? undefined,
      agentMissing: session.agent_missing === true,
      status: 'attention',
      statusLabel: statusLabelFor('attention', language),
      summary: attentions[0].question.trim(),
    }
  }
  const base: Task = {
    ...task,
    workspace: session.workspace,
    agentId: session.agent_id ?? '',
    methodResume: session.method_resume ?? undefined,
    agentMissing: session.agent_missing === true,
  }
  if (task.status !== 'attention') return task.attentions?.length ? { ...base, attentions: [] } : base
  return {
    ...base,
    attentions: [],
    status: 'working',
    statusLabel: statusLabelFor('working', language),
  }
}

/** Waiting questions of one session. Falls back to the single legacy field. */
export function pendingQuestionsOf(session: SessionInfo): PendingQuestion[] {
  const listed = Array.isArray(session.attentions) ? session.attentions : null
  const source = listed ?? (session.attention ? [session.attention] : [])
  return source.filter(
    (item) =>
      typeof item?.run_id === 'string' &&
      typeof item?.request_id === 'string' &&
      typeof item?.question === 'string' &&
      item.question.trim() !== '',
  )
}

/**
 * Fixed chat template that makes the model call ``run_method_resume``.
 *
 * The answer sits in a fenced block. The Session appends a per-turn context block after the
 * message (blank line, then the date/time block), so "everything after the first line" would
 * hand the model that block as part of the answer. Only the text between the fences is the
 * answer, and the fence is longer than any backtick run inside it, so an answer that itself
 * contains a fence cannot close the block early.
 */
export function buildPendingAnswerMessage(
  item: Pick<PendingQuestion, 'run_id' | 'request_id'>,
  answer: string,
): string {
  const body = answer.trim()
  const longestRun = Math.max(0, ...(body.match(/`+/g) ?? []).map((run) => run.length))
  const fence = '`'.repeat(Math.max(3, longestRun + 1))
  return `[pending-answer] run_id=${item.run_id} request_id=${item.request_id}\n${fence}answer\n${body}\n${fence}`
}

export function sessionToTask(
  session: SessionInfo,
  title: string,
  opts?: {
    summary?: string
    status?: Task['status']
    progress?: number
    deliveryState?: DeliveryState
    deliverables?: string[]
    newDeliverables?: string[]
    deliverablePaths?: Record<string, string>
  },
  language: Language = DEFAULT_LANGUAGE,
): Task {
  const display = title.trim() || translate(language, 'app.newTaskDefault')
  const accent = ACCENTS[Math.abs(hash(session.id)) % ACCENTS.length]
  const attentions = pendingQuestionsOf(session)
  const question = attentions[0]?.question.trim() ?? ''
  const status = opts?.status ?? (question ? 'attention' : 'working')
  const base: Task = {
    id: session.id,
    title: display,
    shortTitle: shortTitleOf(display, 10, language),
    category: workspaceLabel(session.workspace, language),
    summary:
      question && opts?.status === undefined
        ? question
        : (opts?.summary ?? translate(language, 'session.summaryPlaceholder')),
    progress: opts?.progress ?? 0,
    status,
    statusLabel: statusLabelFor(status, language),
    eta: status === 'completed' ? translate(language, 'session.etaCompleted') : translate(language, 'session.etaWorking'),
    updated: translate(language, 'session.updatedJustSynced'),
    accent,
    deliverables: opts?.deliverables ?? [],
    newDeliverables: opts?.newDeliverables ?? [],
    deliverablePaths: opts?.deliverablePaths ?? {},
    deliveryState: opts?.deliveryState ?? 'none',
    steps: [],
    turnSettled: status === 'completed',
    todoItems: [],
    attentions,
    workspace: session.workspace,
    agentId: session.agent_id ?? '',
    methodResume: session.method_resume ?? undefined,
    agentMissing: session.agent_missing === true,
  }
  return markMissingPack(
    applyTaskProgress(
      base,
      {
        streaming: false,
        turnSettled: base.turnSettled,
        todos: [],
      },
      language,
    ),
    session,
    language,
  )
}

export function markMissingPack(task: Task, session: SessionInfo, language: Language): Task {
  if (!session.agent_missing) return task
  return {
    ...task,
    agentMissing: true,
    status: 'attention',
    statusLabel: statusLabelFor('attention', language),
    summary: translate(language, 'session.packMissing', { path: session.agent ?? '' }),
  }
}

export function statusLabelFor(status: Task['status'], language: Language): string {
  switch (status) {
    case 'attention':
      return translate(language, 'session.statusAttention')
    case 'completed':
      return translate(language, 'session.statusCompleted')
    case 'continuous':
      return translate(language, 'session.statusContinuous')
    default:
      return translate(language, 'session.statusWorking')
  }
}

/** Every language's text for ``key``: a cached label may have been written in any of them. */
function variantsOf(key: string, ...legacy: string[]): Set<string> {
  return new Set([...LANGUAGES.map((language) => translate(language, key)), ...legacy])
}

const REVISE_LABELS = variantsOf('app.statusRevising')
const STATUS_LABEL_VARIANTS: Record<Task['status'], Set<string>> = {
  attention: variantsOf('session.statusAttention'),
  completed: variantsOf('session.statusCompleted'),
  continuous: variantsOf('session.statusContinuous', '持續運行'),
  working: variantsOf('session.statusWorking'),
}

/** Translate the cached task status label into the current language (follows a language switch at once). */
export function displayTaskStatusLabel(
  status: Task['status'],
  label: string,
  language: Language,
): string {
  if (REVISE_LABELS.has(label)) return translate(language, 'app.statusRevising')
  if (STATUS_LABEL_VARIANTS[status]?.has(label)) return statusLabelFor(status, language)
  return label
}

const UPDATED_KEYS: [Set<string>, string][] = [
  ['session.updatedJustSynced'],
  ['session.updatedSynced'],
  ['session.updatedReceived'],
  ['progress.updatedDone', '本輪迴復已完成'],
  ['progress.updatedDelivering'],
  ['progress.updatedAgentWorking'],
  ['progress.updatedWaiting'],
  ['progress.checklistSynced'],
  ['app.updatedReviseRequest'],
  ['app.updatedSavedDeliverables', '剛剛保存交付物'],
  ['app.updatedHistorySync'],
].map(([key, ...legacy]) => [variantsOf(key!, ...legacy), key!])

const CHECKLIST_PREFIXES = LANGUAGES.map((language) =>
  translate(language, 'progress.checklistRepliedWithList', { label: '' }),
)

/** Translate the cached task update-time text into the current language. */
export function localizedTaskUpdated(updated: string, language: Language): string {
  for (const [variants, key] of UPDATED_KEYS) {
    if (variants.has(updated)) return translate(language, key)
  }
  const checklist = CHECKLIST_PREFIXES.map((prefix) => updated.startsWith(prefix) && updated.slice(prefix.length)).find(Boolean)
  if (checklist) return translate(language, 'progress.checklistRepliedWithList', { label: checklist })
  return updated
}

export type TodoProgressOpts = {
  streaming?: boolean
  turnSettled?: boolean
  summary?: string
}

/**
 * Re-project card steps from todos + turn lifecycle (delegates to ``applyTaskProgress``).
 */
export function withTodoProgress(
  task: Task,
  todos: SessionTodo[],
  opts?: TodoProgressOpts,
  language: Language = DEFAULT_LANGUAGE,
): Task {
  return applyTaskProgress(
    task,
    {
      todos,
      streaming: opts?.streaming === true,
      turnSettled: opts?.turnSettled,
      summary: opts?.summary,
    },
    language,
  )
}

/** Mark turn settled and project 「done」 (or keep deliver if still streaming). */
export function withCompletedTurn(
  task: Task,
  opts?: { summary?: string; streaming?: boolean },
  language: Language = DEFAULT_LANGUAGE,
): Task {
  return applyTaskProgress(
    task,
    {
      turnSettled: true,
      streaming: opts?.streaming === true,
      summary: opts?.summary,
      todos: task.todoItems,
    },
    language,
  )
}

function hash(s: string): number {
  let h = 0
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) | 0
  return h
}

/**
 * Register deliverable filenames from a live SSE blob turn.
 * Always accumulates into session ``deliverables`` (historical); marks as ``new`` by default.
 */
export function withDeliverables(
  task: Task,
  names: string[],
  opts?: { asNew?: boolean; paths?: Record<string, string>; streaming?: boolean },
  language: Language = DEFAULT_LANGUAGE,
): Task {
  const incoming = names.filter(Boolean)
  if (!incoming.length && !opts?.paths) return task
  const asNew = opts?.asNew !== false
  const mergedAll = [...new Set([...task.deliverables, ...incoming])]
  const mergedNew = asNew
    ? [...new Set([...task.newDeliverables, ...incoming])]
    : task.newDeliverables
  const mergedPaths = { ...task.deliverablePaths, ...(opts?.paths ?? {}) }
  const sameAll = mergedAll.length === task.deliverables.length
    && mergedAll.every((n, i) => n === task.deliverables[i])
  const sameNew = mergedNew.length === task.newDeliverables.length
    && mergedNew.every((n, i) => n === task.newDeliverables[i])
  const samePaths = Object.keys(mergedPaths).length === Object.keys(task.deliverablePaths).length
    && Object.entries(mergedPaths).every(([k, v]) => task.deliverablePaths[k] === v)
  if (sameAll && sameNew && samePaths) return task
  let deliveryState = task.deliveryState
  if (asNew && incoming.length) {
    deliveryState = 'ready'
  }
  const next: Task = {
    ...task,
    deliverables: mergedAll,
    newDeliverables: mergedNew,
    deliverablePaths: mergedPaths,
    deliveryState,
    updated: asNew ? translate(language, 'session.updatedReceived') : translate(language, 'session.updatedSynced'),
  }
  // Re-project phase so mid-stream blobs can surface the outputs-and-confirmation phase when appropriate.
  return applyTaskProgress(
    next,
    {
      streaming: opts?.streaming === true,
      turnSettled: next.turnSettled,
      todos: next.todoItems,
      hasDeliverables: true,
    },
    language,
  )
}

/** Apply history-derived deliverables without treating them as unread "new". */
export function withHistoricalDeliverables(
  task: Task,
  names: string[],
  paths: Record<string, string> = {},
  language: Language = DEFAULT_LANGUAGE,
): Task {
  return withDeliverables(task, names, { asNew: false, paths }, language)
}
