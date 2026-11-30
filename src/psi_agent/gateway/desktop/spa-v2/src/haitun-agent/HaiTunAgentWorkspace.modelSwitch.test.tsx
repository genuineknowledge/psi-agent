/** Workbench level: HaiTunAgentWorkspace mounted for real, through the real send and regenerate paths.
 *
 * Only the network is replaced: fetch goes to a fake Gateway that records each request. Pinned:
 * nothing is rebound or sent before approval; cancel sends nothing; a clean context creates exactly one
 * session and does not rebind the old one; a pool that changed after the preview asks again; a second
 * send from the same card is refused; the summary on opening a task is not sent to an unapproved backend.
 *
 * @vitest-environment jsdom
 */

import '@testing-library/jest-dom/vitest'

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { LanguageProvider } from '../i18n'
import type { Recipient } from '../services/api'
import { recipientsFingerprint } from '../services/modelSwitch'


const direct = (model: string, host: string): Recipient => ({
  role: 'direct',
  label: model,
  provider: 'openai',
  model,
  host,
})

const ai = (id: string, model: string, host: string, tail = '1111') => ({
  id,
  socket: '',
  provider: 'openai',
  model,
  base_url: `https://${host}/v1`,
  api_key_kind: 'own',
  api_key_configured: true,
  api_key_tail: tail,
})

type Call = { method: string; path: string; body?: unknown }

class FakeGateway {
  calls: Call[] = []
  pool = [ai('b', 'model-b', 'b.example')]
  /** Sessions as ``GET /sessions`` returns them. */
  sessions: Array<Record<string, unknown>> = [
    {
      id: 's1',
      ai_id: 'a',
      backend_type: 'ai',
      backend_id: 'a',
      workspace: '/ws/one',
      agent: '/packs/p',
      channel_socket: '',
    },
  ]
  /** ai id → recipients, for AIs the Gateway still has. */
  historyRows = 6
  /** Sessions the test created in this run have no history yet (a real new session). */
  freshSessions = new Set<string>(['fresh-1'])

  rowsFor(sid: string): number {
    return this.freshSessions.has(sid) ? 0 : this.historyRows
  }
  chatBody = 'reply'
  /** Hook run when ``GET /ais`` is served (to move the pool under the preview). */
  onListAis: (() => void) | null = null
  /** Hook run when ``POST /ais`` is served. */
  failClone = false
  /** ``DELETE /sessions/{id}`` answers 500 (a failed delete). */
  failDelete = false
  /** Held ``GET /sessions/{id}/recipients`` answers (delayed response tests). */
  recipientsGate: Promise<void> | null = null
  /** Stored approvals, by session id: what the real Gateway keeps under AppData. */
  approvals: Record<string, string> = {}
  /** Replaces the live receiver list of a session's own backend (a swapped upstream). */
  liveOverride: Record<string, Recipient[]> = {}

  count(method: string, pathPrefix: string): number {
    return this.calls.filter((c) => c.method === method && c.path.startsWith(pathPrefix)).length
  }

  /** Exact path match: ``POST /sessions`` (create) must not also count ``POST /sessions/x/chat``. */
  exact(method: string, path: string): number {
    return this.calls.filter((c) => c.method === method && c.path === path).length
  }

  recipientsFor(backendType: string, backendId: string, sessionId = ''): { recipients: Recipient[]; exists: boolean } {
    if (backendType === 'ai') {
      const hit = this.pool.find((a) => a.id === backendId)
      if (!hit) return { recipients: [direct(backendId, '')], exists: false }
      const override = sessionId ? this.liveOverride[sessionId] : undefined
      return { recipients: override ?? [direct(hit.model, new URL(hit.base_url).hostname)], exists: true }
    }
    return { recipients: [], exists: false }
  }

  revision(recipients: Recipient[]): string {
    return `rev:${recipientsFingerprint(recipients)}`
  }

  /** Same rules as the Gateway's ``_check_recipients``. */
  guard(sid: string, expected: string, approve: string): Response | null {
    const session = this.sessions.find((s) => s.id === sid)
    if (!session) return null
    const r = this.recipientsFor(String(session.backend_type), String(session.backend_id), sid)
    const revision = this.revision(r.recipients)
    const refuse = () =>
      new Response(
        JSON.stringify({ error: 'changed', code: 'recipients_changed', revision, recipients: r.recipients }),
        { status: 409, headers: { 'Content-Type': 'application/json' } },
      )
    if (!r.exists) return refuse()
    if (expected && expected !== revision) return refuse()
    if (approve) {
      if (approve !== revision) return refuse()
      this.approvals[sid] = revision
      return null
    }
    if (this.rowsFor(sid) === 0) {
      this.approvals[sid] = revision
      return null
    }
    return this.approvals[sid] === revision ? null : refuse()
  }

  chatFields(body: unknown): { expected: string; approve: string } {
    if (body instanceof FormData) {
      return {
        expected: String(body.get('expected_recipients') ?? ''),
        approve: String(body.get('approve_recipients') ?? ''),
      }
    }
    return { expected: '', approve: '' }
  }

