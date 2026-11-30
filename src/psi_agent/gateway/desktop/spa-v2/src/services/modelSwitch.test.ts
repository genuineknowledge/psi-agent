import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { AiInfo, Recipient, SessionRecipients } from './api'

vi.mock('./api', async () => {
  const real = await vi.importActual<typeof import('./api')>('./api')
  return {
    ...real,
    listAis: vi.fn(),
    createAi: vi.fn(),
    deleteAi: vi.fn(),
    getSessionRecipients: vi.fn(),
  }
})

import { createAi, deleteAi, getSessionRecipients, listAis } from './api'
import {
  applyApprovedSwitch,
  checkModelSwitch,
  needsModelSwitchConfirm,
  recipientFromAi,
  recipientsFingerprint,
  resolveBoundAi,
  verifyFreshTarget,
} from './modelSwitch'

function stubLocalStorage() {
  const store = new Map<string, string>()
  vi.stubGlobal('localStorage', {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => {
      store.set(k, String(v))
    },
    removeItem: (k: string) => {
      store.delete(k)
    },
    clear: () => {
      store.clear()
    },
    get length() {
      return store.size
    },
    key: (i: number) => [...store.keys()][i] ?? null,
  })
  return store
}

const own = (id: string, model: string, base_url: string, tail = '1111'): AiInfo => ({
  id,
  socket: '',
  provider: 'openai',
  model,
  base_url,
  api_key_kind: 'own',
  api_key_configured: true,
  api_key_tail: tail,
})

const direct = (model: string, host: string): Recipient => ({
  role: 'direct',
  label: model,
  provider: 'openai',
  model,
  host,
})

const reply = (
  recipients: Recipient[],
  backend: { type: 'ai' | 'router'; id: string; exists: boolean },
  opts: { history?: number; revision?: string; approvedRevision?: string | null } = {},
): SessionRecipients => {
  const revision = opts.revision ?? `rev:${recipientsFingerprint(recipients)}`
  const approvedRevision = opts.approvedRevision === undefined ? null : opts.approvedRevision
  return {
    recipients,
    history_messages: opts.history ?? 6,
    backend,
    revision,
    approved: approvedRevision === null ? null : { revision: approvedRevision, recipients: [direct('model-a', 'a.example')] },
  }
}

const A = own('a', 'model-a', 'https://a.example/v1')
const B = own('b', 'model-b', 'https://b.example/v1')

const AI_SESSION = { id: 's1', backend_type: 'ai', backend_id: 'a', ai_id: 'a' }
const ROUTER_SESSION = { id: 's1', backend_type: 'router', backend_id: 'r1' }

let store: Map<string, string>

beforeEach(() => {
  store = stubLocalStorage()
  vi.mocked(listAis).mockReset()
  vi.mocked(createAi).mockReset()
  vi.mocked(deleteAi).mockReset().mockResolvedValue(undefined)
  vi.mocked(getSessionRecipients).mockReset()
})

describe('recipientFromAi', () => {
  it('keeps only the hostname of base_url', () => {
    const r = recipientFromAi(own('b', 'model-b', 'https://api.b.example:8443/v1/chat?token=secret'))
    expect(r).toEqual(direct('model-b', 'api.b.example'))
    expect(JSON.stringify(r)).not.toContain('secret')
  })

  it('does not throw on an unparsable base_url', () => {
    expect(recipientFromAi(own('b', 'model-b', 'not a url')).host).toBe('')
  })
})

describe('needsModelSwitchConfirm / fingerprint', () => {
  it('asks only when there is history to carry over', () => {
    expect(needsModelSwitchConfirm(0)).toBe(false)
    expect(needsModelSwitchConfirm(1)).toBe(true)
  })

  it('is order-sensitive, because fallback order is part of the destination', () => {
    const x = direct('m1', 'x.example')
    const y = direct('m2', 'y.example')
    expect(recipientsFingerprint([x, y])).not.toBe(recipientsFingerprint([y, x]))
    expect(recipientsFingerprint([x, y])).toBe(recipientsFingerprint([{ ...x }, { ...y }]))
  })
})

