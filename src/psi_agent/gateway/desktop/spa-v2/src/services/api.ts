/** Gateway HTTP helpers. */

import type { RetryDraft, TurnEffect } from '../haitun-agent/model'

/** Gateway origin. The SPA is always served by the same process it talks to. */
export function gatewayOrigin(): string {
  return window.location.origin.replace(/\/+$/, '')
}

const G = gatewayOrigin

/** Default HTTP timeout. A request that never settles leaves the UI stuck on
 *  "connecting"/busy forever after a network change or tab wake. LLM title and
 *  summary generation override this with a longer value. */
export const DEFAULT_API_TIMEOUT_MS = 30_000

export class GatewayTimeoutError extends Error {
  readonly timeoutMs: number
  constructor(timeoutMs: number) {
    super(`Gateway request timed out after ${Math.round(timeoutMs / 1000)}s`)
    this.name = 'GatewayTimeoutError'
    this.timeoutMs = timeoutMs
  }
}

export async function api<T = unknown>(
  method: string,
  path: string,
  body?: unknown,
  timeoutMs: number = DEFAULT_API_TIMEOUT_MS,
): Promise<T> {
  const controller = new AbortController()
  const timer = timeoutMs > 0 ? setTimeout(() => controller.abort(), timeoutMs) : undefined
  try {
    const r = await fetch(G() + path, {
      method,
      headers: { 'Content-Type': 'application/json' },
      body: body !== undefined ? JSON.stringify(body) : undefined,
      signal: controller.signal,
    })
    if (!r.ok) {
      const e = (await r.json().catch(() => ({ error: r.statusText }))) as { error?: string }
      throw new Error(e.error || `HTTP ${r.status}`)
    }
    if (r.status === 204) return undefined as T
    return (await r.json()) as T
  } catch (e) {
    if (controller.signal.aborted && timer !== undefined) {
      throw new GatewayTimeoutError(timeoutMs)
    }
    throw e
  } finally {
    if (timer !== undefined) clearTimeout(timer)
  }
}

export type SessionInfo = {
  id: string
  ai_id: string
  workspace: string
  agent?: string
  /** Recorded pack directory is gone. Not stored in the snapshot. */
  agent_missing?: boolean
  channel_socket: string
  /** The Gateway's SessionInfo dataclass is serialized whole with ``asdict``, so these two fields are always
   *  in the response; ``ai_id`` is an alias server.py derives from ``backend_id`` when
   *  ``backend_type === 'ai'``. Non-ai backends only have backend_id. */
  backend_type?: string
  backend_id?: string
  /** Resolved capability pack path this session loaded, bound at start. Absent on older Gateways. */
  agent_id?: string
  /** The live session has `run_method_resume` loaded. null: no live session to ask. Absent on older Gateways. */
  method_resume?: boolean | null
  /** First waiting Method question, or null. Older Gateways send only this field. */
  attention?: PendingQuestion | null
  /** Every Method question waiting on this workspace, oldest first. */
  attentions?: PendingQuestion[]
}

/** One Method question that waits for a person (``created_at`` absent on old Gateways). */
export type PendingQuestion = {
  run_id: string
  request_id: string
  question: string
  created_at?: string
  /** Session whose tool call started the run; absent for runs written by older packs. */
  origin_session_id?: string
  /** Resolved capability pack path the originating session ran; absent for older runs. */
  origin_agent?: string
}

export type GatewayDefaults = {
  agent: string
  workspace: string
  /** Memory-area root (todos / history / Gateway state). Used to scope UI prefs. */
  appdata?: string
  /** Effective app UI language from the Gateway (zh-CN / en-US). */
  language?: string
}