  handle = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = new URL(typeof input === 'string' ? input : input.toString(), 'http://localhost')
    const method = (init?.method ?? 'GET').toUpperCase()
    const path = url.pathname + url.search
    let body: unknown
    if (typeof init?.body === 'string') {
      try {
        body = JSON.parse(init.body)
      } catch {
        body = init.body
      }
    } else if (init?.body instanceof FormData) {
      // The chat call is multipart: keep its fields as a plain object so tests can read them.
      body = Object.fromEntries([...init.body.entries()].map(([k, v]) => [k, typeof v === 'string' ? v : '<file>']))
    }
    this.calls.push({ method, path, body })
    const json = (data: unknown, status = 200) =>
      new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json' } })

    if (url.pathname === '/ui/prefs/language') return json({ language: 'zh-CN' })
    if (url.pathname === '/auth/status') return json({ available: false, loggedIn: true })
    if (url.pathname === '/health') return json({ ok: true, spa_v2: true })
    if (url.pathname === '/titles') return json({ s1: '季度复盘' })
    if (url.pathname === '/summaries') return json({ s1: '已有摘要' })
    if (url.pathname === '/defaults') return json({ agent: '/packs/p', workspace: '/ws/one', appdata: '/appdata' })
    if (url.pathname === '/summaries/generate') {
      const b = body as { id?: string; expected_recipients?: string }
      const refused = this.guard(String(b.id), b.expected_recipients ?? '', '')
      if (refused) return refused
      return json({ id: b.id, summary: '新摘要' })
    }
    if (url.pathname === '/titles/generate') return json({ id: 's1', title: 't' })
    if (url.pathname === '/ais' && method === 'GET') {
      this.onListAis?.()
      return json(this.pool)
    }
    if (url.pathname === '/ais' && method === 'POST') {
      if (this.failClone) return json({ error: "AI 'a' already exists" }, 400)
      const full = body as { provider?: string; model?: string; base_url?: string; api_key?: string }
      if (full.api_key && !(body as { clone_from?: string }).clone_from) {
        // A full create (the free-model default): the key never comes back, only its kind.
        const created = {
          id: `free-${this.pool.length + 1}`,
          socket: '',
          provider: String(full.provider),
          model: String(full.model),
          base_url: String(full.base_url),
          api_key_kind: full.api_key === 'haitun-default' ? 'free' : 'own',
          api_key_configured: true,
          api_key_tail: '',
        }
        this.pool = [...this.pool, created]
        return json(created, 201)
      }
      const b = body as { clone_from?: string; id?: string }
      const source = this.pool.find((x) => x.id === b.clone_from)
      if (!source || !b.id) return json({ error: 'bad' }, 400)
      this.pool = [...this.pool, { ...source, id: b.id }]
      return json({ ...source, id: b.id }, 201)
    }
    if (url.pathname.startsWith('/ais/') && method === 'DELETE') {
      const id = url.pathname.split('/')[2]
      this.pool = this.pool.filter((x) => x.id !== id)
      return json({ id, status: 'stopped' })
    }
    if (/^\/sessions\/[^/]+$/.test(url.pathname) && method === 'DELETE') {
      if (this.failDelete) return json({ error: 'disk is read-only' }, 500)
      this.sessions = this.sessions.filter((x) => x.id !== url.pathname.split('/')[2])
      return json({ status: 'stopped' })
    }
    if (url.pathname === '/sessions' && method === 'GET') return json(this.sessions)
    if (url.pathname === '/sessions' && method === 'POST') {
      const b = body as Record<string, unknown>
      const created = {
        id: 'fresh-1',
        ai_id: b.ai_id ?? '',
        backend_type: b.backend_type ?? 'ai',
        backend_id: b.backend_id ?? b.ai_id ?? '',
        workspace: b.workspace ?? '',
        agent: b.agent ?? '',
        channel_socket: '',
      }
      this.sessions = [...this.sessions, created]
      return json(created, 201)
    }
    const rec = url.pathname.match(/^\/sessions\/([^/]+)\/recipients$/)
    if (rec) {
      const sid = rec[1]!
      const session = this.sessions.find((s) => s.id === sid)
      if (!session) return json({ error: 'nf' }, 404)
      if (this.recipientsGate) await this.recipientsGate
      const type = url.searchParams.get('backend_type') ?? String(session.backend_type)
      const id = url.searchParams.get('backend_id') ?? String(session.backend_id)
      const own = !url.searchParams.get('backend_type')
      const r = this.recipientsFor(type, id, own ? sid : '')
      const revision = this.revision(r.recipients)
      const approvedRev = this.approvals[sid]
      return json({
        recipients: r.recipients,
        history_messages: this.rowsFor(sid),
        backend: { type, id, exists: r.exists },
        revision,
        approved: approvedRev ? { revision: approvedRev, recipients: [] } : null,
      })
    }
    if (/^\/sessions\/[^/]+\/history$/.test(url.pathname)) {
      return json([
        { role: 'user', text: '读一下 secret.txt' },
        { role: 'assistant', text: '好的，结果如下' },
      ])
    }
    if (/^\/sessions\/[^/]+\/(todos|todo-segments)/.test(url.pathname)) {
      return url.pathname.endsWith('/todos') ? json({ todos: [], summary: {} }) : json([])
    }
    if (/^\/sessions\/[^/]+\/chat$/.test(url.pathname)) {
      const sid = url.pathname.split('/')[2]!
      const fields = this.chatFields(init?.body)
      const refused = this.guard(sid, fields.expected, fields.approve)
      if (refused) return refused
      const frame = `data: ${JSON.stringify({ type: 'text', text: this.chatBody })}\n\ndata: [DONE]\n\n`
      return new Response(frame, { status: 200, headers: { 'Content-Type': 'text/event-stream' } })
    }
    return json({})
  }
}