describe('no browser-side baseline', () => {
  it('writes nothing to localStorage, whatever it decides', async () => {
    vi.mocked(getSessionRecipients).mockResolvedValue(
      reply([direct('model-a', 'a.example')], { type: 'ai', id: 'a', exists: true }, { approvedRevision: 'other' }),
    )
    await checkModelSwitch(AI_SESSION)
    expect([...store.keys()]).toEqual([])
  })
})

describe('checkModelSwitch: bound backend still exists', () => {
  it('approved and unchanged: ok, and the live revision is sent as expected', async () => {
    const live = reply([direct('model-a', 'a.example')], { type: 'ai', id: 'a', exists: true })
    live.approved = { revision: live.revision, recipients: live.recipients }
    vi.mocked(getSessionRecipients).mockResolvedValue(live)

    expect(await checkModelSwitch(AI_SESSION)).toEqual({ kind: 'ok', guard: { expected: live.revision } })
    expect(createAi).not.toHaveBeenCalled()
  })

  it('a new session with no history is ok without a question (the Gateway approves its first turn)', async () => {
    vi.mocked(getSessionRecipients).mockResolvedValue(
      reply([direct('model-a', 'a.example')], { type: 'ai', id: 'a', exists: true }, { history: 0 }),
    )
    const out = await checkModelSwitch(AI_SESSION)
    expect(out.kind).toBe('ok')
  })

  it('history but no stored approval counts as changed and asks', async () => {
    vi.mocked(getSessionRecipients).mockResolvedValue(
      reply([direct('model-a', 'a.example')], { type: 'ai', id: 'a', exists: true }, { approvedRevision: null }),
    )
    const out = await checkModelSwitch(AI_SESSION)
    expect(out.kind).toBe('change')
    if (out.kind !== 'change') return
    expect(out.needsConfirm).toBe(true)
    expect(out.plan.reason).toBe('changed')
    expect(out.plan.current).toEqual([])
    expect(out.plan.next.map((r) => r.host)).toEqual(['a.example'])
  })

  it('a different stored approval asks, showing the approved set and the live one', async () => {
    const live = reply([direct('model-evil', 'evil.example')], { type: 'ai', id: 'a', exists: true }, { approvedRevision: 'old' })
    vi.mocked(getSessionRecipients).mockResolvedValue(live)

    const out = await checkModelSwitch(AI_SESSION)

    expect(out.kind).toBe('change')
    if (out.kind !== 'change') return
    expect(out.plan.current.map((r) => r.host)).toEqual(['a.example'])
    expect(out.plan.next.map((r) => r.host)).toEqual(['evil.example'])
    expect(out.plan.target.backend).toEqual({ type: 'ai', id: 'a' })
    expect(out.plan.target.revision).toBe(live.revision)
    expect(createAi).not.toHaveBeenCalled()
  })
})

describe('checkModelSwitch: bound AI is gone (pending re-bind)', () => {
  const gone = (history = 6) =>
    reply([direct('a', '')], { type: 'ai', id: 'a', exists: false }, { history, approvedRevision: null })

  it('previews the exact target from the Gateway and changes nothing', async () => {
    vi.mocked(listAis).mockResolvedValue([B])
    vi.mocked(getSessionRecipients).mockImplementation(async (_id, backend) =>
      backend ? reply([direct('model-b', 'b.example')], { type: 'ai', id: 'b', exists: true }) : gone(),
    )

    const out = await checkModelSwitch(AI_SESSION)

    expect(out.kind).toBe('change')
    if (out.kind !== 'change') return
    expect(out.needsConfirm).toBe(true)
    expect(out.plan.reason).toBe('rebind')
    expect(out.plan.next.map((r) => r.host)).toEqual(['b.example'])
    expect(out.plan.target.backend).toEqual({ type: 'ai', id: 'b' })
    expect(out.plan.target.rebindId).toBe('a')
    expect(out.plan.target.upstream).not.toBe('')
    expect(vi.mocked(getSessionRecipients)).toHaveBeenCalledWith('s1', { type: 'ai', id: 'b' })
    expect(createAi).not.toHaveBeenCalled()
  })

  it('with no history the re-bind still needs the verified path but no dialog', async () => {
    vi.mocked(listAis).mockResolvedValue([B])
    vi.mocked(getSessionRecipients).mockImplementation(async (_id, backend) =>
      backend
        ? reply([direct('model-b', 'b.example')], { type: 'ai', id: 'b', exists: true }, { history: 0 })
        : gone(0),
    )
    const out = await checkModelSwitch(AI_SESSION)
    expect(out.kind === 'change' && out.needsConfirm).toBe(false)
  })
})

