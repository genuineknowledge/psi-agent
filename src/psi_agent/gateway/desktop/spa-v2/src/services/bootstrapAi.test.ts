import { beforeEach, describe, expect, it, vi } from 'vitest'
import { translate, type Language, type TranslateFn } from '../i18n'
import type { AiInfo } from './api'
import {
  dedupeAisForDisplay,
  DEFAULT_REMOTE_AI,
  ensureSessionAi,
  FREE_MODEL_CONFIGURED,
  hydrateAiForSessions,
  isPlaceholderAi,
  labelAisForDisplay,
  maskApiKeyTip,
  pickPreferredAi,
  PLACEHOLDER_API_KEY,
  readAiAlias,
  writeAiAlias,
} from './bootstrapAi'

vi.mock('./api', () => ({
  listAis: vi.fn(),
  createAi: vi.fn(),
  deleteAi: vi.fn(),
}))

import { createAi, deleteAi, listAis } from './api'

const tFor =
  (language: Language): TranslateFn =>
  (key, vars) =>
    translate(language, key, vars)
const zhT = tFor('zh-CN')
const enT = tFor('en-US')
const twT = tFor('zh-TW')
const CJK = /[\u4e00-\u9fff]/

/** Node vitest has no DOM storage; alias helpers need a minimal stub. */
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
  })
}

/** The old Gateway's response shape, with a plaintext `api_key`.
 *  Current servers no longer return it, but the compatibility branch must keep working, so these
 *  cases also guard the fallback path for an old Gateway. */
const ai = (partial: Partial<AiInfo> & Pick<AiInfo, 'id' | 'api_key'>): AiInfo => ({
  id: partial.id,
  socket: partial.socket ?? '',
  provider: partial.provider ?? 'deepseek',
  model: partial.model ?? 'deepseek-v4-flash',
  api_key: partial.api_key,
  base_url: partial.base_url ?? 'https://api.deepseek.com/v1',
})

/** The current Gateway's response shape: no `api_key`, only the server's kind and last 4 characters. */
const aiK1 = (
  partial: Partial<AiInfo> & Pick<AiInfo, 'id' | 'api_key_kind'>,
): AiInfo => ({
  id: partial.id,
  socket: partial.socket ?? '',
  provider: partial.provider ?? 'deepseek',
  model: partial.model ?? 'deepseek-v4-flash',
  api_key_kind: partial.api_key_kind,
  api_key_configured: partial.api_key_configured ?? partial.api_key_kind !== 'none',
  api_key_tail: partial.api_key_tail ?? '',
  base_url: partial.base_url ?? 'https://api.deepseek.com/v1',
})

describe('DEFAULT_REMOTE_AI', () => {
  /**
   * These three values are a contract with `gateway/desktop/_free_model.py`. The Gateway
   * only swaps the placeholder for a login token when the key matches AND the
   * base_url is same-origin with the account service. Drift on either side means
   * the free model ships a placeholder and the cloud answers 401 — a failure the
   * SPA's own tests would otherwise never see.
   */
  it('keeps the placeholder key so the Gateway substitutes a token', () => {
    expect(DEFAULT_REMOTE_AI.api_key).toBe(PLACEHOLDER_API_KEY)
  })

  it('uses the injected cloud base URL, or empty when the build has none', () => {
    if (FREE_MODEL_CONFIGURED) {
      expect(DEFAULT_REMOTE_AI.base_url).toMatch(/^https?:\/\/.+\/llm\/v1$/)
    } else {
      expect(DEFAULT_REMOTE_AI.base_url).toBe('')
    }
  })

  it('is treated as a placeholder AI, so real keys still win', () => {
    expect(isPlaceholderAi(DEFAULT_REMOTE_AI)).toBe(true)
  })
})

describe('dedupeAisForDisplay', () => {
  it('collapses same config different ids; keeps preferred', () => {
    const a = ai({
      id: 'a',
      api_key: PLACEHOLDER_API_KEY,
      provider: 'openai',
      model: 'deepseek-v4-flash',
      base_url: 'https://cloud.example.test/llm/v1/',
    })
    const b = ai({
      id: 'b',
      api_key: PLACEHOLDER_API_KEY,
      provider: 'openai',
      model: 'deepseek-v4-flash',
      base_url: 'https://cloud.example.test/llm/v1',
    })
    expect(dedupeAisForDisplay([a, b]).map((x) => x.id)).toEqual(['a'])
    expect(dedupeAisForDisplay([a, b], 'b').map((x) => x.id)).toEqual(['b'])
  })

  it('keeps rows that differ by api_key', () => {
    const free = ai({ id: 'free', api_key: PLACEHOLDER_API_KEY, provider: 'openai' })
    const real = ai({ id: 'real', api_key: 'sk-real', provider: 'openai' })
    expect(dedupeAisForDisplay([free, real]).map((x) => x.id).sort()).toEqual(['free', 'real'])
  })
})