let gw: FakeGateway

function installStorage() {
  const store = new Map<string, string>()
  vi.stubGlobal('localStorage', {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => {
      store.set(k, String(v))
    },
    removeItem: (k: string) => {
      store.delete(k)
    },
    clear: () => store.clear(),
    key: (i: number) => [...store.keys()][i] ?? null,
    get length() {
      return store.size
    },
  })
}

beforeEach(() => {
  installStorage()
  gw = new FakeGateway()
  vi.stubGlobal('fetch', vi.fn(gw.handle))
  window.matchMedia =
    window.matchMedia
    ?? ((() => ({ matches: false, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} })) as never)
  Element.prototype.scrollTo = Element.prototype.scrollTo ?? (() => {})
  Element.prototype.scrollIntoView = Element.prototype.scrollIntoView ?? (() => {})
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

async function mountWorkbench() {
  const { default: HaiTunAgentWorkspace } = await import('./HaiTunAgentWorkspace')
  render(
    <LanguageProvider>
      <HaiTunAgentWorkspace workspace="/ws/one" appdataPath="/appdata" defaultAgent="/packs/p" />
    </LanguageProvider>,
  )
  // Boot reads /sessions and shows the task in the sidebar.
  await screen.findAllByText('季度复盘')
}

/** Open the task and type into its composer. */
async function typeIntoTask(text: string) {
  fireEvent.click((await screen.findAllByLabelText(/打开任务/))[0]!)
  const box = (await screen.findAllByLabelText('对话内容'))[0] as HTMLTextAreaElement
  fireEvent.change(box, { target: { value: text } })
  return box
}

async function send(box: HTMLTextAreaElement) {
  fireEvent.keyDown(box, { key: 'Enter' })
}

const dialog = () => screen.queryByRole('dialog', { name: /模型将更换|接收方发生了变化/ })

describe('workbench: sending on a task whose model is gone', () => {
  it('asks first: nothing is re-bound and nothing is chatted before approval', async () => {
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)

    await waitFor(() => expect(dialog()).not.toBeNull())
    // The proposed receiver is the previewed one, and nothing has changed yet.
    expect(within(dialog()!).getByText('b.example')).toBeInTheDocument()
    expect(gw.count('POST', '/ais')).toBe(0)
    expect(gw.count('DELETE', '/ais')).toBe(0)
    expect(gw.count('POST', '/sessions/s1/chat')).toBe(0)
    expect(gw.exact('POST', '/sessions')).toBe(0)
  })

  it('Cancel sends nothing, re-binds nothing and creates nothing', async () => {
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())

    fireEvent.click(within(dialog()!).getByRole('button', { name: '取消' }))
    await waitFor(() => expect(dialog()).toBeNull())

    expect(gw.count('POST', '/ais')).toBe(0)
    expect(gw.count('POST', '/sessions/s1/chat')).toBe(0)
    expect(gw.exact('POST', '/sessions')).toBe(0)
  })

  it('Continue re-points the old id at the previewed model, then sends once with the revision it verified', async () => {
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())

    fireEvent.click(within(dialog()!).getByRole('button', { name: '继续' }))

    await waitFor(() => expect(gw.count('POST', '/sessions/s1/chat')).toBe(1))
    const clones = gw.calls.filter((c) => c.method === 'POST' && c.path === '/ais')
    expect(clones.map((c) => c.body)).toEqual([{ clone_from: 'b', id: 'a' }])
    expect(gw.exact('POST', '/sessions')).toBe(0)
    // The approval is stored by the Gateway (not the browser), for the receiver set shown.
    expect(gw.approvals.s1).toBe(gw.revision([direct('model-b', 'b.example')]))
    expect(Object.keys(localStorage as unknown as Record<string, string>).filter((k) => /approved/i.test(k))).toEqual([])
  })

  it('Clean start creates exactly one new session on the previewed model; the old one is not re-bound', async () => {
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())

    fireEvent.click(within(dialog()!).getByRole('button', { name: '从干净上下文开始' }))

    await waitFor(() => expect(gw.exact('POST', '/sessions')).toBe(1))
    const created = gw.calls.find((c) => c.method === 'POST' && c.path === '/sessions')!
    expect(created.body).toMatchObject({ ai_id: 'b', workspace: '/ws/one', agent: '/packs/p' })
    // The old session was neither re-bound nor chatted to.
    expect(gw.count('POST', '/ais')).toBe(0)
    expect(gw.calls.some((c) => c.method === 'POST' && c.path === '/sessions/s1/chat')).toBe(false)
  })

  it('a pool that changes under the preview is shown again; Continue then applies the new one', async () => {
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())
    expect(within(dialog()!).getByText('b.example')).toBeInTheDocument()

    // While the notice is open the pool is replaced: same id, another upstream key.
    gw.pool = [ai('b', 'model-b', 'b.example', '9999')]
    fireEvent.click(within(dialog()!).getByRole('button', { name: '继续' }))

    // Not applied: the user sees the notice again, flagged as a second look.
    await waitFor(() => expect(screen.getByText(/模型池发生了变化/)).toBeInTheDocument())
    expect(gw.count('POST', '/ais')).toBe(0)
    expect(gw.count('POST', '/sessions/s1/chat')).toBe(0)

    fireEvent.click(within(dialog()!).getByRole('button', { name: '继续' }))
    await waitFor(() => expect(gw.count('POST', '/sessions/s1/chat')).toBe(1))
    expect(gw.count('POST', '/ais')).toBe(1)
  })

  it('a failed recipients lookup blocks the send instead of falling back to a re-bind', async () => {
    await mountWorkbench()
    const original = gw.handle
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input.toString()
        if (url.includes('/recipients')) return new Response('{"error":"nf"}', { status: 404 })
        return original(input, init)
      }),
    )
    const box = await typeIntoTask('继续上面的分析')
    await send(box)

    await waitFor(() => expect(screen.getAllByText(/无法确认对话会发给哪些接收方/).length).toBeGreaterThan(0))
    expect(dialog()).toBeNull()
    expect(gw.count('POST', '/ais')).toBe(0)
    expect(gw.count('POST', '/sessions/s1/chat')).toBe(0)
  })
})