export type AiInfo = {
  id: string
  provider: string
  model: string
  base_url: string
  /** Only in old Gateway responses. The current server returns no key; the field stays so the
   *  compatibility branch (bootstrapAi's `keyFingerprint`, `isPlaceholderAi`) still compiles and can read it.
   *  New code must not rely on it. */
  api_key?: string
  /** Whether a key is configured (the free sentinel counts as configured; only `none` is not). */
  api_key_configured?: boolean
  /** Key kind: not configured / free sentinel / own key. Free entries are detected from this, no longer by
   *  comparing a plaintext key with `PLACEHOLDER_API_KEY` in the frontend. */
  api_key_kind?: 'none' | 'free' | 'own'
  /** Last 4 characters of an own key, non-empty only for `own`. Truncated on the server; the response never
   *  holds the full key. */
  api_key_tail?: string
  /** The Gateway's AiInfo dataclass has a socket field and ``asdict`` serializes it, so GET/POST /ais
   *  responses always include it. */
  socket?: string
}

/** Create an AI: either all of provider/model/api_key/base_url, or only `clone_from` so the Gateway reuses an
 *  existing AI's key (used to rebind a Session; the key never crosses the network). */
export async function createAi(
  body:
    | { provider: string; model: string; api_key: string; base_url: string; id?: string }
    | { clone_from: string; id?: string; provider?: string; model?: string; base_url?: string },
) {
  return api<AiInfo>('POST', '/ais', body)
}

export async function deleteAi(aiId: string) {
  return api('DELETE', `/ais/${aiId}`)
}

export async function listAis() {
  return api<AiInfo[]>('GET', '/ais')
}

export async function bootstrapAi() {
  return api<AiInfo | { skipped: boolean }>('POST', '/ais/bootstrap')
}

export async function listSessions() {
  return api<SessionInfo[]>('GET', '/sessions')
}

/** One receiver of a session's conversation (``GET /sessions/{id}/recipients``).
 *  ``host`` is the hostname of the AI's base_url only; the Gateway never returns a key
 *  or a full URL here. */
export type Recipient = {
  role: 'direct' | 'selector' | 'candidate' | 'aggregator' | 'fallback'
  label: string
  provider: string
  model: string
  host: string
}

export type SessionRecipients = {
  recipients: Recipient[]
  /** Raw row count of the session history: what a model switch would resend. */
  history_messages: number
  /** The typed backend that was evaluated. ``exists: false`` = the session's bound AI or
   *  Router is gone, i.e. its next turn would be a re-bind. */
  backend: { type: 'ai' | 'router'; id: string; exists: boolean }
  /** Hash of the ordered receiver list: what the user approves, and what the Gateway
   *  checks on every send, summary and title call. */
  revision: string
  /** The receiver set the user last approved for this session (stored by the Gateway), or null. */
  approved: { revision: string; recipients: Recipient[] } | null
}

/** ``409 recipients_changed``: the Gateway refused to forward because the receivers are not
 *  the ones the user approved (or the ones the caller expected). Nothing was sent. */
export class RecipientsChangedError extends Error {
  readonly revision: string
  readonly recipients: Recipient[]
  constructor(message: string, revision: string, recipients: Recipient[]) {
    super(message)
    this.name = 'RecipientsChangedError'
    this.revision = revision
    this.recipients = recipients
  }
}

/** Receiver guard fields sent beside a chat / summary / title request. */
export type RecipientsGuard = {
  /** The revision the caller believes is live; a mismatch is refused. */
  expected?: string
  /** Store this revision as approved (only honoured if it is the live one). */
  approve?: string
}

/** Receivers of the session's conversation. With ``backend`` it answers the what-if
 *  "if this session were bound to that typed backend", read-only, so a client can show
 *  and later verify the exact destination before anything changes. */
export async function getSessionRecipients(
  sessionId: string,
  backend?: { type: 'ai' | 'router'; id: string },
) {
  const query = backend
    ? `?backend_type=${encodeURIComponent(backend.type)}&backend_id=${encodeURIComponent(backend.id)}`
    : ''
  return api<SessionRecipients>('GET', `/sessions/${encodeURIComponent(sessionId)}/recipients${query}`)
}