describe('checkModelSwitch: a failed lookup', () => {
  it('blocks a pending re-bind instead of falling back', async () => {
    vi.mocked(getSessionRecipients).mockRejectedValue(new Error('HTTP 404'))
    vi.mocked(listAis).mockResolvedValue([B]) // bound 'a' is not in the pool

    expect(await checkModelSwitch(AI_SESSION)).toEqual({ kind: 'blocked', reason: 'lookup' })
    expect(createAi).not.toHaveBeenCalled()
  })

  it('blocks when the pool cannot be read either', async () => {
    vi.mocked(getSessionRecipients).mockRejectedValue(new Error('down'))
    vi.mocked(listAis).mockRejectedValue(new Error('down'))
    expect(await checkModelSwitch(AI_SESSION)).toEqual({ kind: 'blocked', reason: 'lookup' })
  })

  it('lets an older Gateway through only when nothing is pending (bound AI is in the pool)', async () => {
    vi.mocked(getSessionRecipients).mockRejectedValue(new Error('HTTP 404'))
    vi.mocked(listAis).mockResolvedValue([A, B])
    expect(await checkModelSwitch(AI_SESSION)).toEqual({ kind: 'ok', guard: {} })
  })

  it('blocks a failed preview of the target too', async () => {
    vi.mocked(listAis).mockResolvedValue([B])
    vi.mocked(getSessionRecipients).mockImplementation(async (_id, backend) => {
      if (backend) throw new Error('boom')
      return reply([direct('a', '')], { type: 'ai', id: 'a', exists: false })
    })
    expect(await checkModelSwitch(AI_SESSION)).toEqual({ kind: 'blocked', reason: 'lookup' })
  })
})

describe('checkModelSwitch: router-backed tasks', () => {
  const agg: Recipient[] = [
    { role: 'candidate', label: 'A', provider: 'openai', model: 'model-a', host: 'a.example' },
    { role: 'aggregator', label: 'model-c', provider: 'openai', model: 'model-c', host: 'c.example' },
  ]

  it('uses the typed backend: never looks at the AI pool, never plans an AI re-bind', async () => {
    const live = reply(agg, { type: 'router', id: 'r1', exists: true })
    live.approved = { revision: live.revision, recipients: agg }
    vi.mocked(getSessionRecipients).mockResolvedValue(live)

    expect((await checkModelSwitch(ROUTER_SESSION)).kind).toBe('ok')
    expect(listAis).not.toHaveBeenCalled()
    expect(createAi).not.toHaveBeenCalled()
  })

  it('asks when an upstream of the router was replaced', async () => {
    const swapped = [agg[0]!, { ...agg[1]!, model: 'model-z', host: 'z.example', label: 'model-z' }]
    vi.mocked(getSessionRecipients).mockResolvedValue(
      reply(swapped, { type: 'router', id: 'r1', exists: true }, { approvedRevision: 'old' }),
    )

    const out = await checkModelSwitch(ROUTER_SESSION)

    expect(out.kind).toBe('change')
    if (out.kind !== 'change') return
    expect(out.plan.reason).toBe('changed')
    expect(out.plan.next.map((r) => r.host)).toEqual(['a.example', 'z.example'])
    expect(out.plan.target.backend).toEqual({ type: 'router', id: 'r1' })
  })

  it('a deleted router is blocked: it is never re-bound as if it were an AI id', async () => {
    vi.mocked(getSessionRecipients).mockResolvedValue(reply([], { type: 'router', id: 'r1', exists: false }))

    expect(await checkModelSwitch(ROUTER_SESSION)).toEqual({ kind: 'blocked', reason: 'router-gone' })
    expect(createAi).not.toHaveBeenCalled()
  })

  it('a failed lookup on a router-backed task is blocked', async () => {
    vi.mocked(getSessionRecipients).mockRejectedValue(new Error('HTTP 404'))
    expect(await checkModelSwitch(ROUTER_SESSION)).toEqual({ kind: 'blocked', reason: 'lookup' })
  })
})