describe('labelAisForDisplay', () => {
  beforeEach(() => {
    stubLocalStorage()
  })

  it('numbers colliding model names and tags free vs own key', () => {
    const free = ai({
      id: 'free',
      api_key: PLACEHOLDER_API_KEY,
      provider: 'openai',
      model: 'deepseek-v4-flash',
      base_url: 'https://cloud.example.test/llm/v1',
    })
    const paidA = ai({ id: 'a', api_key: 'sk-aaaa1111', model: 'deepseek-v4-flash' })
    const paidB = ai({ id: 'b', api_key: 'sk-bbbb2222', model: 'deepseek-v4-flash' })
    const rows = labelAisForDisplay([free, paidA, paidB], null, zhT)
    expect(rows.map((r) => r.title)).toEqual([
      'deepseek-v4-flash (1)',
      'deepseek-v4-flash (2)',
      'deepseek-v4-flash (3)',
    ])
    expect(rows[0]?.subtitle).toContain('免费')
    expect(rows[1]?.subtitle).toContain('···1111')
    expect(rows[2]?.subtitle).toContain('···2222')
  })

  it('free and own-key rows follow the UI language', () => {
    const free = ai({ id: 'free', api_key: PLACEHOLDER_API_KEY, provider: 'openai' })
    const own = ai({ id: 'own', api_key: 'sk-aaaa1111', provider: 'deepseek', model: 'm2' })
    const en = labelAisForDisplay([free, own], null, enT)
    expect(en[0]?.subtitle).toBe('Free · openai')
    expect(en[1]?.subtitle).toBe('Own key ···1111 · deepseek')
    for (const r of en) expect(`${r.title} ${r.subtitle}`).not.toMatch(CJK)
    const tw = labelAisForDisplay([free, own], null, twT)
    expect(tw[0]?.subtitle).toBe('免費 · openai')
    expect(tw[1]?.subtitle).toBe('自有 Key ···1111 · deepseek')
  })

  it('unnamed model and missing key follow the UI language', () => {
    const blank = ai({ id: '', api_key: 'sk-x', model: '' })
    expect(labelAisForDisplay([blank], null, enT)[0]?.title).toBe('Unnamed model')
    expect(labelAisForDisplay([blank], null, zhT)[0]?.title).toBe('未命名模型')
    expect(maskApiKeyTip('', enT)).toBe('No key')
    expect(maskApiKeyTip('', enT)).not.toMatch(CJK)
  })

  it('uses alias as title and still numbers collisions', () => {
    const a = ai({ id: 'a', api_key: 'sk-a', model: 'm' })
    const b = ai({ id: 'b', api_key: 'sk-b', model: 'm' })
    writeAiAlias(a, '工作')
    writeAiAlias(b, '工作')
    const rows = labelAisForDisplay([a, b], null, zhT)
    expect(rows.map((r) => r.title)).toEqual(['工作 (1)', '工作 (2)'])
  })
})

describe('maskApiKeyTip / aliases', () => {
  beforeEach(() => {
    stubLocalStorage()
  })

  it('masks to last 4', () => {
    expect(maskApiKeyTip('sk-abcdefgh', zhT)).toBe('···efgh')
    expect(maskApiKeyTip('', zhT)).toBe('无 Key')
  })

  it('stores aliases by config key', () => {
    const a = ai({ id: 'a', api_key: 'sk-x' })
    const twin = ai({ id: 'other-id', api_key: 'sk-x' })
    writeAiAlias(a, '办公室')
    expect(readAiAlias(twin)).toBe('办公室')
    writeAiAlias(a, '')
    expect(readAiAlias(twin)).toBeNull()
  })
})

describe('isPlaceholderAi', () => {
  it('detects haitun-default and empty keys', () => {
    expect(isPlaceholderAi(ai({ id: '1', api_key: PLACEHOLDER_API_KEY }))).toBe(true)
    expect(isPlaceholderAi(ai({ id: '2', api_key: '' }))).toBe(true)
    expect(isPlaceholderAi(ai({ id: '3', api_key: 'sk-real' }))).toBe(false)
  })
})

/**
 * `GET /ais` returns no `api_key`. The groups above use the compatibility branch (old Gateway); this one
 * uses the new fields, or "no key in the response" would have no frontend test, and that is exactly where
 * the compatibility branch's visible behavior can break.
 */