/** GET /defaults: agent package and user workspace. */
export async function fetchDefaults() {
  return api<GatewayDefaults>('GET', '/defaults')
}

/** Optional ``agent`` is passed through to Gateway → Session.
 *  ``backend`` binds the new session to a typed backend (a Router) instead of the AI id. */
export async function createSession(
  aiId: string,
  workspace: string,
  opts: { agent?: string; id?: string; backend?: { type: 'ai' | 'router'; id: string } } = {},
) {
  return api<SessionInfo>('POST', '/sessions', {
    ...(opts.backend && opts.backend.type === 'router'
      ? { backend_type: 'router', backend_id: opts.backend.id }
      : { ai_id: opts.backend?.id ?? aiId }),
    workspace,
    ...(opts.agent ? { agent: opts.agent } : {}),
    ...(opts.id ? { id: opts.id } : {}),
  })
}

export async function deleteSession(sessionId: string) {
  return api('DELETE', `/sessions/${sessionId}`)
}

/**
 * Copy Session artifacts to a new workspace/agent, then delete the old Session.
 * Equivalent to rebinding roots (which cannot be hot-patched on a live Session).
 */
export async function relocateSession(
  sessionId: string,
  body: { workspace: string; agent?: string },
) {
  return api<SessionInfo & { relocated_from?: string }>(
    'POST',
    `/sessions/${sessionId}/relocate`,
    {
      workspace: body.workspace,
      ...(body.agent ? { agent: body.agent } : {}),
    },
  )
}

export async function listTitles() {
  return api<Record<string, string>>('GET', '/titles')
}

export async function setTitle(sessionId: string, title: string) {
  return api('POST', '/titles', { id: sessionId, title })
}

/** LLM-backed: keep the longer timeout instead of the 30s API default. */
const LLM_API_TIMEOUT_MS = 120_000

/** Auth proxying can wait on the cloud (Gateway's own upstream timeout is 30s);
 *  the client bound must sit above it, not race it. */
const AUTH_API_TIMEOUT_MS = 60_000

export async function generateTitle(
  sessionId: string,
  userText: string,
  assistantText: string,
  expectedRecipients = '',
) {
  return api<{ id: string; title: string | null }>('POST', '/titles/generate', {
    id: sessionId,
    user_text: userText,
    assistant_text: assistantText,
    ...(expectedRecipients ? { expected_recipients: expectedRecipients } : {}),
  }, LLM_API_TIMEOUT_MS)
}

export async function listSummaries() {
  return api<Record<string, string>>('GET', '/summaries')
}

export async function generateSummary(
  sessionId: string,
  userText: string,
  assistantText: string,
  expectedRecipients = '',
) {
  return api<{ id: string; summary: string | null }>('POST', '/summaries/generate', {
    id: sessionId,
    user_text: userText,
    assistant_text: assistantText,
    ...(expectedRecipients ? { expected_recipients: expectedRecipients } : {}),
  }, LLM_API_TIMEOUT_MS)
}

export type HistoryToolCall = {
  name: string
  arguments: string
}

export type HistoryMessage = {
  role: 'user' | 'assistant'
  text: string
  /** Provenance from Session JSONL (`kind`); omitted for ordinary chat. */
  kind?: string
  /** ``[SEND:]`` paths extracted before marker strip (assistant turns). */
  sends?: string[]
  /** ``[RECV:]`` paths extracted before marker strip (user uploads). */
  recvs?: string[]
  /** Session JSONL thinking prose only (not tool markers). */
  reasoning?: string
  /** Structured tool_calls projected for SPA tool list (separate from reasoning). */
  tools?: HistoryToolCall[]
  /** ISO-8601 UTC when the JSONL row was appended (display-only). */
  created_at?: string
  /** Whole-turn wall ms for the Cursor-style "thought for Ns" label (display-only). */
  thinking_ms?: number
  /** What this failed/stopped turn already did (display-only). */
  turn_effects?: TurnEffect[]
  /** Editable retry draft, including upload-id attachments (display-only). */
  retry_draft?: RetryDraft
}