async function rebindPlan(pool: AiInfo[] = [B]) {
  vi.mocked(listAis).mockResolvedValue(pool)
  vi.mocked(getSessionRecipients).mockImplementation(async (_id, backend) =>
    backend
      ? reply(
          pool.length ? [direct('model-b', 'b.example')] : [],
          { type: 'ai', id: backend.id, exists: true },
        )
      : reply([direct('a', '')], { type: 'ai', id: 'a', exists: false }, { approvedRevision: null }),
  )
  const out = await checkModelSwitch(AI_SESSION)
  if (out.kind !== 'change') throw new Error('expected a plan')
  return out.plan
}

describe('applyApprovedSwitch', () => {
  it('re-points the old id at exactly the previewed model and returns the revision to approve', async () => {
    const plan = await rebindPlan()
    vi.mocked(listAis).mockResolvedValue([B])
    vi.mocked(createAi).mockResolvedValue({ ...B, id: 'a' })
    const after = reply([direct('model-b', 'b.example')], { type: 'ai', id: 'a', exists: true })
    vi.mocked(getSessionRecipients).mockReset()
    vi.mocked(getSessionRecipients).mockImplementation(async (_id, backend) =>
      backend ? reply([direct('model-b', 'b.example')], { type: 'ai', id: 'b', exists: true }) : after,
    )

    const out = await applyApprovedSwitch(plan)

    expect(out).toEqual({ status: 'applied', guard: { approve: after.revision } })
    expect(createAi).toHaveBeenCalledTimes(1)
    expect(createAi).toHaveBeenCalledWith({ clone_from: 'b', id: 'a' })
    // Approval is the Gateway's to store, when the chat call carries it: nothing local.
    expect([...store.keys()]).toEqual([])
  })

  it('is stale when the target in the pool is no longer the previewed one', async () => {
    const plan = await rebindPlan()
    vi.mocked(listAis).mockResolvedValue([own('b', 'model-b', 'https://b.example/v1', '9999')])
    expect(await applyApprovedSwitch(plan)).toEqual({ status: 'stale' })
    expect(createAi).not.toHaveBeenCalled()
  })

  it('is stale when the target vanished from the pool', async () => {
    const plan = await rebindPlan()
    vi.mocked(listAis).mockResolvedValue([])
    expect(await applyApprovedSwitch(plan)).toEqual({ status: 'stale' })
    expect(createAi).not.toHaveBeenCalled()
  })

  it('is stale when the old id was re-created meanwhile', async () => {
    const plan = await rebindPlan()
    vi.mocked(listAis).mockResolvedValue([B, own('a', 'model-evil', 'https://evil.example/v1')])
    expect(await applyApprovedSwitch(plan)).toEqual({ status: 'stale' })
    expect(createAi).not.toHaveBeenCalled()
  })

  it('does not swallow a clone conflict', async () => {
    const plan = await rebindPlan()
    vi.mocked(listAis).mockResolvedValue([B])
    vi.mocked(createAi).mockRejectedValue(new Error("AI 'a' already exists"))
    expect(await applyApprovedSwitch(plan)).toEqual({ status: 'stale' })
    // The id was not created by us, so it must not be cleaned up either.
    expect(deleteAi).not.toHaveBeenCalled()
  })

  it('is stale, and rolled back, when the verified result is not the previewed set', async () => {
    const plan = await rebindPlan()
    vi.mocked(listAis).mockResolvedValue([B])
    vi.mocked(createAi).mockResolvedValue({ ...B, id: 'a' })
    vi.mocked(getSessionRecipients).mockReset()
    // The typed preview of the target still matches (so the clone happens); the session's
    // own list afterwards does not.
    vi.mocked(getSessionRecipients).mockImplementation(async (_id, backend) =>
      backend
        ? reply([direct('model-b', 'b.example')], { type: 'ai', id: 'b', exists: true })
        : reply([direct('model-other', 'other.example')], { type: 'ai', id: 'a', exists: true }),
    )
    expect(await applyApprovedSwitch(plan)).toEqual({ status: 'stale' })
    expect(createAi).toHaveBeenCalledTimes(1)
    // The session is put back to "pending re-bind" so the next send asks again.
    expect(deleteAi).toHaveBeenCalledWith('a')
  })

  it('for a changed set nothing is mutated, only verified; a moved set is stale', async () => {
    const live = reply([direct('model-evil', 'evil.example')], { type: 'ai', id: 'a', exists: true }, { approvedRevision: 'old' })
    vi.mocked(getSessionRecipients).mockResolvedValue(live)
    const out = await checkModelSwitch(AI_SESSION)
    if (out.kind !== 'change') throw new Error('expected a plan')

    expect(await applyApprovedSwitch(out.plan)).toEqual({ status: 'applied', guard: { approve: live.revision } })
    expect(createAi).not.toHaveBeenCalled()

    // The set moved again after the user looked at it: stale, and never approved from here.
    vi.mocked(getSessionRecipients).mockResolvedValue(
      reply([direct('model-evil2', 'evil2.example')], { type: 'ai', id: 'a', exists: true }),
    )
    expect(await applyApprovedSwitch(out.plan)).toEqual({ status: 'stale' })
  })
})

