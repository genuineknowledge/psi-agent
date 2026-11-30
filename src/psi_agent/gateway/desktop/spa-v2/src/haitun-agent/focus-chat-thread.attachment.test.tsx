/**
 * Attachment chip behaviour: an ordinary attachment on a message shows its
 * file name and its preview action is wired to the handler.
 *
 * The chip is a React <button>, so it never passes through the sanitizer; what
 * can regress is the wiring. FilePreview and the path loader are replaced with
 * probes so the test sees exactly what the click triggers.
 *
 * @vitest-environment jsdom
 */

import '@testing-library/jest-dom/vitest'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { translate } from '../i18n'
import type { ChatFile, ChatMessage } from './model'

// Typed with the real signature (file, workspaceRoot, sessionId) so the call below and
// the recorded calls are checked against it.
type EnsureChatFileData = typeof import('../utils/filePreviewUtils').ensureChatFileData

const ensureChatFileData = vi.fn<EnsureChatFileData>(async (file) => ({ ...file, data: 'bG9hZGVk' }))

vi.mock('../utils/filePreviewUtils', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../utils/filePreviewUtils')>()
  return { ...actual, ensureChatFileData: (...args: Parameters<EnsureChatFileData>) => ensureChatFileData(...args) }
})

vi.mock('../components/FilePreview', () => ({
  default: ({ file, onClose }: { file: ChatFile; onClose: () => void }) => (
    <div role="dialog" data-testid="preview-probe">
      <span data-testid="preview-name">{file.name}</span>
      <span data-testid="preview-data">{file.data}</span>
      <button type="button" onClick={onClose}>probe-close</button>
    </div>
  ),
}))

import { FocusChatThread } from './focus-chat-thread'

// The reveal button's aria-label also contains the file name, so pick the chip
// by its class instead of by role and name.
function chipFor(name: string): HTMLElement {
  const chips = [...document.querySelectorAll<HTMLElement>('button.focus-chat-file-chip')]
  const hit = chips.filter((c) => c.textContent?.includes(name))
  expect(hit).toHaveLength(1)
  return hit[0]
}

function thread(files: ChatFile[]): ChatMessage[] {
  return [
    { role: 'user', text: 'make a report' },
    { role: 'agent', text: 'Done, the report is attached.', files },
  ]
}

function renderThread(files: ChatFile[], extra: { workspaceRoot?: string; sessionId?: string } = {}) {
  return render(
    <FocusChatThread messages={thread(files)} typing={false} title="t" {...extra} />,
  )
}

beforeEach(() => {
  ensureChatFileData.mockClear()
})
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('attachment chip', () => {
  it('shows the file name and opens the preview with that file on click', () => {
    renderThread([{ name: 'report.md', data: 'IyBoZWxsbw==' }])

    const chip = chipFor('report.md')
    expect(chip).toHaveTextContent('report.md')
    expect(chip).toBeEnabled()
    expect(screen.queryByTestId('preview-probe')).toBeNull()

    fireEvent.click(chip)

    expect(screen.getByTestId('preview-name')).toHaveTextContent('report.md')
    expect(screen.getByTestId('preview-data')).toHaveTextContent('IyBoZWxsbw==')
    expect(ensureChatFileData).not.toHaveBeenCalled()
  })

  it('loads a path-only attachment through the loader, with workspace and session, before opening', async () => {
    renderThread([{ name: 'summary.md', data: '', path: '/work/summary.md' }], {
      workspaceRoot: '/work',
      sessionId: 'sess-1',
    })

    fireEvent.click(chipFor('summary.md'))

    await waitFor(() => expect(screen.getByTestId('preview-name')).toHaveTextContent('summary.md'))
    expect(ensureChatFileData).toHaveBeenCalledTimes(1)
    expect(ensureChatFileData.mock.calls[0]).toEqual([
      { name: 'summary.md', data: '', path: '/work/summary.md' },
      '/work',
      'sess-1',
    ])
    expect(screen.getByTestId('preview-data')).toHaveTextContent('bG9hZGVk')
  })

  it('control: a format that cannot be previewed opens nothing, says why, and offers a download', () => {
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    renderThread([
      { name: 'bundle.zip', data: 'UEsDBA==' },
      { name: 'report.md', data: 'IyBoZWxsbw==' },
    ])

    // The unsupported chip is not a bare greyed-out button. Its tooltip and accessible name give
    // the reason, and it is ``aria-disabled`` (not ``disabled``) so the tooltip shows and it can focus.
    const reason = translate('zh-CN', 'chat.attachmentUnresolved.open.unsupported', { name: 'bundle.zip' })
    const chip = chipFor('bundle.zip')
    expect(chip).toHaveTextContent('bundle.zip')
    expect(chip).toHaveTextContent(translate('zh-CN', 'chat.previewUnsupported'))
    expect(chip).toHaveAttribute('title', reason)
    expect(chip).toHaveAttribute('aria-label', reason)
    expect(chip).toHaveAttribute('aria-disabled', 'true')

    // Still opens no preview and never touches the loader.
    fireEvent.click(chip)
    expect(screen.queryByTestId('preview-probe')).toBeNull()
    expect(ensureChatFileData).not.toHaveBeenCalled()

    // The download action is offered instead, and works.
    fireEvent.click(screen.getByRole('button', { name: translate('zh-CN', 'drawer.downloadAria', { name: 'bundle.zip' }) }))
    expect(click).toHaveBeenCalledTimes(1)
    expect(screen.queryByTestId('preview-probe')).toBeNull()

    // The two kinds stay distinguishable: the previewable chip is a plain enabled chip with no
    // reason, no aria-disabled, and no download button of its own, and it does open the preview.
    const previewable = chipFor('report.md')
    expect(previewable).toBeEnabled()
    expect(previewable).not.toHaveAttribute('aria-disabled')
    expect(previewable).not.toHaveAttribute('aria-label')
    expect(previewable).toHaveTextContent(translate('zh-CN', 'chat.preview'))
    expect(screen.queryByRole('button', { name: translate('zh-CN', 'drawer.downloadAria', { name: 'report.md' }) })).toBeNull()
    fireEvent.click(previewable)
    expect(screen.getByTestId('preview-name')).toHaveTextContent('report.md')
  })

  it('control: a path-less empty attachment cannot be previewed and the loader is never called', () => {
    renderThread([{ name: 'ghost.md', data: '' }])

    const chip = chipFor('ghost.md')
    expect(chip).toBeDisabled()
    fireEvent.click(chip)
    expect(screen.queryByTestId('preview-probe')).toBeNull()
    expect(ensureChatFileData).not.toHaveBeenCalled()
  })

  it('closing the preview removes it again', () => {
    renderThread([{ name: 'report.md', data: 'IyBoZWxsbw==' }])
    fireEvent.click(chipFor('report.md'))
    expect(screen.getByTestId('preview-probe')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'probe-close' }))
    expect(screen.queryByTestId('preview-probe')).toBeNull()
  })
})
