/** Model-switch prompt dialog: mounted for real, real buttons clicked, no raw key leaks in any of the
 * three languages.
 *
 * @vitest-environment jsdom
 */

import '@testing-library/jest-dom/vitest'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { LanguageProvider } from '../i18n'
import type { Recipient } from '../services/api'
import ModelSwitchDialog from './ModelSwitchDialog'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const CURRENT: Recipient[] = [
  { role: 'direct', label: 'model-a', provider: 'openai', model: 'model-a', host: 'a.example' },
]
const NEXT: Recipient[] = [
  { role: 'selector', label: 'model-sel', provider: 'openai', model: 'model-sel', host: 'sel.example' },
  { role: 'candidate', label: 'pool-b', provider: 'openai', model: 'model-b', host: 'b.example' },
  { role: 'aggregator', label: 'model-c', provider: 'openai', model: 'model-c', host: 'c.example' },
  { role: 'fallback', label: 'model-d', provider: 'openai', model: 'model-d', host: 'd.example' },
]

function renderDialog(over: Partial<React.ComponentProps<typeof ModelSwitchDialog>> = {}) {
  const props = {
    show: true,
    current: CURRENT,
    next: NEXT,
    historyMessages: 6,
    onContinue: vi.fn(),
    onFreshStart: vi.fn(),
    onCancel: vi.fn(),
    ...over,
  }
  render(<ModelSwitchDialog {...props} />)
  return props
}

describe('ModelSwitchDialog', () => {
  it('lists every new recipient with its host and says history is reused', () => {
    renderDialog()

    const dialog = screen.getByRole('dialog')
    expect(dialog).toBeTruthy()
    for (const host of ['sel.example', 'b.example', 'c.example', 'd.example']) {
      expect(dialog.textContent).toContain(host)
    }
    // Previous recipients are listed too, so the user sees what changes.
    expect(dialog.textContent).toContain('a.example')
    // The notice states the count and that tool output goes along.
    expect(dialog.textContent).toContain('6')
    expect(dialog.textContent).toMatch(/工具输出/)
  })

  it('says the receivers changed (not that a model was deleted) for the changed reason', () => {
    renderDialog({ reason: 'changed' })
    const text = screen.getByRole('dialog').textContent ?? ''
    expect(text).toContain('接收方发生了变化')
    expect(text).not.toContain('将更换')
  })

  it('a clean start whose receivers moved is shown even though there is no history', () => {
    renderDialog({ reason: 'fresh-changed', historyMessages: 0 })
    const text = screen.getByRole('dialog').textContent ?? ''
    expect(text).toContain('还没有发送')
    expect(text).toContain('b.example')
    expect(text).not.toContain('modelSwitch.')
  })

  it('still stays closed with no history for the ordinary reasons', () => {
    renderDialog({ reason: 'rebind', historyMessages: 0 })
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('marks a second look when the pool moved while the user was deciding', () => {
    renderDialog({ stale: true })
    expect(screen.getByRole('dialog').textContent).toContain('模型池发生了变化')
  })

  it('does not show the second-look notice the first time', () => {
    renderDialog()
    expect(screen.getByRole('dialog').textContent).not.toContain('模型池发生了变化')
  })

  it('continue only reports continue', () => {
    const props = renderDialog()
    fireEvent.click(screen.getByRole('button', { name: '继续' }))
    expect(props.onContinue).toHaveBeenCalledTimes(1)
    expect(props.onFreshStart).not.toHaveBeenCalled()
    expect(props.onCancel).not.toHaveBeenCalled()
  })

  it('fresh start calls the new-task handler exactly once and never continue', () => {
    const props = renderDialog()
    fireEvent.click(screen.getByRole('button', { name: '从干净上下文开始' }))
    expect(props.onFreshStart).toHaveBeenCalledTimes(1)
    expect(props.onContinue).not.toHaveBeenCalled()
  })

  it('cancel reports cancel', () => {
    const props = renderDialog()
    fireEvent.click(screen.getByRole('button', { name: '取消' }))
    expect(props.onCancel).toHaveBeenCalledTimes(1)
    expect(props.onContinue).not.toHaveBeenCalled()
  })

  it('does not open when there is no history', () => {
    renderDialog({ historyMessages: 0 })
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('does not open when hidden', () => {
    renderDialog({ show: false })
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it.each([
    ['zh-CN', '继续', /工具输出/],
    ['zh-TW', '繼續', /工具輸出/],
    ['en-US', 'Continue', /tool output/i],
  ])('renders %s copy without raw i18n keys', async (language, continueLabel, notice) => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify({ language }), { status: 200 })),
    )
    render(
      <LanguageProvider>
        <ModelSwitchDialog
          show
          current={CURRENT}
          next={NEXT}
          historyMessages={6}
          onContinue={() => {}}
          onFreshStart={() => {}}
          onCancel={() => {}}
        />
      </LanguageProvider>,
    )

    await waitFor(() => expect(screen.getByRole('button', { name: continueLabel })).toBeTruthy())
    const text = screen.getByRole('dialog').textContent ?? ''
    expect(text).toMatch(notice)
    expect(text).not.toMatch(/modelSwitch\./)
  })
})