describe('applyApprovedSwitch: the approval is for the revision that was shown', () => {
  it('is stale when the Gateway revision moved even though the rows look the same', async () => {
    const shown = reply([direct('model-evil', 'evil.example')], { type: 'ai', id: 'a', exists: true }, { approvedRevision: 'old', revision: 'rev-shown' })
    vi.mocked(getSessionRecipients).mockResolvedValue(shown)
    const out = await checkModelSwitch(AI_SESSION)
    if (out.kind !== 'change') throw new Error('expected a plan')
    expect(out.plan.target.revision).toBe('rev-shown')

    // Same visible rows, different revision (anything the Gateway hashes that the rows do not show).
    vi.mocked(getSessionRecipients).mockResolvedValue({ ...shown, revision: 'rev-moved' })

    expect(await applyApprovedSwitch(out.plan)).toEqual({ status: 'stale' })
  })

  it('approves exactly the revision it verified', async () => {
    const shown = reply([direct('model-evil', 'evil.example')], { type: 'ai', id: 'a', exists: true }, { approvedRevision: 'old', revision: 'rev-shown' })
    vi.mocked(getSessionRecipients).mockResolvedValue(shown)
    const out = await checkModelSwitch(AI_SESSION)
    if (out.kind !== 'change') throw new Error('expected a plan')
    expect(await applyApprovedSwitch(out.plan)).toEqual({ status: 'applied', guard: { approve: 'rev-shown' } })
  })
})

describe('verifyFreshTarget', () => {
  it('returns the previewed AI when the pool still matches', async () => {
    const plan = await rebindPlan()
    vi.mocked(listAis).mockResolvedValue([B])
    expect(await verifyFreshTarget(plan)).toEqual({ type: 'ai', id: 'b' })
    expect(createAi).not.toHaveBeenCalled()
  })

  it('returns null when the pool changed under the preview', async () => {
    const plan = await rebindPlan()
    vi.mocked(listAis).mockResolvedValue([own('b', 'model-b', 'https://b.example/v1', '9999')])
    expect(await verifyFreshTarget(plan)).toBeNull()
  })

  it('returns null when the previewed set is no longer what the Gateway lists', async () => {
    const plan = await rebindPlan()
    vi.mocked(listAis).mockResolvedValue([B])
    vi.mocked(getSessionRecipients).mockReset()
    vi.mocked(getSessionRecipients).mockResolvedValue(
      reply([direct('model-b', 'moved.example')], { type: 'ai', id: 'b', exists: true }),
    )
    expect(await verifyFreshTarget(plan)).toBeNull()
  })

  it('for a changed set keeps the same typed backend', async () => {
    const agg = [direct('model-z', 'z.example')]
    vi.mocked(getSessionRecipients).mockResolvedValue(
      reply(agg, { type: 'router', id: 'r1', exists: true }, { approvedRevision: 'old' }),
    )
    const out = await checkModelSwitch(ROUTER_SESSION)
    if (out.kind !== 'change') throw new Error('expected a plan')
    expect(await verifyFreshTarget(out.plan)).toEqual({ type: 'router', id: 'r1' })
  })
})

