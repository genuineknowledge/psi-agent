/** Retry flow: reconcile dialog, then attachments are read, then unresolved attachments block submit.
 *
 * HaiTunAgentWorkspace is mounted for real; only the network layer (services/api, chatStream) is replaced.
 *
 * @vitest-environment jsdom
 */

import '@testing-library/jest-dom/vitest'

import { cleanup, configure, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { WorkspaceFileError } from '../services/api'

const api = vi.hoisted(() => ({
  histories: {} as Record<string, unknown[]>,
  readWorkspaceFile: vi.fn(),
  deleteSession: vi.fn(async () => undefined),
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
    listSessions: vi.fn(async () => [session('s1'), session('s2')]),
    listTitles: vi.fn(async () => ({ s1: 'Task One', s2: 'Task Two' })),
    listSummaries: vi.fn(async () => ({})),
    listAis: vi.fn(async () => [{ id: 'ai1', name: 'm', model: 'm', provider: 'p', api_key: 'k', status: 'running' }]),
    fetchHistory: vi.fn(async (id: string) => api.histories[id] ?? []),
    fetchSessionTodos: vi.fn(async () => ({ todos: [] })),
    listTodoSegments: vi.fn(async () => []),
    getAuthStatus: vi.fn(async () => ({ available: false, loggedIn: false })),
    // The recipient guard asks who receives a session's conversation before every send. These
    // sessions' receivers are already approved, so the guard stays out of the way of what this
    // file is about.
    getSessionRecipients: vi.fn(async () => ({
      recipients: [{ role: 'direct', label: 'm', provider: 'p', model: 'm', host: 'api.example' }],
      history_messages: 2,
      backend: { type: 'ai', id: 'ai1', exists: true },
      revision: 'rev-approved',
      approved: { revision: 'rev-approved', recipients: [] },
    })),
    deleteSession: api.deleteSession,
    readWorkspaceFile: api.readWorkspaceFile,
    setTitle: vi.fn(async () => undefined),
    generateSummary: vi.fn(async () => ({ summary: '' })),
  }
})

const stream = vi.hoisted(() => ({ streamSessionChat: vi.fn() }))
vi.mock('../services/chatStream', () => stream)

const { default: HaiTunAgentWorkspace } = await import('./HaiTunAgentWorkspace')

/** Upper bound for anything the UI reaches only after async work (boot, `/history`,
 *  re-render). RTL's default is 1000 ms, which a loaded CI runner exceeds: the failed
 *  bubble appears only after the history fetch is projected and rendered. These waits
 *  return as soon as the condition holds, so a generous bound costs nothing when the
 *  machine is fast and only decides how long a real failure takes to be reported. */
const UI_SETTLE_MS = 10_000
/** Per-test budget: must stay above several `UI_SETTLE_MS` waits or vitest's own 5 s
 *  limit would fire first and hide the real assertion. */
const TEST_TIMEOUT_MS = 60_000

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


const EFFECT = {
  tool: 'send_mail',
  kind: 'deliver',
  category: 'mail',
  text: '给张三发送了周报邮件',
  certainty: 'uncertain',
  destination: 'zhangsan@example.com',
  receipt_id: 'RCPT-1',
  count: 1,
}

function failedTurn(withAttachment: boolean) {
  return [
    {
      role: 'user',
      text: '把周报发给张三',
      turn_effects: [EFFECT],
      retry_draft: {
        text: '把周报发给张三',
        attachments: withAttachment ? [{ upload_id: 'a'.repeat(32), name: 'weekly.pdf', path: '/up/weekly.pdf' }] : [],
        needs_reselect: false,
      },
    },
  ] satisfies unknown[]
}

const changed = () => new WorkspaceFileError('digest mismatch', 'upload_changed', 409)

/** The sidebar title of task `s1` once its history has been projected. Boot warms every
 *  task's history and retitles a task from its first user message, so the row that starts
 *  as "Task One" is renamed to this text a moment later, whenever the fetch lands. */
const FAILED_TITLE = '把周报发给张三'

/** Mount the workspace and wait until its one-time boot landing has happened.
 *
 *  Once boot completes, an effect (``bootLandingRef`` in HaiTunAgentWorkspace) switches the
 *  main view to ``new-task`` exactly once. The sidebar rows are already rendered in the
 *  commit before that effect runs, so a click in that gap opens the task and is then
 *  overridden by the landing, leaving no chat thread (and no retry arrow) on screen. The
 *  gap widens under CPU load, which is why a different test failed on each CI run.
 *  Waiting for the landing's own signal removes the race instead of out-waiting it. */
async function renderBooted() {
  render(<HaiTunAgentWorkspace workspace="/ws" />)
  await waitFor(() => expect(document.querySelector('[data-main-view="new-task"]')).not.toBeNull())
}

/** Open a task by its sidebar title. For `s1` pass its *hydrated* title (see `FAILED_TITLE`):
 *  finding the row by that name is also the wait for its history to have loaded. */
async function openTask(title: string) {
  fireEvent.click(await screen.findByRole('button', { name: `打开任务：${title}` }))
}

const composer = () =>
  screen.getAllByLabelText('对话内容').find((el) => !(el as HTMLTextAreaElement).readOnly) as HTMLTextAreaElement

// The retry arrow exists only once the task's history was fetched and rendered, so waiting
// for it is the wait for "the failed message is hydrated".
const retryButton = () => screen.findByRole('button', { name: '拉回输入框重发' }, { timeout: UI_SETTLE_MS })

const sendButton = () =>
  screen.getAllByRole('button', { name: /^(发送|排队发送)$/ }).find((el) => !(el as HTMLButtonElement).disabled)!

beforeEach(() => {
  api.histories = { s1: failedTurn(true), s2: [] }
  stream.streamSessionChat.mockImplementation(async () => ({ text: 'done', blobs: [] }))
  api.readWorkspaceFile.mockImplementation(async () => {
    throw changed()
  })
})

describe('retry reconcile flow', { timeout: TEST_TIMEOUT_MS }, () => {
  it('retry opens the reconcile dialog and cancel sends nothing', async () => {
    await renderBooted()
    await openTask(FAILED_TITLE)
    fireEvent.click(await retryButton())

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('重试前先核对')).toBeInTheDocument()
    expect(within(dialog).getByText('给张三发送了周报邮件')).toBeInTheDocument()
    expect(within(dialog).getByText(/RCPT-1/)).toBeInTheDocument()
    // Opening the dialog is not consent: nothing is read, sent or posted yet.
    expect(api.readWorkspaceFile).not.toHaveBeenCalled()
    expect(stream.streamSessionChat).not.toHaveBeenCalled()

    fireEvent.click(within(dialog).getByRole('button', { name: '取消' }))

    expect(screen.queryByText('重试前先核对')).toBeNull()
    expect(api.readWorkspaceFile).not.toHaveBeenCalled()
    expect(stream.streamSessionChat).not.toHaveBeenCalled()
    // The failed bubble is untouched, so the user can still retry later.
    expect(await retryButton()).toBeInTheDocument()
    const calls = (fetch as unknown as ReturnType<typeof vi.fn>).mock.calls
    expect(calls.filter(([, init]) => (init as RequestInit | undefined)?.method === 'POST')).toEqual([])
  })

  it('continue restores the draft and blocks submit while an attachment is unresolved', async () => {
    await renderBooted()
    await openTask(FAILED_TITLE)
    fireEvent.click(await retryButton())
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '继续重试' }))

    expect(await screen.findByText(/weekly\.pdf.*不一致/)).toBeInTheDocument()
    expect(api.readWorkspaceFile).toHaveBeenCalledWith('/up/weekly.pdf', 's1')
    await waitFor(() => expect(composer().value).toBe('把周报发给张三'))

    // Enter key
    fireEvent.keyDown(composer(), { key: 'Enter' })
    // Send button
    fireEvent.click(sendButton())
    expect(stream.streamSessionChat).not.toHaveBeenCalled()
    expect(composer().value).toBe('把周报发给张三')
    expect(await screen.findByText('有附件需要重新选择或移除后才能发送')).toBeInTheDocument()

    // Removing the flagged attachment lifts the block.
    fireEvent.click(screen.getByRole('button', { name: '移除 weekly.pdf' }))
    expect(screen.queryByText(/weekly\.pdf.*不一致/)).toBeNull()
    fireEvent.keyDown(composer(), { key: 'Enter' })
    await waitFor(() => expect(stream.streamSessionChat).toHaveBeenCalledTimes(1))
  })

  it('a follow-up cannot be queued behind an unresolved attachment', async () => {
    // A completed exchange first, so its reply can be regenerated (which streams without sendMessage).
    api.histories = {
      s1: [
        { role: 'user', text: 'hi' },
        { role: 'assistant', text: 'hello' },
        ...failedTurn(true),
      ],
      s2: [],
    }
    let finish: (value: { text: string; blobs: never[] }) => void = () => {}
    stream.streamSessionChat.mockImplementationOnce(
      () => new Promise((resolve) => {
        finish = resolve
      }),
    )
    await renderBooted()
    await openTask('hi') // this history starts with the user message "hi"
    fireEvent.click(await retryButton())
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '继续重试' }))
    await screen.findByText(/weekly\.pdf.*不一致/)

    // Regenerate puts the card into streaming while the attachment is still unresolved.
    fireEvent.click(await screen.findByRole('button', { name: '重新生成' }))
    await waitFor(() => expect(stream.streamSessionChat).toHaveBeenCalledTimes(1))

    fireEvent.change(composer(), { target: { value: 'follow-up' } })
    fireEvent.click(screen.getByRole('button', { name: '排队发送' }))

    expect(await screen.findByText('有附件需要重新选择或移除后才能发送')).toBeInTheDocument()
    expect(screen.queryByText('待发送')).toBeNull()
    expect(composer().value).toBe('follow-up')

    finish({ text: 'done', blobs: [] })
    await waitFor(() => expect(screen.queryByRole('button', { name: '停止生成' })).toBeNull())
    expect(stream.streamSessionChat).toHaveBeenCalledTimes(1)
  })

  it('a follow-up queued before the block is not auto-sent when the turn ends, and its text is kept', async () => {
    let finish: (value: { text: string; blobs: never[] }) => void = () => {}
    stream.streamSessionChat.mockImplementationOnce(
      () => new Promise((resolve) => {
        finish = resolve
      }),
    )
    await renderBooted()
    await openTask(FAILED_TITLE)
    fireEvent.click(await retryButton())
    const dialog = await screen.findByRole('dialog')

    // The dialog does not freeze the page: the user starts a turn and queues a follow-up behind it.
    fireEvent.change(composer(), { target: { value: 'first' } })
    fireEvent.click(sendButton())
    await waitFor(() => expect(stream.streamSessionChat).toHaveBeenCalledTimes(1))
    fireEvent.change(composer(), { target: { value: 'follow-up' } })
    fireEvent.click(sendButton())
    expect(await screen.findByText('待发送')).toBeInTheDocument()

    // Confirming now leaves an unresolved attachment on a card that has a queued send.
    fireEvent.click(within(dialog).getByRole('button', { name: '继续重试' }))
    await screen.findByText(/weekly\.pdf.*不一致/)

    finish({ text: 'done', blobs: [] })
    await waitFor(() => expect(screen.queryByRole('button', { name: '停止生成' })).toBeNull())
    expect(stream.streamSessionChat).toHaveBeenCalledTimes(1)
    await waitFor(() => expect(composer().value).toContain('follow-up'))
    expect(screen.queryByText('待发送')).toBeNull()
  })

  it('selecting a file again clears the unresolved list', async () => {
    await renderBooted()
    await openTask(FAILED_TITLE)
    fireEvent.click(await retryButton())
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '继续重试' }))
    await screen.findByText(/weekly\.pdf.*不一致/)

    for (const el of Array.from(document.querySelectorAll('input[type="file"]'))) {
      fireEvent.change(el, { target: { files: [new File(['y'], 'weekly.pdf')] } })
    }

    await waitFor(() => expect(screen.queryByText(/weekly\.pdf.*不一致/)).toBeNull())
  })

  it('switching cards keeps the dialog bound to its card', async () => {
    api.readWorkspaceFile.mockImplementation(async () => ({ name: 'weekly.pdf', data: btoa('pdf'), path: '/up/weekly.pdf' }))
    await renderBooted()
    await openTask(FAILED_TITLE)
    fireEvent.click(await retryButton())
    const dialog = await screen.findByRole('dialog')

    await openTask('Task Two')
    expect(screen.getByRole('dialog')).toBe(dialog)
    expect(within(dialog).getByText('给张三发送了周报邮件')).toBeInTheDocument()

    fireEvent.click(within(dialog).getByRole('button', { name: '继续重试' }))
    await waitFor(() => expect(api.readWorkspaceFile).toHaveBeenCalledWith('/up/weekly.pdf', 's1'))
    await waitFor(() => expect(screen.queryByText('重试前先核对')).toBeNull())

    // The draft belongs to Task One, not to the card in front.
    await waitFor(() => expect(screen.queryByText(/weekly\.pdf/)).toBeNull())
    expect(composer().value).toBe('')
    await openTask(FAILED_TITLE)
    await waitFor(() => expect(composer().value).toBe('把周报发给张三'))
    expect(await screen.findByText('weekly.pdf')).toBeInTheDocument()
  })

  it('deleting the task closes the dialog', async () => {
    vi.stubGlobal('confirm', vi.fn(() => true))
    await renderBooted()
    await openTask(FAILED_TITLE)
    fireEvent.click(await retryButton())
    await screen.findByRole('dialog')

    fireEvent.click(screen.getByRole('button', { name: `删除任务：${FAILED_TITLE}` }))

    await waitFor(() => expect(api.deleteSession).toHaveBeenCalledWith('s1'))
    await waitFor(() => expect(screen.queryByText('重试前先核对')).toBeNull())
    expect(api.readWorkspaceFile).not.toHaveBeenCalled()
  })

  it('a failed turn without effects skips the dialog', async () => {
    api.histories = { s1: [{ role: 'user', text: 'hello', retry_draft: { text: 'hello', attachments: [], needs_reselect: false } }], s2: [] }
    await renderBooted()
    await openTask('hello')
    fireEvent.click(await retryButton())

    await waitFor(() => expect(composer().value).toBe('hello'))
    expect(screen.queryByText('重试前先核对')).toBeNull()
  })
})