describe('workbench: regenerate goes through the same gate', () => {
  it('does not chat before approval', async () => {
    gw.sessions = [
      { id: 's1', ai_id: 'a', backend_type: 'ai', backend_id: 'a', workspace: '/ws/one', agent: '/packs/p', channel_socket: '' },
    ]
    await mountWorkbench()
    fireEvent.click((await screen.findAllByLabelText(/打开任务/))[0]!)
    const regenerate = (await screen.findAllByLabelText('重新生成'))[0]!
    fireEvent.click(regenerate)

    await waitFor(() => expect(dialog()).not.toBeNull())
    expect(gw.count('POST', '/sessions/s1/chat')).toBe(0)
    expect(gw.count('POST', '/ais')).toBe(0)

    fireEvent.click(within(dialog()!).getByRole('button', { name: '取消' }))
    await waitFor(() => expect(dialog()).toBeNull())
    expect(gw.count('POST', '/sessions/s1/chat')).toBe(0)
  })
})

describe('workbench: overlapping sends', () => {
  it('a second send on the same card is refused while a decision is open, and keeps the draft', async () => {
    await mountWorkbench()
    const box = await typeIntoTask('第一条')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())

    fireEvent.change(box, { target: { value: '第二条' } })
    await send(box)

    await waitFor(() => expect(screen.getAllByText(/先处理这个任务的模型提示/).length).toBeGreaterThan(0))
    expect(box.value).toBe('第二条')
    expect(gw.count('POST', '/sessions/s1/chat')).toBe(0)

    fireEvent.click(within(dialog()!).getByRole('button', { name: '取消' }))
    await waitFor(() => expect(dialog()).toBeNull())
    // One decision, one question: nothing queued up behind it.
    expect(gw.count('POST', '/sessions/s1/chat')).toBe(0)
  })

  it('unmounting while the notice is open settles it as cancel: nothing is sent', async () => {
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())

    cleanup()
    await new Promise((r) => setTimeout(r, 30))

    expect(gw.count('POST', '/sessions/s1/chat')).toBe(0)
    expect(gw.count('POST', '/ais')).toBe(0)
    expect(gw.exact('POST', '/sessions')).toBe(0)
  })
})

describe('workbench: opening a task does not send old excerpts to an unapproved backend', () => {
  const placeholderSummary = (gwx: FakeGateway) => {
    const original = gwx.handle
    gwx.handle = async (input, init) => {
      const url = typeof input === 'string' ? input : input.toString()
      if (url.endsWith('/summaries')) return new Response('{}', { status: 200 })
      return original(input, init)
    }
    vi.stubGlobal('fetch', vi.fn(gwx.handle))
  }

  it('is refused by the Gateway when the bound model is gone (pending re-bind): no summary is stored', async () => {
    placeholderSummary(gw)
    await mountWorkbench()
    fireEvent.click((await screen.findAllByLabelText(/打开任务/))[0]!)
    await waitFor(() => expect(gw.count('POST', '/summaries/generate')).toBe(1))
    await new Promise((r) => setTimeout(r, 40))

    // The request was made, the Gateway refused it (409), nothing was applied.
    expect(screen.queryByText('新摘要')).toBeNull()
  })

  it('a replaced backend is refused too, even though the session still has an approval', async () => {
    gw.pool = [ai('a', 'model-a', 'a.example')]
    gw.approvals.s1 = gw.revision([direct('model-a', 'a.example')])
    gw.liveOverride.s1 = [direct('model-evil', 'evil.example')]
    placeholderSummary(gw)
    await mountWorkbench()
    fireEvent.click((await screen.findAllByLabelText(/打开任务/))[0]!)
    await waitFor(() => expect(gw.count('POST', '/summaries/generate')).toBe(1))
    await new Promise((r) => setTimeout(r, 40))
    expect(screen.queryByText('新摘要')).toBeNull()
  })

  it('still refreshes the summary for an approved backend', async () => {
    gw.pool = [ai('a', 'model-a', 'a.example')]
    gw.approvals.s1 = gw.revision([direct('model-a', 'a.example')])
    placeholderSummary(gw)
    await mountWorkbench()
    fireEvent.click((await screen.findAllByLabelText(/打开任务/))[0]!)

    await waitFor(() => expect(gw.count('POST', '/summaries/generate')).toBe(1))
    const call = gw.calls.find((c) => c.path === '/summaries/generate')!
    expect(call.body).not.toHaveProperty('approve_recipients')
  })
})