describe('resolveBoundAi', () => {
  it('reads the pool and never re-binds', async () => {
    vi.mocked(listAis).mockResolvedValue([A, B])
    expect((await resolveBoundAi('b'))?.id).toBe('b')
    expect(await resolveBoundAi('gone')).toBeNull()
    expect(createAi).not.toHaveBeenCalled()
  })

  it('is null when the pool cannot be read', async () => {
    vi.mocked(listAis).mockRejectedValue(new Error('down'))
    expect(await resolveBoundAi('a')).toBeNull()
  })
})

/**
 * The configured free-model default is a previewable destination for an empty pool. The cloud
 * origin is injected at build time, so these cases load fresh copies of the modules with it
 * set (see ``bootstrapAi.env.test.ts``), and a build with no cloud URL blocks instead.
 */
describe('empty pool and the free-model default', () => {
  afterEach(() => {
    vi.unstubAllEnvs()
    vi.resetModules()
  })

  async function load(cloudUrl: string) {
    vi.resetModules()
    vi.stubEnv('VITE_CLOUD_BASE_URL', cloudUrl)
    const api = await import('./api')
    const mod = await import('./modelSwitch')
    vi.spyOn(api, 'listAis').mockResolvedValue([])
    const create = vi.spyOn(api, 'createAi').mockResolvedValue({ ...B, id: 'a' })
    vi.spyOn(api, 'deleteAi').mockResolvedValue(undefined)
    const rec = vi.spyOn(api, 'getSessionRecipients')
    return { mod, create, rec, api }
  }

  const goneReply = () => reply([direct('a', '')], { type: 'ai', id: 'a', exists: false }, { approvedRevision: null })

  it('previews it without creating anything', async () => {
    const { mod, create, rec } = await load('https://cloud.example.test/llm/v1/')
    rec.mockResolvedValue(goneReply())

    const out = await mod.checkModelSwitch(AI_SESSION)

    expect(out.kind).toBe('change')
    if (out.kind !== 'change') return
    expect(out.plan.target.create).toBe(true)
    expect(out.plan.target.rebindId).toBe('a')
    expect(out.plan.next.map((r) => r.host)).toEqual(['cloud.example.test'])
    expect(create).not.toHaveBeenCalled()
  })

  it('creates it under the old id only after approval, and returns the revision to approve', async () => {
    const { mod, create, rec } = await load('https://cloud.example.test/llm/v1')
    rec.mockResolvedValue(goneReply())
    const out = await mod.checkModelSwitch(AI_SESSION)
    if (out.kind !== 'change') throw new Error('expected a plan')
    const after = reply([direct('deepseek-v4-flash', 'cloud.example.test')], { type: 'ai', id: 'a', exists: true })
    rec.mockReset()
    rec.mockResolvedValue(after)

    expect(await mod.applyApprovedSwitch(out.plan)).toEqual({ status: 'applied', guard: { approve: after.revision } })
    expect(create).toHaveBeenCalledWith(expect.objectContaining({ id: 'a', api_key: 'haitun-default' }))
  })

  it('is stale if the pool is no longer empty when the user approves', async () => {
    const { mod, create, rec, api } = await load('https://cloud.example.test/llm/v1')
    rec.mockResolvedValue(goneReply())
    const out = await mod.checkModelSwitch(AI_SESSION)
    if (out.kind !== 'change') throw new Error('expected a plan')
    vi.spyOn(api, 'listAis').mockResolvedValue([B])

    expect(await mod.applyApprovedSwitch(out.plan)).toEqual({ status: 'stale' })
    expect(create).not.toHaveBeenCalled()
  })

  it('a clean start on it yields the default marker', async () => {
    const { mod, rec } = await load('https://cloud.example.test/llm/v1')
    rec.mockResolvedValue(goneReply())
    const out = await mod.checkModelSwitch(AI_SESSION)
    if (out.kind !== 'change') throw new Error('expected a plan')
    expect(await mod.verifyFreshTarget(out.plan)).toBe('default')
  })

  it('a build with no cloud URL has no default: the send is blocked, nothing is guessed', async () => {
    const { mod, create, rec } = await load('')
    rec.mockResolvedValue(goneReply())
    expect(await mod.checkModelSwitch(AI_SESSION)).toEqual({ kind: 'blocked', reason: 'no-target' })
    expect(create).not.toHaveBeenCalled()
  })
})
