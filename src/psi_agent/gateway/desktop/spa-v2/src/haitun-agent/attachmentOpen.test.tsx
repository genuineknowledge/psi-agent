/** After a restart an attachment chip either opens or says why it cannot.
 *
 * The chips here come from ``historyToChat`` (empty ``data`` + ``path``), exactly what
 * the SPA holds after a Gateway restart. A click must go through ``readWorkspaceFile``
 * and, for a known failure, show the reason in the preview drawer instead of a
 * blank drawer, a ``window.alert`` or the raw server string.
 *
 * @vitest-environment jsdom
 */

import '@testing-library/jest-dom/vitest'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { translate, type Language } from '../i18n'
import { historyToChat } from '../services/sessionBridge'
import { FocusChatThread } from './focus-chat-thread'
import type { Task } from './model'
import { ArtifactDrawer } from './workspace-overlays'

const UPLOAD = '/Users/u/Downloads/.psi/2026-11-11/abc/report.pdf'

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

function renderRestartedThread() {
  const messages = historyToChat([{ role: 'user', text: '看一下', recvs: [UPLOAD] }])
  expect(messages[0]?.files?.[0]).toEqual({ name: 'report.pdf', data: '', path: UPLOAD })
  return render(<FocusChatThread messages={messages} typing={false} title="t" sessionId="s1" />)
}

/** The attachment chip itself (the folder button beside it has the file name in its label too). */
function chip(): HTMLElement {
  const el = document.querySelector<HTMLElement>('.focus-chat-file-chip')
  if (!el) throw new Error('attachment chip not rendered')
  return el
}

