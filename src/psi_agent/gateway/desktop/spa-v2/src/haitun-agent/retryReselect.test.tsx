/** A retry never turns a history stub into a zero-byte attachment.
 *
 * Mounts the real workspace and replaces only the network layer. A ``recvs`` stub is
 * rehydrated as ``{name, data: '', path}``; staging it as a ``File`` would hand the user a
 * 0-byte attachment they could send. A failed turn whose ``retry_draft`` says
 * ``needs_reselect`` (a legacy path-only upload: no digest to prove the file is the original)
 * must show the reselect chip and stage nothing.
 *
 * @vitest-environment jsdom
 */

import '@testing-library/jest-dom/vitest'

import { cleanup, configure, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { translate } from '../i18n'

const api = vi.hoisted(() => ({
  histories: {} as Record<string, unknown[]>,
  readWorkspaceFile: vi.fn(),
}))

vi.mock('../services/api', async () => {
  const real = await vi.importActual<typeof import('../services/api')>('../services/api')
  const session = (id: string) => ({
    id,
    ai_id: 'ai1',
    workspace: '/ws',
    channel_socket: `/tmp/${id}.sock`,
    status: 'running',
  })
  return {
    ...real,
    listSessions: vi.fn(async () => [session('s1')]),
    listTitles: vi.fn(async () => ({ s1: 'Task One' })),
    listSummaries: vi.fn(async () => ({})),
    listAis: vi.fn(async () => [{ id: 'ai1', name: 'm', model: 'm', provider: 'p', api_key: 'k', status: 'running' }]),
    fetchHistory: vi.fn(async (id: string) => api.histories[id] ?? []),
    fetchSessionTodos: vi.fn(async () => ({ todos: [] })),
    listTodoSegments: vi.fn(async () => []),
    getAuthStatus: vi.fn(async () => ({ available: false, loggedIn: false })),
    readWorkspaceFile: api.readWorkspaceFile,
    setTitle: vi.fn(async () => undefined),
    generateSummary: vi.fn(async () => ({ summary: '' })),
  }
})

vi.mock('../services/chatStream', () => ({ streamSessionChat: vi.fn() }))

const { default: HaiTunAgentWorkspace } = await import('./HaiTunAgentWorkspace')

/** Same bound as retryFlow.test.tsx. The default 1000 ms loses the boot-landing race on CI. */
const UI_SETTLE_MS = 10_000

configure({ asyncUtilTimeout: UI_SETTLE_MS })

beforeEach(() => {
  window.matchMedia ??= ((query: string) => ({
    matches: false,
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
    onchange: null,
    dispatchEvent: () => false,
  })) as unknown as typeof window.matchMedia
  Element.prototype.scrollIntoView ??= () => {}
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { headers: { 'Content-Type': 'application/json' } })))
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.clearAllMocks()
})

const failedTurn = (draft: Record<string, unknown>) => [
  { role: 'user', text: '看一下这份文件', retry_draft: { text: '看一下这份文件', attachments: [], needs_reselect: false, ...draft } },
]

const HYDRATED_TITLE = '看一下这份文件'

async function retry() {
  // Boot renders the sidebar, then one effect forces the main view back to new-task.
  // A click in that gap opens the task and is immediately undone. Wait for the landing,
  // then open the row by the title history warm writes from the first user message.
  await waitFor(() => expect(document.querySelector('[data-main-view="new-task"]')).not.toBeNull())
  fireEvent.click(await screen.findByRole('button', { name: `打开任务：${HYDRATED_TITLE}` }))
  fireEvent.click(await screen.findByRole('button', { name: '拉回输入框重发' }))
}

/** The unresolved chip for an attachment the retry could not name. */
const reselect = translate('zh-CN', 'chat.attachmentUnresolved.reselect', {
  name: translate('zh-CN', 'chat.attachmentUnresolved.unnamed'),
})

const RECV = '/Users/u/Downloads/.psi/old/legacy.pdf'

/** Files currently staged in the composer (the chips next to the input). */
const pendingChips = () => Array.from(document.querySelectorAll('.chat-pending-chip em')).map((el) => el.textContent)

describe('retrying with a rehydrated recvs stub', { timeout: 60_000 }, () => {
  it('needs_reselect makes the draft authoritative: the empty-data stub is never staged as a zero-byte file', async () => {
    // ``recvs`` rehydrates into a ChatFile stub with ``data: ''``; turning it into a File
    // would stage a 0-byte "legacy.pdf" the user could then send.
    api.histories = { s1: [{ ...failedTurn({ needs_reselect: true })[0], recvs: [RECV] }] }
    render(<HaiTunAgentWorkspace workspace="/ws" />)
    await retry()
    await screen.findByText(reselect)
    expect(pendingChips()).toEqual([])
    expect(api.readWorkspaceFile).not.toHaveBeenCalled()
  })

  it('without any draft, a stub with no bytes is not staged either, and the user is told', async () => {
    api.histories = { s1: [{ role: 'user', text: '看一下这份文件', recvs: [RECV] }] }
    render(<HaiTunAgentWorkspace workspace="/ws" />)
    await retry()
    await screen.findByText(translate('zh-CN', 'chat.attachmentUnresolved.reselect', { name: 'legacy.pdf' }))
    expect(pendingChips()).toEqual([])
  })
})