describe('响应形状（无 api_key）', () => {
  beforeEach(() => {
    stubLocalStorage()
  })

  it('按 api_key_kind 判定免费/自有，不依赖明文密钥', () => {
    expect(isPlaceholderAi(aiK1({ id: '1', api_key_kind: 'free' }))).toBe(true)
    expect(isPlaceholderAi(aiK1({ id: '2', api_key_kind: 'none' }))).toBe(true)
    expect(isPlaceholderAi(aiK1({ id: '3', api_key_kind: 'own', api_key_tail: 'real' }))).toBe(false)
  })

  it('真 Key 仍优先于未选中的免费项', () => {
    const free = aiK1({ id: 'free', api_key_kind: 'free', provider: 'openai' })
    const real = aiK1({ id: 'real', api_key_kind: 'own', api_key_tail: 'aaaa' })
    expect(pickPreferredAi([free, real])?.id).toBe('real')
    // An explicitly selected free entry is still respected.
    expect(pickPreferredAi([free, real], 'free')?.id).toBe('free')
  })

  it('副标题用服务端给的末 4 位，不再需要完整密钥', () => {
    const free = aiK1({
      id: 'free',
      api_key_kind: 'free',
      provider: 'openai',
      base_url: 'https://cloud.example.test/llm/v1',
    })
    const paid = aiK1({ id: 'a', api_key_kind: 'own', api_key_tail: '1111' })
    const rows = labelAisForDisplay([free, paid], null, zhT)
    expect(rows[0]?.subtitle).toContain('免费')
    expect(rows[1]?.subtitle).toContain('···1111')
  })

  it('同模型不同 Key 仍分行，同一 Key 的多个实例 id 仍合并', () => {
    const a = aiK1({ id: 'a', api_key_kind: 'own', api_key_tail: '1111' })
    const b = aiK1({ id: 'b', api_key_kind: 'own', api_key_tail: '2222' })
    expect(dedupeAisForDisplay([a, b]).map((x) => x.id).sort()).toEqual(['a', 'b'])

    const twinA = aiK1({ id: 'x', api_key_kind: 'own', api_key_tail: '1111' })
    const twinB = aiK1({ id: 'y', api_key_kind: 'own', api_key_tail: '1111' })
    expect(dedupeAisForDisplay([twinA, twinB]).map((x) => x.id)).toEqual(['x'])
  })

  it('别名按配置指纹存取，换实例 id 仍能取回', () => {
    const a = aiK1({ id: 'a', api_key_kind: 'own', api_key_tail: '1111' })
    const twin = aiK1({ id: 'other-id', api_key_kind: 'own', api_key_tail: '1111' })
    writeAiAlias(a, '办公室')
    expect(readAiAlias(twin)).toBe('办公室')
  })
})

describe('pickPreferredAi', () => {
  const free = ai({ id: 'free', api_key: PLACEHOLDER_API_KEY, provider: 'openai' })
  const realA = ai({ id: 'real-a', api_key: 'sk-a' })
  const realB = ai({ id: 'real-b', api_key: 'sk-b' })

  it('skips placeholder when real AIs exist', () => {
    expect(pickPreferredAi([free, realA, realB])?.id).toBe('real-a')
  })

  it('honors preferred real id', () => {
    expect(pickPreferredAi([free, realA, realB], 'real-b')?.id).toBe('real-b')
  })

  it('honors explicitly preferred placeholder even when real AIs exist', () => {
    expect(pickPreferredAi([free, realA], 'free')?.id).toBe('free')
  })

  it('falls back to placeholder only when pool is free-only', () => {
    expect(pickPreferredAi([free])?.id).toBe('free')
  })
})

describe('hydrateAiForSessions', () => {
  beforeEach(() => {
    vi.mocked(listAis).mockReset()
    vi.mocked(createAi).mockReset()
    vi.mocked(deleteAi).mockReset()
  })

  it('opens models only when pool stays empty', async () => {
    vi.mocked(listAis).mockResolvedValue([])
    const empty = await hydrateAiForSessions()
    expect(empty.openModels).toBe(true)
    expect(empty.preferred).toBeNull()
  })

  it('uses the existing pool without creating AIs', async () => {
    const real = ai({ id: 'real', api_key: 'sk-x' })
    vi.mocked(listAis).mockResolvedValue([real])

    const out = await hydrateAiForSessions()
    expect(out.openModels).toBe(false)
    expect(out.preferred?.id).toBe('real')
    expect(createAi).not.toHaveBeenCalled()
  })
})

describe('ensureSessionAi 重绑', () => {
  beforeEach(() => {
    stubLocalStorage()
    vi.mocked(listAis).mockReset()
    vi.mocked(createAi).mockReset()
  })

  /**
   * A rebind must use `clone_from` so the Gateway reuses the key itself.
   * The frontend has no key to send, and an empty string means "not configured", leaving the rebound AI
   * without a key so the first chat fails. Asserting that the request has no api_key guards this.
   */
  it('用 clone_from 重绑悬空的 Session id，请求里不含密钥', async () => {
    const current = aiK1({ id: 'real', api_key_kind: 'own', api_key_tail: '1111' })
    vi.mocked(listAis).mockResolvedValue([current])
    vi.mocked(createAi).mockResolvedValue(current)

    const out = await ensureSessionAi('dangling-id')

    expect(out?.id).toBe('real')
    expect(createAi).toHaveBeenCalledWith({ clone_from: 'real', id: 'dangling-id' })
    const body = vi.mocked(createAi).mock.calls[0]?.[0] ?? {}
    expect('api_key' in body).toBe(false)
  })

  it('Session 绑定的 AI 还在时不重绑', async () => {
    const bound = aiK1({ id: 'bound', api_key_kind: 'own', api_key_tail: '1111' })
    vi.mocked(listAis).mockResolvedValue([bound])

    expect((await ensureSessionAi('bound'))?.id).toBe('bound')
    expect(createAi).not.toHaveBeenCalled()
  })
})