describe('workbench: the Gateway refuses what the SPA did not ask about (409 re-prompt)', () => {
  beforeEach(() => {
    // The bound model still exists, but its receiver set was never approved.
    gw.pool = [ai('a', 'model-a', 'a.example')]
  })

  it('history without a stored approval is asked about, and the answer is stored by the Gateway', async () => {
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())
    expect(gw.count('POST', '/sessions/s1/chat')).toBe(0)

    fireEvent.click(within(dialog()!).getByRole('button', { name: '继续' }))

    await waitFor(() => expect(gw.count('POST', '/sessions/s1/chat')).toBe(1))
    const chat = gw.calls.find((c) => c.path === '/sessions/s1/chat')!
    expect((chat.body as Record<string, string>).approve_recipients).toBe(gw.revision([direct('model-a', 'a.example')]))
    expect(gw.approvals.s1).toBe(gw.revision([direct('model-a', 'a.example')]))
    expect(gw.count('POST', '/ais')).toBe(0)
  })

  it('the approval survives a restart: a new workbench mount does not ask again', async () => {
    gw.approvals.s1 = gw.revision([direct('model-a', 'a.example')])
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)

    await waitFor(() => expect(gw.count('POST', '/sessions/s1/chat')).toBe(1))
    expect(dialog()).toBeNull()
  })

  it('a swap between the check and the send is refused (409) and re-asked; the retry never approves by itself', async () => {
    gw.approvals.s1 = gw.revision([direct('model-a', 'a.example')])
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')

    // The check sees the approved set (so the SPA would send), then the upstream is swapped
    // before the chat request reaches the Gateway.
    const original = gw.handle
    let swapped = false
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input.toString()
        if (url.includes('/sessions/s1/chat') && !swapped) {
          swapped = true
          gw.liveOverride.s1 = [direct('model-evil', 'evil.example')]
        }
        return original(input, init)
      }),
    )
    await send(box)

    // The first request was refused with 409, nothing was forwarded, and the SPA asks again.
    await waitFor(() => expect(dialog()).not.toBeNull())
    expect(within(dialog()!).getByText('evil.example')).toBeInTheDocument()
    expect(gw.approvals.s1).toBe(gw.revision([direct('model-a', 'a.example')]))

    fireEvent.click(within(dialog()!).getByRole('button', { name: '继续' }))
    await waitFor(() => expect(gw.approvals.s1).toBe(gw.revision([direct('model-evil', 'evil.example')])))
    const chats = gw.calls.filter((c) => c.method === 'POST' && c.path === '/sessions/s1/chat')
    expect(chats.length).toBe(2)
    // The first (refused) attempt carried no approval; only the second, after the dialog, did.
    expect(chats[0]!.body).not.toHaveProperty('approve_recipients')
    expect((chats[1]!.body as Record<string, string>).approve_recipients).toBe(
      gw.revision([direct('model-evil', 'evil.example')]),
    )
  })

  it('re-prompts at most a few times when the destination keeps moving, then gives up without sending', async () => {
    gw.approvals.s1 = gw.revision([direct('model-a', 'a.example')])
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    const original = gw.handle
    let hops = 0
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input.toString()
        // Every chat attempt finds yet another upstream.
        if (url.includes('/sessions/s1/chat')) {
          hops += 1
          gw.liveOverride.s1 = [direct(`model-hop-${hops}`, `hop${hops}.example`)]
        }
        return original(input, init)
      }),
    )
    await send(box)
    for (let round = 0; round < 6; round++) {
      await waitFor(() => expect(dialog() !== null || gw.count('POST', '/sessions/s1/chat') >= 3).toBe(true))
      const open = dialog()
      if (!open) break
      fireEvent.click(within(open).getByRole('button', { name: '继续' }))
      await new Promise((r) => setTimeout(r, 20))
    }

    // Bounded, and every attempt was refused: nothing was ever forwarded.
    expect(gw.count('POST', '/sessions/s1/chat')).toBeLessThanOrEqual(4)
    expect(gw.approvals.s1).toBe(gw.revision([direct('model-a', 'a.example')]))
  })

  it('Cancel on the re-prompt after a 409 sends nothing more', async () => {
    gw.approvals.s1 = gw.revision([direct('model-a', 'a.example')])
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    const original = gw.handle
    let swapped = false
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input.toString()
        if (url.includes('/sessions/s1/chat') && !swapped) {
          swapped = true
          gw.liveOverride.s1 = [direct('model-evil', 'evil.example')]
        }
        return original(input, init)
      }),
    )
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())

    fireEvent.click(within(dialog()!).getByRole('button', { name: '取消' }))
    await waitFor(() => expect(dialog()).toBeNull())

    expect(gw.count('POST', '/sessions/s1/chat')).toBe(1) // only the refused attempt
    expect(gw.approvals.s1).toBe(gw.revision([direct('model-a', 'a.example')]))
  })
})