export async function fetchHistory(sessionId: string) {
  return api<HistoryMessage[]>('GET', `/sessions/${sessionId}/history`)
}

export type SessionTodo = {
  id: string
  content: string
  status: 'pending' | 'in_progress' | 'completed' | 'cancelled' | string
}

export type SessionTodosResponse = {
  todos: SessionTodo[]
  summary: {
    total: number
    pending: number
    in_progress: number
    completed: number
    cancelled: number
  }
}

/** Workspace ``.psi/todos/{sessionId}.json`` via the ``todo`` tool. */
export async function fetchSessionTodos(sessionId: string) {
  return api<SessionTodosResponse>('GET', `/sessions/${sessionId}/todos`)
}

export type TodoSegmentSummary = {
  id: string
  label: string
  created_at: string
  updated_at: string
  closed_at: string | null
  source: string
  summary: SessionTodosResponse['summary']
}

export type TodoSegmentDetail = TodoSegmentSummary & {
  todos: SessionTodo[]
}

/** Sub-task segments from ``todo`` merge=false boundaries. */
export async function listTodoSegments(sessionId: string) {
  return api<TodoSegmentSummary[]>('GET', `/sessions/${sessionId}/todo-segments`)
}

export async function fetchTodoSegment(sessionId: string, segmentId: string) {
  return api<TodoSegmentDetail>('GET', `/sessions/${sessionId}/todo-segments/${segmentId}`)
}

/** Override a segment label (e.g. with the turn summary). */
export async function setTodoSegmentLabel(sessionId: string, segmentId: string, label: string) {
  return api<TodoSegmentDetail>('POST', `/sessions/${sessionId}/todo-segments/${segmentId}`, { label })
}

export type WorkspaceFileErrorCode =
  | 'upload_changed'
  | 'upload_missing'
  | 'upload_unverifiable'
  | 'forbidden'
  | 'unknown'

/** A failed ``GET /workspace/file``. ``code`` tells the retry flow whether the
 *  attachment is gone, was replaced after upload, or just could not be read. */
export class WorkspaceFileError extends Error {
  readonly code: WorkspaceFileErrorCode
  readonly status: number
  constructor(message: string, code: WorkspaceFileErrorCode, status: number) {
    super(message)
    this.name = 'WorkspaceFileError'
    this.code = code
    this.status = status
  }
}

function workspaceFileErrorCode(status: number, body: { code?: unknown }): WorkspaceFileErrorCode {
  if (status === 409 && body.code === 'upload_changed') return 'upload_changed'
  if (status === 404 && body.code === 'upload_missing') return 'upload_missing'
  // Legacy path-only ledger line: no digest to check the bytes against.
  if (status === 403 && body.code === 'upload_unverifiable') return 'upload_unverifiable'
  if (status === 403) return 'forbidden'
  return 'unknown'
}

// Own fetch rather than ``api()``: that helper flattens every failure to a bare
// Error, and the retry flow needs the HTTP status and the Gateway's ``code``.
export async function readWorkspaceFile(
  path: string,
  sessionId = '',
  root = '',
  timeoutMs: number = DEFAULT_API_TIMEOUT_MS,
) {
  const params = new URLSearchParams({ path })
  // The session id is what lets the Gateway authorize an inbound upload against
  // its ledger; it is not an authorization by itself.
  if (sessionId) params.set('session_id', sessionId)
  if (root) params.set('root', root)
  const controller = new AbortController()
  const timer = timeoutMs > 0 ? setTimeout(() => controller.abort(), timeoutMs) : undefined
  try {
    const r = await fetch(`${G()}/workspace/file?${params.toString()}`, {
      method: 'GET',
      headers: { 'Content-Type': 'application/json' },
      signal: controller.signal,
    })
    if (!r.ok) {
      const body = (await r.json().catch(() => ({ error: r.statusText }))) as { error?: string; code?: unknown }
      throw new WorkspaceFileError(body.error || `HTTP ${r.status}`, workspaceFileErrorCode(r.status, body), r.status)
    }
    return (await r.json()) as { name: string; data: string; path: string }
  } catch (e) {
    if (controller.signal.aborted && timer !== undefined) {
      throw new GatewayTimeoutError(timeoutMs)
    }
    throw e
  } finally {
    if (timer !== undefined) clearTimeout(timer)
  }
}

