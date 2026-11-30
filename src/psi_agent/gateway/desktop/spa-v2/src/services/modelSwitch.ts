import {
  createAi,
  deleteAi,
  getSessionRecipients,
  listAis,
  type AiInfo,
  type Recipient,
  type RecipientsGuard,
  type SessionInfo,
  type SessionRecipients,
} from './api'
import {
  aiConfigKey,
  DEFAULT_REMOTE_AI,
  FREE_MODEL_CONFIGURED,
  pickPreferredAi,
  readStoredAiId,
} from './bootstrapAi'

/**
 * What the user is told before a task's conversation goes to receivers they have not
 * approved, and how that approval travels.
 *
 * The guard lives in the Gateway: ``POST /sessions/{id}/chat`` (and summary / title
 * generation) refuse with ``409 recipients_changed`` unless the session's stored approval
 * equals the receivers that are live *in that same request*. This module only decides what
 * to ask and which revision to send:
 *
 * - ``expected``: "I believe this revision is live" (nothing to ask, just don't race);
 * - ``approve``: "the user was shown this revision and said yes" (the Gateway stores it, but
 *   only if it is still the live one, so a stale retry can never approve a destination the
 *   user did not see).
 *
 * Two situations need a question: a **rebind** (the bound AI was deleted and the old session
 * id will be re-pointed at another model) and a **change** (the backend exists but its
 * receivers differ from what was approved, or nothing was approved yet for a session that
 * has history). The destination is always a typed backend previewed by the Gateway.
 */

export type BackendRef = { type: 'ai' | 'router'; id: string }

export type SwitchTarget = {
  /** The typed backend the conversation will go to. */
  backend: BackendRef
  /** Pool-side identity of the target AI (``aiConfigKey``); empty for a Router. */
  upstream: string
  /** Old session id to re-point at ``backend`` (``rebind`` only); empty otherwise. */
  rebindId: string
  /** Fingerprint of the recipient set that was shown to the user. */
  fingerprint: string
  /** Gateway revision of the shown set (``changed``); empty for a rebind preview. */
  revision: string
  /** The pool is empty: approval creates the configured free-model default under ``rebindId``. */
  create: boolean
}

export type ModelSwitchPlan = {
  sessionId: string
  reason: 'rebind' | 'changed' | 'fresh-changed'
  /** Who has received the conversation until now (what was approved; may be empty). */
  current: Recipient[]
  /** Who receives it from the next turn on (what the Gateway previewed). */
  next: Recipient[]
  historyMessages: number
  target: SwitchTarget
}

export type BlockedReason = 'lookup' | 'no-target' | 'router-gone'

export type SwitchCheck =
  | { kind: 'ok'; guard: RecipientsGuard }
  | { kind: 'blocked'; reason: BlockedReason }
  | { kind: 'change'; needsConfirm: boolean; plan: ModelSwitchPlan }

/** Hostname only: the dialog must never show a path, query string or key. */
export function recipientFromAi(
  ai: Pick<AiInfo, 'provider' | 'model' | 'base_url'>,
): Recipient {
  let host = ''
  try {
    host = new URL(ai.base_url).hostname
  } catch {
    host = ''
  }
  return {
    role: 'direct',
    label: ai.model,
    provider: ai.provider,
    model: ai.model,
    host,
  }
}

/** With no history there is nothing to reuse, so nothing to confirm. */
export function needsModelSwitchConfirm(historyMessages: number): boolean {
  return historyMessages > 0
}

/** Order-sensitive: fallback order is part of the destination. */
export function recipientsFingerprint(recipients: Recipient[]): string {
  return JSON.stringify(recipients.map((r) => [r.role, r.provider, r.model, r.host, r.label]))
}

type SessionBackend = Pick<SessionInfo, 'id' | 'backend_type' | 'backend_id'> & Partial<Pick<SessionInfo, 'ai_id'>>

function backendOf(session: SessionBackend): BackendRef | null {
  const type = session.backend_type === 'router' ? 'router' : 'ai'
  const id = (type === 'router' ? session.backend_id : session.backend_id || session.ai_id) ?? ''
  return id.trim() ? { type, id: id.trim() } : null
}

/**
 * Decide whether the session may send, and with which guard fields. Read-only: nothing is
 * re-bound here. An older Gateway without the endpoint goes on only when no re-bind is
 * pending (the bound AI is still in the pool).
 */