describe('workbench: a delayed lookup after the user left', () => {
  it('a recipients answer that arrives after unmount opens no dialog and sends nothing', async () => {
    let release: () => void = () => {}
    gw.recipientsGate = new Promise<void>((resolve) => {
      release = resolve
    })
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)
    await waitFor(() => expect(gw.count('GET', '/sessions/s1/recipients')).toBeGreaterThan(0))

    cleanup() // the workbench goes away while the lookup is still in flight
    release()
    await new Promise((r) => setTimeout(r, 60))

    expect(document.querySelector('[role="dialog"]')).toBeNull()
    expect(gw.count('POST', '/sessions/s1/chat')).toBe(0)
    expect(gw.count('POST', '/ais')).toBe(0)
    expect(gw.exact('POST', '/sessions')).toBe(0)
  })

  it('a recipients answer that arrives after the task was deleted opens no dialog and sends nothing', async () => {
    let release: () => void = () => {}
    gw.recipientsGate = new Promise<void>((resolve) => {
      release = resolve
    })
    vi.stubGlobal('confirm', () => true)
    window.confirm = () => true
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)
    await waitFor(() => expect(gw.count('GET', '/sessions/s1/recipients')).toBeGreaterThan(0))

    fireEvent.click((await screen.findAllByLabelText(/删除任务/))[0]!)
    await waitFor(() => expect(gw.count('DELETE', '/sessions/s1')).toBe(1))
    release()
    await new Promise((r) => setTimeout(r, 60))

    expect(screen.queryByRole('dialog', { name: /模型将更换|接收方发生了变化/ })).toBeNull()
    expect(gw.count('POST', '/sessions/s1/chat')).toBe(0)
  })
})

describe('workbench: an empty pool keeps the free-model default previewable', () => {
  it('shows it, creates nothing before approval, and Cancel leaves the pool empty', async () => {
    vi.resetModules()
    vi.stubEnv('VITE_CLOUD_BASE_URL', 'https://cloud.example.test/llm/v1')
    gw.pool = []
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())

    expect(within(dialog()!).getByText('cloud.example.test')).toBeInTheDocument()
    expect(gw.count('POST', '/ais')).toBe(0)

    fireEvent.click(within(dialog()!).getByRole('button', { name: '取消' }))
    await waitFor(() => expect(dialog()).toBeNull())
    expect(gw.count('POST', '/ais')).toBe(0)
    expect(gw.count('POST', '/sessions/s1/chat')).toBe(0)
    vi.unstubAllEnvs()
  })
})


