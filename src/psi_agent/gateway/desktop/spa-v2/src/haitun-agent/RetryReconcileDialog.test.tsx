/** Retry reconcile dialog: lists each effect of the previous turn; cancel triggers nothing.
 *
 * @vitest-environment jsdom
 */

import '@testing-library/jest-dom/vitest'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { LanguageProvider, translate, type Language } from '../i18n'
import type { TurnEffect } from './model'
import { RetryReconcileDialog } from './RetryReconcileDialog'

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const confirmed: TurnEffect = {
  tool: 'send_mail',
  kind: 'deliver',
  category: 'mail',
  text: '给张三发送了周报邮件',
  certainty: 'confirmed',
  destination: 'zhangsan@example.com',
  receipt_id: '',
  count: 1,
}

const uncertain: TurnEffect = {
  tool: 'upload_report',
  kind: 'deliver',
  category: 'file',
  text: '上传季度报表',
  certainty: 'uncertain',
  destination: '',
  receipt_id: 'RCPT-20261121-7',
  count: 1,
}

describe('RetryReconcileDialog', () => {
  it('lists every effect with its certainty and destination', () => {
    render(
      <RetryReconcileDialog show effects={[confirmed, uncertain]} onContinue={() => {}} onCancel={() => {}} />,
    )

    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(screen.getByText('重试前先核对')).toBeInTheDocument()
    expect(screen.getByText('上一轮在失败前已经执行了下面这些操作，重试不会撤销它们。')).toBeInTheDocument()

    const rows = screen.getAllByRole('listitem')
    expect(rows).toHaveLength(2)

    expect(rows[0]).toHaveTextContent('给张三发送了周报邮件')
    expect(rows[0]).toHaveTextContent('已确认')
    expect(rows[0]).toHaveTextContent('去向')
    expect(rows[0]).toHaveTextContent('zhangsan@example.com')
    expect(rows[0]).not.toHaveTextContent('回执')

    expect(rows[1]).toHaveTextContent('上传季度报表')
    expect(rows[1]).toHaveTextContent('结果未知')
    expect(rows[1]).toHaveTextContent('回执')
    expect(rows[1]).toHaveTextContent('RCPT-20261121-7')
    expect(rows[1]).not.toHaveTextContent('去向')

    expect(
      screen.getByText('结果未知的操作可能已经生效，请先到对应位置确认，再决定是否让它重做。'),
    ).toBeInTheDocument()
  })

  it('shows the read-only list without the uncertain hint when everything is confirmed', () => {
    render(<RetryReconcileDialog show effects={[confirmed]} onContinue={() => {}} onCancel={() => {}} />)

    expect(screen.getAllByRole('listitem')).toHaveLength(1)
    expect(screen.queryByText(/结果未知的操作可能已经生效/)).toBeNull()
    expect(screen.getByRole('button', { name: '继续重试' })).toBeEnabled()
  })

  it('cancel calls onCancel only', () => {
    const onCancel = vi.fn()
    const onContinue = vi.fn()
    render(<RetryReconcileDialog show effects={[uncertain]} onContinue={onContinue} onCancel={onCancel} />)

    fireEvent.click(screen.getByRole('button', { name: '取消' }))

    expect(onCancel).toHaveBeenCalledTimes(1)
    expect(onContinue).not.toHaveBeenCalled()
  })

  it('closing through the corner button or backdrop is a cancel, never a continue', () => {
    const onCancel = vi.fn()
    const onContinue = vi.fn()
    render(<RetryReconcileDialog show effects={[uncertain]} onContinue={onContinue} onCancel={onCancel} />)

    for (const button of screen.getAllByRole('button', { name: translate('zh-CN', 'app.close') })) {
      fireEvent.click(button)
    }

    expect(onCancel).toHaveBeenCalledTimes(2)
    expect(onContinue).not.toHaveBeenCalled()
  })

  it('continue calls onContinue only', () => {
    const onCancel = vi.fn()
    const onContinue = vi.fn()
    render(<RetryReconcileDialog show effects={[uncertain]} onContinue={onContinue} onCancel={onCancel} />)

    fireEvent.click(screen.getByRole('button', { name: '继续重试' }))

    expect(onContinue).toHaveBeenCalledTimes(1)
    expect(onCancel).not.toHaveBeenCalled()
  })

  it('renders nothing when hidden', () => {
    const { container } = render(
      <RetryReconcileDialog show={false} effects={[uncertain]} onContinue={() => {}} onCancel={() => {}} />,
    )
    expect(container.innerHTML).toBe('')
  })

  it('makes no network request while open or cancelled', () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    render(<RetryReconcileDialog show effects={[uncertain]} onContinue={() => {}} onCancel={() => {}} />)
    fireEvent.click(screen.getByRole('button', { name: '取消' }))
    expect(fetchMock).not.toHaveBeenCalled()
  })

  const LANGS: Language[] = ['en-US', 'zh-CN', 'zh-TW']

  it.each(LANGS)('renders in %s', async (language) => {
    // The provider asks the Gateway for the saved language on mount.
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify({ language }), { headers: { 'Content-Type': 'application/json' } })),
    )
    const title = translate(language, 'chat.reconcile.title')
    const others = LANGS.filter((l) => l !== language).map((l) => translate(l, 'chat.reconcile.title'))

    render(
      <LanguageProvider>
        <RetryReconcileDialog show effects={[confirmed, uncertain]} onContinue={() => {}} onCancel={() => {}} />
      </LanguageProvider>,
    )

    await waitFor(() => expect(screen.getByText(title)).toBeInTheDocument())
    expect(title).not.toBe('chat.reconcile.title')
    for (const other of others) {
      expect(other).not.toBe(title)
      expect(screen.queryByText(other)).toBeNull()
    }
    for (const key of ['continue', 'cancel', 'confirmed', 'uncertain', 'uncertainHint']) {
      const text = translate(language, `chat.reconcile.${key}`)
      expect(text).not.toBe(`chat.reconcile.${key}`)
      expect(screen.getAllByText(text).length).toBeGreaterThan(0)
    }
  })
})