export async function checkModelSwitch(session: SessionBackend): Promise<SwitchCheck> {
  const bound = backendOf(session)
  if (!bound) return { kind: 'blocked', reason: 'lookup' }

  let own: SessionRecipients
  try {
    own = await getSessionRecipients(session.id)
  } catch {
    // The Gateway could not tell us who receives the conversation. For a router task, or
    // when the bound AI is not in the pool (a re-bind would happen), going on would send
    // the history somewhere unlisted.
    if (bound.type === 'router') return { kind: 'blocked', reason: 'lookup' }
    try {
      const pool = await listAis()
      return pool.some((a) => a.id === bound.id)
        ? { kind: 'ok', guard: {} }
        : { kind: 'blocked', reason: 'lookup' }
    } catch {
      return { kind: 'blocked', reason: 'lookup' }
    }
  }

  const history = own.history_messages

  if (!own.backend.exists) {
    if (own.backend.type === 'router') return { kind: 'blocked', reason: 'router-gone' }
    let pool: AiInfo[]
    try {
      pool = await listAis()
    } catch {
      return { kind: 'blocked', reason: 'lookup' }
    }
    // The target is chosen once, here, and carried along (no re-pick at apply time).
    const chosen = pickPreferredAi(pool, readStoredAiId())
    if (chosen) {
      let preview: SessionRecipients
      try {
        preview = await getSessionRecipients(session.id, { type: 'ai', id: chosen.id })
      } catch {
        return { kind: 'blocked', reason: 'lookup' }
      }
      return {
        kind: 'change',
        needsConfirm: needsModelSwitchConfirm(history),
        plan: {
          sessionId: session.id,
          reason: 'rebind',
          current: own.approved?.recipients ?? [],
          next: preview.recipients,
          historyMessages: history,
          target: {
            backend: { type: 'ai', id: chosen.id },
            upstream: aiConfigKey(chosen),
            rebindId: own.backend.id,
            fingerprint: recipientsFingerprint(preview.recipients),
            revision: '',
            create: false,
          },
        },
      }
    }
    // Empty pool: the configured free-model default is the destination, previewed without
    // creating anything. It exists only after the user approves.
    if (!FREE_MODEL_CONFIGURED) return { kind: 'blocked', reason: 'no-target' }
    const next = [recipientFromAi(DEFAULT_REMOTE_AI)]
    return {
      kind: 'change',
      needsConfirm: needsModelSwitchConfirm(history),
      plan: {
        sessionId: session.id,
        reason: 'rebind',
        current: own.approved?.recipients ?? [],
        next,
        historyMessages: history,
        target: {
          backend: { type: 'ai', id: own.backend.id },
          upstream: aiConfigKey({ ...DEFAULT_REMOTE_AI, api_key_kind: 'free' }),
          rebindId: own.backend.id,
          fingerprint: recipientsFingerprint(next),
          revision: '',
          create: true,
        },
      },
    }
  }

  // The backend exists. Nothing to ask when there is no history (first turn: the Gateway
  // approves it by itself) or when the stored approval is exactly what is live.
  if (!needsModelSwitchConfirm(history) || own.approved?.revision === own.revision) {
    return { kind: 'ok', guard: { expected: own.revision } }
  }
  return {
    kind: 'change',
    needsConfirm: true,
    plan: {
      sessionId: session.id,
      reason: 'changed',
      // A missing approval counts as "differs": the user has not agreed to anything yet.
      current: own.approved?.recipients ?? [],
      next: own.recipients,
      historyMessages: history,
      target: {
        backend: { type: own.backend.type, id: own.backend.id },
        upstream: '',
        rebindId: '',
        fingerprint: recipientsFingerprint(own.recipients),
        revision: own.revision,
        create: false,
      },
    },
  }
}

/** Is the AI the plan previewed still in the pool with the same upstream identity? */
async function targetStillMatches(plan: ModelSwitchPlan): Promise<boolean> {
  const { target } = plan
  if (target.backend.type !== 'ai') return true
  let pool: AiInfo[]
  try {
    pool = await listAis()
  } catch {
    return false
  }
  if (target.create) {
    // The free-model default is created only into an empty pool, and only if it is still
    // the thing that was shown.
    return pool.length === 0 && FREE_MODEL_CONFIGURED
  }
  const hit = pool.find((a) => a.id === target.backend.id)
  if (!hit || aiConfigKey(hit) !== target.upstream) return false
  // The id that will be re-pointed must still be free: if someone re-created it
  // meanwhile, cloning onto it would fail or, worse, mean something else.
  return !(target.rebindId && pool.some((a) => a.id === target.rebindId))
}

async function previewStillMatches(plan: ModelSwitchPlan): Promise<boolean> {
  if (plan.target.create) return true
  try {
    const preview = await getSessionRecipients(plan.sessionId, plan.target.backend)
    return preview.backend.exists && recipientsFingerprint(preview.recipients) === plan.target.fingerprint
  } catch {
    return false
  }
}