/** Open the OS file manager and select ``path`` (Gateway local desktop). */
export async function revealWorkspacePath(path: string) {
  return api<{ path: string; ok: boolean }>('POST', '/workspace/reveal', { path })
}

export async function fetchCwd() {
  return api<{ cwd: string }>('GET', '/workspace/cwd')
}

export async function fetchWorkspaceRoots() {
  return api<{ roots: { path: string; label?: string }[] } | string[]>('GET', '/workspace/roots')
}

export type WorkspacePlace = { id: string; label: string; path: string }
export type WorkspaceDrive = { label: string; path: string }
export type BrowseEntry = { name: string; path: string; kind: 'directory' | 'file' | string }
export type BrowseResult = {
  path: string
  parent?: string
  segments?: { name: string; path: string }[]
  entries?: BrowseEntry[]
}

export async function fetchWorkspacePlaces() {
  return api<{ places: WorkspacePlace[]; drives: WorkspaceDrive[] }>('GET', '/workspace/places')
}

export async function browseWorkspace(
  path: string,
  opts: { kind?: 'directory' | 'file' | 'all'; q?: string } = {},
) {
  const params = new URLSearchParams()
  if (path) params.set('path', path)
  params.set('kind', opts.kind || 'directory')
  if (opts.q) params.set('q', opts.q)
  return api<BrowseResult>('GET', `/workspace/browse?${params.toString()}`)
}

/** Answer a tool approval the Session is waiting on. ``false`` when it is no longer waiting. */
export async function answerToolApproval(sessionId: string, requestId: string, approve: boolean): Promise<boolean> {
  try {
    await api('POST', `/sessions/${encodeURIComponent(sessionId)}/approvals/${encodeURIComponent(requestId)}`, { approve })
    return true
  } catch {
    return false
  }
}

export async function streamChat(
  sessionId: string,
  formData: FormData,
  signal?: AbortSignal,
): Promise<ReadableStreamDefaultReader<Uint8Array>> {
  const r = await fetch(G() + `/sessions/${sessionId}/chat`, {
    method: 'POST',
    body: formData,
    signal,
  })
  if (!r.ok) {
    const e = (await r.json().catch(() => ({ error: r.statusText }))) as {
      error?: string
      code?: string
      revision?: string
      recipients?: Recipient[]
    }
    if (r.status === 409 && e.code === 'recipients_changed') {
      throw new RecipientsChangedError(
        e.error || 'recipients changed',
        typeof e.revision === 'string' ? e.revision : '',
        Array.isArray(e.recipients) ? e.recipients : [],
      )
    }
    throw new Error(e.error || `HTTP ${r.status}`)
  }
  if (!r.body) throw new Error('No response body')
  return r.body.getReader()
}

// ---------------------------------------------------------------- Auth (/auth/*)
//
// These endpoints exist only when the Gateway has an auth address (`--auth-endpoint`, `PSI_AUTH_ENDPOINT`,
// `PSI_OFFICIAL_CLOUD_ORIGIN` or an official build's default); otherwise they all 404.
// The frontend must probe `getAuthStatus()` first and use `available` to show either the login entry or the
// local-mode notice; never assume the endpoints exist.
//
// The Gateway holds the token throughout and stores it encrypted; the frontend cannot get it and must not
// store one: a credential in page script means XSS leaks it.

