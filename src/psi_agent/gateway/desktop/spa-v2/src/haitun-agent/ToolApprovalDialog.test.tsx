/** Tool approval: the stream hands over ``approval_request`` chunks, and the dialog answers them.
 *
 * @vitest-environment jsdom
 */

import '@testing-library/jest-dom/vitest'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { LanguageProvider, type Language } from '../i18n'
import { parseApprovalRequest, streamSessionChat } from '../services/chatStream'
import { ToolApprovalDialog } from './ToolApprovalDialog'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const request = { id: 'r1', tool: 'bash', args: { command: 'rm -rf build' } }

function renderIn(language: Language, onAnswer = vi.fn()) {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ language }))))
  render(
    <LanguageProvider>
      <ToolApprovalDialog request={request} onAnswer={onAnswer} />
    </LanguageProvider>,
  )
  return onAnswer
}

describe('parseApprovalRequest', () => {
  it('reads the id, tool and args the Session sends', () => {
    expect(parseApprovalRequest(JSON.stringify(request))).toEqual(request)
  })

  it.each([undefined, '', 'not json', '[]', '{"tool":"bash"}', '{"id":"x"}'])('rejects %s', (raw) => {
    expect(parseApprovalRequest(raw)).toBeNull()
  })

  it('treats non-object args as empty', () => {
    expect(parseApprovalRequest('{"id":"x","tool":"t","args":[1]}')).toEqual({ id: 'x', tool: 't', args: {} })
  })
})

describe('streamSessionChat', () => {
  it('passes an approval request to onApproval and keeps it out of the reasoning text', async () => {
    const events = [
      { type: 'reasoning', text: '[Approval needed: bash]', kind: 'approval_request', tool_name: 'bash', tool_args: JSON.stringify(request) },
      { type: 'text', text: 'done' },
    ]
    const body = events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join('') + 'data: [DONE]\n\n'
    vi.stubGlobal('fetch', vi.fn(async () => new Response(body, { headers: { 'Content-Type': 'text/event-stream' } })))
    const onApproval = vi.fn()
    const onReasoning = vi.fn()

    const result = await streamSessionChat('s1', 'hi', [], undefined, { onApproval, onReasoning })

    expect(onApproval).toHaveBeenCalledWith(request)
    expect(onReasoning).not.toHaveBeenCalled()
    expect(result.text).toBe('done')
  })
})

describe('ToolApprovalDialog', () => {
  it('shows the tool and its arguments', async () => {
    renderIn('en-US')
    await waitFor(() => expect(screen.getByText('Approve this action?')).toBeInTheDocument())
    expect(screen.getByText(/run the tool bash/)).toBeInTheDocument()
    expect(screen.getByText(/rm -rf build/)).toBeInTheDocument()
  })

  it.each([
    ['允许', true],
    ['拒绝', false],
  ])('%s answers %s', async (label, approve) => {
    const onAnswer = renderIn('zh-CN')
    fireEvent.click(await screen.findByRole('button', { name: label }))
    await waitFor(() => expect(onAnswer).toHaveBeenCalledWith(approve))
    expect(onAnswer).toHaveBeenCalledTimes(1)
  })

  it('closing the dialog declines', async () => {
    const onAnswer = renderIn('zh-CN')
    const close = await screen.findAllByRole('button', { name: /关闭/ })
    fireEvent.click(close[0]!)
    await waitFor(() => expect(onAnswer).toHaveBeenCalledWith(false))
  })
})