export type ApplyResult = { status: 'applied'; guard: RecipientsGuard } | { status: 'stale' }

/**
 * The user approved Continue. Apply exactly the previewed target, verify what the Gateway
 * now lists, and return the revision to send as ``approve``. ``stale`` = the pool or the
 * Gateway no longer match what the user saw (or a step failed): nothing has been sent, and
 * the caller should ask again. Nothing is approved here: approval is stored by the Gateway
 * when the chat call carries it.
 */
export async function applyApprovedSwitch(plan: ModelSwitchPlan): Promise<ApplyResult> {
  const { target } = plan

  if (!target.rebindId) {
    try {
      const live = await getSessionRecipients(plan.sessionId)
      if (
        !live.backend.exists
        || live.backend.type !== target.backend.type
        || live.backend.id !== target.backend.id
        || recipientsFingerprint(live.recipients) !== target.fingerprint
        || live.revision !== target.revision
      ) {
        return { status: 'stale' }
      }
      return { status: 'applied', guard: { approve: live.revision } }
    } catch {
      return { status: 'stale' }
    }
  }

  if (!(await targetStillMatches(plan)) || !(await previewStillMatches(plan))) return { status: 'stale' }

  try {
    // Not swallowed: a conflict here means the id is no longer ours to re-point.
    if (target.create) await createAi({ ...DEFAULT_REMOTE_AI, id: target.rebindId })
    else await createAi({ clone_from: target.backend.id, id: target.rebindId })
  } catch {
    return { status: 'stale' }
  }

  let verified: SessionRecipients | null = null
  try {
    verified = await getSessionRecipients(plan.sessionId)
  } catch {
    verified = null
  }
  if (!verified || !verified.backend.exists || recipientsFingerprint(verified.recipients) !== target.fingerprint) {
    // Put the session back to "pending re-bind" so the next send asks again.
    await deleteAi(target.rebindId).catch(() => {})
    return { status: 'stale' }
  }
  return { status: 'applied', guard: { approve: verified.revision } }
}

/**
 * The user approved a clean start. Returns the exact typed backend the new task must be
 * created on, ``'default'`` for the free-model default into an empty pool, or ``null`` when
 * the pool / Gateway no longer match the preview.
 */
export async function verifyFreshTarget(plan: ModelSwitchPlan): Promise<BackendRef | 'default' | null> {
  if (plan.target.rebindId) {
    if (!(await targetStillMatches(plan)) || !(await previewStillMatches(plan))) return null
    return plan.target.create ? 'default' : plan.target.backend
  }
  try {
    const live = await getSessionRecipients(plan.sessionId)
    const same =
      live.backend.exists
      && live.backend.type === plan.target.backend.type
      && live.backend.id === plan.target.backend.id
      && recipientsFingerprint(live.recipients) === plan.target.fingerprint
    return same ? plan.target.backend : null
  } catch {
    return null
  }
}

/**
 * Clean start on the free-model default: create (or reuse) **exactly** the previewed default
 * and nothing else. ``ensureDefaultAi`` is deliberately not used here: it picks "the
 * preferred AI" when the pool is no longer empty, which would send the new task somewhere
 * the user was not shown. If the pool is no longer empty and does not already hold that
 * exact default, this returns ``null`` and the caller creates nothing.
 */
export async function ensureExactDefaultAi(plan: ModelSwitchPlan): Promise<AiInfo | null> {
  if (!plan.target.create || !FREE_MODEL_CONFIGURED) return null
  const expected = plan.target.upstream
  let pool: AiInfo[]
  try {
    pool = await listAis()
  } catch {
    return null
  }
  const reuse = pool.find((a) => aiConfigKey(a) === expected)
  if (reuse) return reuse
  if (pool.length > 0) return null
  try {
    const created = await createAi({ ...DEFAULT_REMOTE_AI })
    return created?.id && aiConfigKey(created) === expected ? created : null
  } catch {
    return null
  }
}

/** Does this session's own receiver list equal what the user was shown? (new-task check) */
export async function sessionMatchesPreview(sessionId: string, plan: ModelSwitchPlan): Promise<string | null> {
  try {
    const live = await getSessionRecipients(sessionId)
    if (!live.backend.exists) return null
    return recipientsFingerprint(live.recipients) === plan.target.fingerprint ? live.revision : null
  } catch {
    return null
  }
}

/**
 * The AI a task is bound to, read from the live pool with **no** re-bind. ``null`` = it is
 * not there (the caller has already been through ``checkModelSwitch``, so this is a race
 * and the turn must not be sent).
 */
export async function resolveBoundAi(aiId: string): Promise<AiInfo | null> {
  try {
    return (await listAis()).find((a) => a.id === aiId) ?? null
  } catch {
    return null
  }
}