export type AuthStatus = {
  /** Whether the Gateway has a cloud address; when false the other fields mean nothing */
  available: boolean
  endpoint: string
  loggedIn: boolean
  deviceKey: string
  platform: string
  /** False when the keychain is unavailable; the UI should say the credential is not encrypted, not pretend it is safe */
  credentialEncrypted: boolean
}

export type AuthUser = {
  id: string
  displayName: string | null
  avatarUrl: string | null
  createdAt: string
}

export type AuthIdentity = {
  provider: string
  identifier: string
  verifiedAt?: string | null
}

export type AuthDevice = {
  id: string
  platform: string
  name: string | null
  createdAt: string
  lastSeenAt: string | null
  current: boolean
}

export type SendCodeResult = { retryAfter: number }

/**
 * Auth endpoint error.
 *
 * The generic `api()` puts only `error` into the message and drops the rest of the body, but the login UI
 * needs two fields: `retryAfter` (the in-button countdown) and `remaining` (attempts left). Without
 * them the UI would guess seconds and counts, which is worse than showing nothing.
 */
export class AuthApiError extends Error {
  readonly status: number
  readonly retryAfter?: number
  readonly remaining?: number

  constructor(code: string, status: number, retryAfter?: number, remaining?: number) {
    super(code)
    this.name = 'AuthApiError'
    this.status = status
    this.retryAfter = retryAfter
    this.remaining = remaining
  }
}

/** Auth request: same contract as `api()`, but a failure throws AuthApiError and keeps the rate-limit fields. */
async function authApi<T = unknown>(method: string, path: string, body?: unknown): Promise<T> {
  const r = await fetch(G() + path, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  })
  if (!r.ok) {
    const e = (await r.json().catch(() => ({}))) as {
      error?: string
      retryAfter?: number
      remaining?: number
      remainingAttempts?: number
    }
    throw new AuthApiError(
      e.error || `HTTP ${r.status}`,
      r.status,
      typeof e.retryAfter === 'number' ? e.retryAfter : undefined,
      typeof e.remaining === 'number'
        ? e.remaining
        : typeof e.remainingAttempts === 'number'
          ? e.remainingAttempts
          : undefined,
    )
  }
  if (r.status === 204) return undefined as T
  return (await r.json()) as T
}

/** Verify result: an existing user is logged in at once; a new user has `registrationRequired` and goes on to
 * the nickname step and completeAuth.
 *
 * There is no `tempToken` field: the Gateway keeps that credential in process and never sends it to the page. */
export type VerifyResult = {
  token?: string
  isNewUser?: boolean
  user?: AuthUser
  /**
   * New-user flag. The Gateway keeps the registration credential `tempToken` in its own process and never
   * sends it to the page; this boolean replaces it: when true, go to the account creation screen.
   */
  registrationRequired?: boolean
}

/** Probe whether auth is available. A 404 means this Gateway has auth off (or is old); it is not an error. */
export async function getAuthStatus(): Promise<AuthStatus> {
  const r = await fetch(G() + '/auth/status')
  if (r.status === 404) {
    return {
      available: false,
      endpoint: '',
      loggedIn: false,
      deviceKey: '',
      platform: '',
      credentialEncrypted: false,
    }
  }
  if (!r.ok) throw new Error(`HTTP ${r.status}`)
  const data = (await r.json()) as Omit<AuthStatus, 'available'>
  return { ...data, available: true }
}

export async function sendAuthCode(body: { phone?: string; email?: string }): Promise<SendCodeResult> {
  return authApi<SendCodeResult>('POST', '/auth/send-code', body)
}

// The two-step registration's tempToken never enters the browser: the Gateway's AuthManager keeps it
// on verify and uses it on complete, and strips the field from the response body.
//
// An earlier version held it in a module-level `let _pendingTempToken` here. That still put the credential
// in page-script scope (readable by XSS) and kept a mutable module global; moving the state into the
// process fixes both, and the frontend needs no variable at all.
export async function verifyAuthCode(body: {
  code: string
  phone?: string
  email?: string
}): Promise<VerifyResult> {
  return authApi<VerifyResult>('POST', '/auth/verify', body)
}