function stubFetch(status: number, body: unknown) {
  const fetchMock = vi.fn(async () => jsonResponse(body, status))
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

beforeEach(() => {
  vi.spyOn(window, 'alert').mockImplementation(() => {})
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('reopening an attachment after a restart', () => {
  it('asks the Gateway for the stub path with the session id', async () => {
    const fetchMock = stubFetch(404, { error: 'gone', code: 'upload_missing' })
    renderRestartedThread()
    fireEvent.click(chip())
    await waitFor(() => expect(fetchMock).toHaveBeenCalled())
    const calls = fetchMock.mock.calls as unknown as [string][]
    const url = new URL(calls[0]![0], 'http://localhost')
    expect(url.pathname).toBe('/workspace/file')
    expect(url.searchParams.get('path')).toBe(UPLOAD)
    expect(url.searchParams.get('session_id')).toBe('s1')
  })

  it.each<[string, number, Record<string, unknown>, string]>([
    ['changed since upload (409)', 409, { error: 'x', code: 'upload_changed' }, 'changed'],
    ['file gone (404)', 404, { error: 'x', code: 'upload_missing' }, 'missing'],
    ['moved away, plain 404', 404, { error: 'Path not found' }, 'missing'],
    ['legacy record, no digest (403)', 403, { error: 'x', code: 'upload_unverifiable' }, 'unverifiable'],
    ['not authorized (403)', 403, { error: 'file is not an authorized upload' }, 'forbidden'],
    ['too large (413)', 413, { error: 'x', code: 'upload_too_large' }, 'tooLarge'],
  ])('explains %s in the drawer, in every language', async (_label, status, body, reason) => {
    stubFetch(status, body)
    renderRestartedThread()
    fireEvent.click(chip())

    const drawer = await screen.findByRole('dialog')
    for (const language of ['zh-CN', 'zh-TW', 'en-US'] as Language[]) {
      const expected = translate(language, `chat.attachmentUnresolved.open.${reason}`, { name: 'report.pdf' })
      expect(expected).not.toBe(`chat.attachmentUnresolved.open.${reason}`)
      expect(expected).toContain('report.pdf')
    }
    // The test renders without a provider: the default (zh-CN) copy is what shows.
    const expected = translate('zh-CN', `chat.attachmentUnresolved.open.${reason}`, { name: 'report.pdf' })
    expect(drawer).toHaveTextContent(expected)
    // Not the raw server string, and not a blocking alert.
    expect(drawer).not.toHaveTextContent('Path not found')
    expect(window.alert).not.toHaveBeenCalled()
  })

  it('keeps the old alert for a failure that is not a known file state', async () => {
    stubFetch(500, { error: 'boom' })
    renderRestartedThread()
    fireEvent.click(chip())
    await waitFor(() => expect(window.alert).toHaveBeenCalledWith('boom'))
    expect(screen.queryByRole('dialog')).toBeNull()
  })
})

describe('reopening a deliverable from the chest after a restart', () => {
  it('explains a vanished file instead of showing the raw server text', async () => {
    stubFetch(404, { error: 'Path not found: /ws/out.md' })
    const task = {
      id: 's1',
      title: 't',
      shortTitle: 't',
      deliverables: ['out.md'],
      newDeliverables: [],
      deliverablePaths: { 'out.md': '/ws/out.md' },
      status: 'done',
      statusLabel: 'done',
    } as unknown as Task
    render(<ArtifactDrawer task={task} listMode="history" onClose={() => {}} />)

    const expected = translate('zh-CN', 'chat.attachmentUnresolved.open.missing', { name: 'out.md' })
    expect(await screen.findByText(expected)).toBeInTheDocument()
    expect(screen.queryByText(/Path not found/)).toBeNull()
  })
})

const b64 = (text: string) => btoa(text)

describe('a path-only (legacy) upload that is still on disk', () => {
  const NOTE = translate('zh-CN', 'preview.unverified')

  it('opens in the chat preview with the "original cannot be verified" note', async () => {
    stubFetch(200, { name: 'notes.md', data: b64('# hi'), path: '/Users/u/Downloads/.psi/old/notes.md', unverified: true })
    const messages = historyToChat([{ role: 'user', text: '看', recvs: ['/Users/u/Downloads/.psi/old/notes.md'] }])
    render(<FocusChatThread messages={messages} typing={false} title="t" sessionId="s1" />)
    fireEvent.click(chip())

    const drawer = await screen.findByRole('dialog')
    expect(drawer).toHaveTextContent(NOTE)
    expect(NOTE).toContain('原文无法核对')
    for (const language of ['zh-TW', 'en-US'] as Language[]) {
      expect(translate(language, 'preview.unverified')).not.toBe('preview.unverified')
    }
  })

  it('shows no note for a verified upload', async () => {
    stubFetch(200, { name: 'notes.md', data: b64('# hi'), path: '/Users/u/Downloads/.psi/new/notes.md' })
    const messages = historyToChat([{ role: 'user', text: '看', recvs: ['/Users/u/Downloads/.psi/new/notes.md'] }])
    render(<FocusChatThread messages={messages} typing={false} title="t" sessionId="s1" />)
    fireEvent.click(chip())
    const drawer = await screen.findByRole('dialog')
    await waitFor(() => expect(drawer.querySelector('.preview-drawer-body')).not.toBeNull())
    expect(drawer).not.toHaveTextContent(NOTE)
  })

  it('also shows the note in the chest drawer', async () => {
    stubFetch(200, { name: 'out.md', data: b64('# hi'), path: '/ws/out.md', unverified: true })
    const task = {
      id: 's1',
      title: 't',
      shortTitle: 't',
      deliverables: ['out.md'],
      newDeliverables: [],
      deliverablePaths: { 'out.md': '/Users/u/Downloads/.psi/old/out.md' },
      status: 'done',
      statusLabel: 'done',
    } as unknown as Task
    render(<ArtifactDrawer task={task} listMode="history" onClose={() => {}} />)
    expect(await screen.findByText(NOTE)).toBeInTheDocument()
  })
})

describe('an attachment whose type has no in-page preview', () => {
  const PATH = '/Users/u/Downloads/.psi/2026-11-11/abc/bundle.zip'

  it('says why it cannot be previewed and still offers download and show-in-folder', async () => {
    const fetchMock = stubFetch(200, { name: 'bundle.zip', data: b64('PK'), path: PATH })
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    const messages = historyToChat([{ role: 'user', text: '看', recvs: [PATH] }])
    render(<FocusChatThread messages={messages} typing={false} title="t" sessionId="s1" />)

    const reason = translate('zh-CN', 'chat.attachmentUnresolved.open.unsupported', { name: 'bundle.zip' })
    const unsupported = chip()
    // Not just greyed out: the reason is in the tooltip and in the accessible name.
    expect(unsupported).toHaveAttribute('title', reason)
    expect(unsupported).toHaveAttribute('aria-label', reason)
    expect(unsupported).toHaveAttribute('aria-disabled', 'true')
    expect(unsupported).toHaveTextContent(translate('zh-CN', 'chat.previewUnsupported'))
    for (const language of ['zh-TW', 'en-US'] as Language[]) {
      expect(translate(language, 'chat.attachmentUnresolved.open.unsupported', { name: 'x' })).not.toContain('chat.')
      expect(translate(language, 'chat.previewUnsupported')).not.toBe('chat.previewUnsupported')
    }

    // Clicking the chip does nothing (no fetch, no drawer).
    fireEvent.click(unsupported)
    expect(fetchMock).not.toHaveBeenCalled()
    expect(screen.queryByRole('dialog')).toBeNull()

    // Existing actions stay available: show in folder (has a path) and download.
    expect(screen.getByRole('button', { name: translate('zh-CN', 'chat.showInFolderAria', { name: 'bundle.zip' }) })).toBeEnabled()
    fireEvent.click(screen.getByRole('button', { name: translate('zh-CN', 'drawer.downloadAria', { name: 'bundle.zip' }) }))
    await waitFor(() => expect(click).toHaveBeenCalled())
    const calls = fetchMock.mock.calls as unknown as [string][]
    expect(new URL(calls[0]![0], 'http://localhost').searchParams.get('path')).toBe(PATH)
  })

  it('explains a download that fails for a known reason instead of a bare alert', async () => {
    stubFetch(409, { error: 'x', code: 'upload_changed' })
    const messages = historyToChat([{ role: 'user', text: '看', recvs: [PATH] }])
    render(<FocusChatThread messages={messages} typing={false} title="t" sessionId="s1" />)
    fireEvent.click(screen.getByRole('button', { name: translate('zh-CN', 'drawer.downloadAria', { name: 'bundle.zip' }) }))
    await waitFor(() =>
      expect(window.alert).toHaveBeenCalledWith(
        translate('zh-CN', 'chat.attachmentUnresolved.open.changed', { name: 'bundle.zip' }),
      ),
    )
  })
})

describe('downloading an unverified legacy upload', () => {
  const PATH = '/Users/u/Downloads/.psi/old/bundle.zip'
  const confirmText = translate('zh-CN', 'preview.unverifiedDownloadConfirm', { name: 'bundle.zip' })

  function setup() {
    stubFetch(200, { name: 'bundle.zip', data: b64('PK'), path: PATH, unverified: true })
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    const messages = historyToChat([{ role: 'user', text: '看', recvs: [PATH] }])
    render(<FocusChatThread messages={messages} typing={false} title="t" sessionId="s1" />)
    const download = screen.getByRole('button', { name: translate('zh-CN', 'drawer.downloadAria', { name: 'bundle.zip' }) })
    return { click, download }
  }

  it('asks before saving bytes whose original cannot be verified, and the question says so', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    const { click, download } = setup()
    fireEvent.click(download)
    await waitFor(() => expect(click).toHaveBeenCalled())
    expect(confirm).toHaveBeenCalledWith(confirmText)
    expect(confirmText).toContain('原文无法核对')
    for (const language of ['zh-TW', 'en-US'] as Language[]) {
      expect(translate(language, 'preview.unverifiedDownloadConfirm', { name: 'x' })).not.toContain('preview.')
    }
  })

  it('does not download when the user declines', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const { click, download } = setup()
    fireEvent.click(download)
    await waitFor(() => expect(confirm).toHaveBeenCalled())
    expect(click).not.toHaveBeenCalled()
  })

  it('does not ask for a verified upload', async () => {
    stubFetch(200, { name: 'bundle.zip', data: b64('PK'), path: PATH })
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const messages = historyToChat([{ role: 'user', text: '看', recvs: [PATH] }])
    render(<FocusChatThread messages={messages} typing={false} title="t" sessionId="s1" />)
    fireEvent.click(screen.getByRole('button', { name: translate('zh-CN', 'drawer.downloadAria', { name: 'bundle.zip' }) }))
    await waitFor(() => expect(click).toHaveBeenCalled())
    expect(confirm).not.toHaveBeenCalled()
  })

  it('asks in the chest drawer too', async () => {
    stubFetch(200, { name: 'out.md', data: b64('# hi'), path: '/x/out.md', unverified: true })
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    const task = {
      id: 's1', title: 't', shortTitle: 't', deliverables: ['out.md'], newDeliverables: [],
      deliverablePaths: { 'out.md': '/Users/u/Downloads/.psi/old/out.md' }, status: 'done', statusLabel: 'done',
    } as unknown as Task
    render(<ArtifactDrawer task={task} listMode="history" onClose={() => {}} />)
    await screen.findByText(translate('zh-CN', 'preview.unverified'))
    fireEvent.click(screen.getByRole('button', { name: translate('zh-CN', 'drawer.downloadAria', { name: 'out.md' }) }))
    await waitFor(() => expect(confirm).toHaveBeenCalledWith(translate('zh-CN', 'preview.unverifiedDownloadConfirm', { name: 'out.md' })))
    expect(click).not.toHaveBeenCalled()
  })
})