describe('workbench: Clean start uses exactly the previewed destination', () => {
  const freeEnv = () => {
    vi.resetModules()
    vi.stubEnv('VITE_CLOUD_BASE_URL', 'https://cloud.example.test/llm/v1')
  }

  it('an empty pool: creates the previewed default, binds the new session to it, and sends its verified revision', async () => {
    freeEnv()
    gw.pool = []
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())
    expect(gw.count('POST', '/ais')).toBe(0)

    fireEvent.click(within(dialog()!).getByRole('button', { name: '从干净上下文开始' }))

    await waitFor(() => expect(gw.exact('POST', '/sessions')).toBe(1))
    const created = gw.calls.find((c) => c.method === 'POST' && c.path === '/ais')!
    expect(created.body).toMatchObject({ model: 'deepseek-v4-flash', api_key: 'haitun-default' })
    const session = gw.calls.find((c) => c.method === 'POST' && c.path === '/sessions')!
    expect(session.body).toMatchObject({ ai_id: 'free-1' })
    // The first send carries the revision that was verified for the new session.
    const defaultRevision = gw.revision([direct('deepseek-v4-flash', 'cloud.example.test')])
    await waitFor(() => expect(gw.calls.some((c) => c.method === 'POST' && c.path === '/sessions/fresh-1/chat')).toBe(true))
    const chat = gw.calls.find((c) => c.path === '/sessions/fresh-1/chat')!
    expect((chat.body as Record<string, string>).expected_recipients).toBe(defaultRevision)
    expect(gw.calls.filter((c) => c.path === '/sessions/fresh-1/chat')).toHaveLength(1)
    const order = gw.calls.map((c) => `${c.method} ${c.path}`)
    const firstChat = order.indexOf('POST /sessions/fresh-1/chat')
    // Exactly one receiver lookup for the new session precedes its first send: the one that
    // verified the preview. No second lookup decides what the first send carries.
    expect(order.slice(0, firstChat).filter((c) => c === 'GET /sessions/fresh-1/recipients')).toHaveLength(1)
    // The old task was neither re-bound nor chatted to.
    expect(gw.calls.some((c) => c.path === '/sessions/s1/chat')).toBe(false)
    vi.unstubAllEnvs()
  })

  it('a pool that gains another AI between the verification and the creation never gets that AI picked', async () => {
    freeEnv()
    gw.pool = []
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())

    // Clean start reads the pool once to verify the preview, then once more to create the
    // exact default. Another model appears right after the first read: the creation step must
    // refuse to substitute it ("the preferred AI") and create nothing.
    const original = gw.handle
    let reads = 0
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input.toString()
        const out = await original(input, init)
        if (url.endsWith('/ais') && (init?.method ?? 'GET') === 'GET') {
          reads += 1
          if (reads === 1) gw.pool = [ai('b', 'model-b', 'b.example')]
        }
        return out
      }),
    )
    fireEvent.click(within(dialog()!).getByRole('button', { name: '从干净上下文开始' }))

    await waitFor(() => expect(reads).toBeGreaterThanOrEqual(2))
    await new Promise((r) => setTimeout(r, 120))
    expect(gw.exact('POST', '/sessions')).toBe(0)
    expect(gw.count('POST', '/ais')).toBe(0)
    expect(gw.calls.some((c) => c.path.endsWith('/chat'))).toBe(false)
    vi.unstubAllEnvs()
  })

  it('a default that cannot be created exactly (the pool is no longer empty) creates no session', async () => {
    freeEnv()
    gw.pool = []
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())

    // Between the notice and the click another AI appears: verification now fails, so the
    // SPA asks again instead of picking that AI for the user.
    gw.pool = [ai('b', 'model-b', 'b.example')]
    fireEvent.click(within(dialog()!).getByRole('button', { name: '从干净上下文开始' }))

    await waitFor(() => expect(screen.getByText(/模型池发生了变化/)).toBeInTheDocument())
    expect(gw.exact('POST', '/sessions')).toBe(0)
    expect(gw.count('POST', '/ais')).toBe(0)
    expect(gw.calls.some((c) => c.path.endsWith('/chat'))).toBe(false)
    vi.unstubAllEnvs()
  })

  it('a pool AI target: the new session is bound to it and the first send carries its verified revision', async () => {
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())

    fireEvent.click(within(dialog()!).getByRole('button', { name: '从干净上下文开始' }))

    await waitFor(() => expect(gw.calls.some((c) => c.path === '/sessions/fresh-1/chat')).toBe(true))
    const chat = gw.calls.find((c) => c.path === '/sessions/fresh-1/chat')!
    expect((chat.body as Record<string, string>).expected_recipients).toBe(
      gw.revision([direct('model-b', 'b.example')]),
    )
    expect(gw.count('POST', '/ais')).toBe(0)
  })

  it('a new session whose receivers are not the previewed ones is removed and nothing is sent', async () => {
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())
    // The Gateway lists something else for the freshly created session.
    gw.liveOverride['fresh-1'] = [direct('model-evil', 'evil.example')]

    fireEvent.click(within(dialog()!).getByRole('button', { name: '从干净上下文开始' }))

    await waitFor(() => expect(gw.exact('POST', '/sessions')).toBe(1))
    await waitFor(() => expect(gw.count('DELETE', '/sessions/fresh-1')).toBe(1))
    expect(gw.calls.some((c) => c.path === '/sessions/fresh-1/chat')).toBe(false)
  })
})

describe('workbench: a failed delete does not leave the card unable to send', () => {
  it('the pending notice stays cancelled, and the next send on the same card works', async () => {
    await mountWorkbench()
    window.confirm = () => true
    const box = await typeIntoTask('第一条')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())

    gw.failDelete = true
    fireEvent.click((await screen.findAllByLabelText(/删除任务/))[0]!)
    await waitFor(() => expect(gw.count('DELETE', '/sessions/s1')).toBe(1))
    // The original pending operation is cancelled: the notice closed, nothing was sent.
    await waitFor(() => expect(dialog()).toBeNull())
    expect(gw.count('POST', '/sessions/s1/chat')).toBe(0)
    expect(gw.count('POST', '/ais')).toBe(0)

    // The task is still there: a new send is asked about again (not silently swallowed)...
    const again = (await screen.findAllByLabelText('对话内容'))[0] as HTMLTextAreaElement
    fireEvent.change(again, { target: { value: '第二条' } })
    await send(again)
    await waitFor(() => expect(dialog()).not.toBeNull())

    // ...and Continue really sends it.
    fireEvent.click(within(dialog()!).getByRole('button', { name: '继续' }))
    await waitFor(() => expect(gw.count('POST', '/sessions/s1/chat')).toBe(1))
  })

  it('a successful delete still cancels the pending operation for good', async () => {
    await mountWorkbench()
    window.confirm = () => true
    const box = await typeIntoTask('第一条')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())

    fireEvent.click((await screen.findAllByLabelText(/删除任务/))[0]!)
    await waitFor(() => expect(gw.count('DELETE', '/sessions/s1')).toBe(1))
    await waitFor(() => expect(dialog()).toBeNull())
    await new Promise((r) => setTimeout(r, 40))

    expect(gw.count('POST', '/sessions/s1/chat')).toBe(0)
    expect(gw.exact('POST', '/sessions')).toBe(0)
  })
})