export async function completeAuth(body: { displayName?: string } = {}): Promise<{
  token?: string
  user?: AuthUser
}> {
  return authApi<{ token?: string; user?: AuthUser }>('POST', '/auth/complete', body)
}

export async function getAuthMe(): Promise<{ user: AuthUser; identities: AuthIdentity[] }> {
  // The cloud /me returns a flat UserOut {id, displayName, avatarUrl, identities}, while the UI
  // consumes {user, identities}. Adapt here, accepting both shapes with defaults for missing fields,
  // so rendering after login cannot crash into a blank screen.
  const raw = await api<Record<string, unknown>>('GET', '/auth/me', undefined, AUTH_API_TIMEOUT_MS)
  const u = (raw.user ?? raw) as Record<string, unknown>
  const ids = (raw.identities ?? u.identities ?? []) as AuthIdentity[]
  return {
    user: {
      id: String(u.id ?? ''),
      displayName: (u.displayName as string | null) ?? null,
      avatarUrl: (u.avatarUrl as string | null) ?? null,
      createdAt: String(u.createdAt ?? ''),
    },
    identities: Array.isArray(ids) ? ids : [],
  }
}

export async function authLogout(): Promise<{ ok: boolean }> {
  return api<{ ok: boolean }>('POST', '/auth/logout', undefined, AUTH_API_TIMEOUT_MS)
}

/** Bind a phone or email to the current account while logged in. Reuses send-code; verification goes to /auth/bind. */
export async function bindAuthIdentity(body: {
  code: string
  phone?: string
  email?: string
}): Promise<{ ok?: boolean }> {
  return api<{ ok?: boolean }>('POST', '/auth/bind', body, AUTH_API_TIMEOUT_MS)
}

/** Unbind a login method. The cloud refuses to unbind the last identity with a 409 conflict. */
export async function unbindAuthIdentity(provider: 'phone' | 'email'): Promise<unknown> {
  return api<unknown>('DELETE', `/auth/identities/${provider}`, undefined, AUTH_API_TIMEOUT_MS)
}

export async function listAuthDevices(): Promise<{ devices: AuthDevice[] }> {
  // The cloud /sessions returns a bare array (field lastUsedAt) while the UI consumes {devices:[…]} (lastSeenAt);
  // normalize here, accepting a bare array, {devices} or {sessions}.
  const raw = await api<unknown>('GET', '/auth/devices', undefined, AUTH_API_TIMEOUT_MS)
  const arr = Array.isArray(raw)
    ? raw
    : ((raw as { devices?: unknown[]; sessions?: unknown[] })?.devices
      ?? (raw as { sessions?: unknown[] })?.sessions
      ?? [])
  const devices: AuthDevice[] = (arr as Record<string, unknown>[]).map((d) => ({
    id: String(d.id ?? ''),
    platform: String(d.platform ?? ''),
    name: (d.name as string | null) ?? null,
    createdAt: String(d.createdAt ?? ''),
    lastSeenAt: (d.lastSeenAt as string | null) ?? (d.lastUsedAt as string | null) ?? null,
    current: Boolean(d.current),
  }))
  return { devices }
}

export async function revokeAuthDevice(deviceId: string): Promise<{ ok: boolean }> {
  return api<{ ok: boolean }>('DELETE', `/auth/devices/${encodeURIComponent(deviceId)}`)
}

export type LanguagePref = {
  language: string
}

/** App UI language, persisted server-side in AppData (port changes per boot). */
export async function fetchLanguage() {
  return api<LanguagePref>('GET', '/ui/prefs/language')
}

export async function saveLanguage(language: string) {
  return api<LanguagePref>('POST', '/ui/prefs/language', { language })
}