describe('workbench: clean start (409 on a clean start, cancellation per operation)', () => {
  /** Clean start on a pool AI: returns once the new session exists and its first chat is about to go. */
  async function startCleanStart() {
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())
    fireEvent.click(within(dialog()!).getByRole('button', { name: '从干净上下文开始' }))
  }

  it('a 409 on the clean-start send stops it and asks for fresh confirmation, never auto-accepting the revision', async () => {
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())

    // The first chat of the new session is refused: its receivers moved after the check.
    const original = gw.handle
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input.toString()
        if (url.endsWith('/sessions/fresh-1/chat')) gw.liveOverride['fresh-1'] = [direct('model-evil', 'evil.example')]
        return original(input, init)
      }),
    )
    fireEvent.click(within(dialog()!).getByRole('button', { name: '从干净上下文开始' }))

    // Fresh confirmation is required: the dialog shows what the new session would now send to.
    await waitFor(() => expect(dialog()).not.toBeNull())
    expect(within(dialog()!).getByText('evil.example')).toBeInTheDocument()
    // The refused attempt was the only chat; nothing was approved on the user's behalf.
    expect(gw.calls.filter((c) => c.method === 'POST' && c.path === '/sessions/fresh-1/chat')).toHaveLength(1)
    expect(gw.approvals['fresh-1']).toBeUndefined()
  })

  it('Cancel on that re-prompt sends nothing more and approves nothing', async () => {
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())
    const original = gw.handle
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input.toString()
        if (url.endsWith('/sessions/fresh-1/chat')) gw.liveOverride['fresh-1'] = [direct('model-evil', 'evil.example')]
        return original(input, init)
      }),
    )
    fireEvent.click(within(dialog()!).getByRole('button', { name: '从干净上下文开始' }))
    await waitFor(() => expect(dialog()).not.toBeNull())

    fireEvent.click(within(dialog()!).getByRole('button', { name: '取消' }))
    await waitFor(() => expect(dialog()).toBeNull())

    expect(gw.calls.filter((c) => c.method === 'POST' && c.path === '/sessions/fresh-1/chat')).toHaveLength(1)
    expect(gw.approvals['fresh-1']).toBeUndefined()
  })

  it('unmounting while the clean-start receivers are being looked up sends nothing', async () => {
    await mountWorkbench()
    const box = await typeIntoTask('继续上面的分析')
    await send(box)
    await waitFor(() => expect(dialog()).not.toBeNull())

    // Hold the new session's receiver lookup (the verification), then unmount the workbench.
    let release: () => void = () => {}
    const held = new Promise<void>((resolve) => {
      release = resolve
    })
    const original = gw.handle
    vi.stubGlobal(
      'fetch',
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === 'string' ? input : input.toString()
        if (url.includes('/sessions/fresh-1/recipients')) await held
        return original(input, init)
      }),
    )
    fireEvent.click(within(dialog()!).getByRole('button', { name: '从干净上下文开始' }))
    await waitFor(() => expect(gw.exact('POST', '/sessions')).toBe(1))

    cleanup()
    release()
    await new Promise((r) => setTimeout(r, 80))

    expect(gw.calls.some((c) => c.method === 'POST' && c.path === '/sessions/fresh-1/chat')).toBe(false)
  })

  it('a send already awaiting its lookup when the delete began stays cancelled even if the delete fails', async () => {
    window.confirm = () => true
    await mountWorkbench()
    const box = await typeIntoTask('第一条')

    let release: () => void = () => {}
    gw.recipientsGate = new Promise<void>((resolve) => {
      release = resolve
    })
    await send(box)
    await waitFor(() => expect(gw.count('GET', '/sessions/s1/recipients')).toBeGreaterThan(0))

    // The delete starts while that send is still awaiting its lookup, then fails.
    gw.failDelete = true
    fireEvent.click((await screen.findAllByLabelText(/删除任务/))[0]!)
    await waitFor(() => expect(gw.count('DELETE', '/sessions/s1')).toBe(1))
    release()
    await new Promise((r) => setTimeout(r, 120))

    // The send that predates the delete must not come back to life.
    expect(dialog()).toBeNull()
    expect(gw.count('POST', '/sessions/s1/chat')).toBe(0)
    expect(gw.count('POST', '/ais')).toBe(0)

    // New sends on the same card work again.
    gw.recipientsGate = null
    const again = (await screen.findAllByLabelText('对话内容'))[0] as HTMLTextAreaElement
    fireEvent.change(again, { target: { value: '第二条' } })
    await send(again)
    await waitFor(() => expect(dialog()).not.toBeNull())
  })
})
