/** Free-quota dialog: mounted for real, and its acknowledge button really clicked.
 *
 * services/quotaExceeded.test.ts tests detection; this file tests that the dialog renders its copy and
 * that the close callback is wired.
 *
 * @vitest-environment jsdom
 */

import '@testing-library/jest-dom/vitest'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import QuotaExceededDialog from './QuotaExceededDialog'

afterEach(cleanup)

describe('QuotaExceededDialog', () => {
  it('shows the quota copy and closes on 知道了', () => {
    const onClose = vi.fn()
    render(<QuotaExceededDialog show onClose={onClose} />)

    expect(screen.getByRole('dialog')).toBeTruthy()
    expect(screen.getByText('免费模型额度已用完')).toBeTruthy()
    expect(screen.getByText(/填写自己的 API Key/)).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: '知道了' }))
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('renders nothing when hidden', () => {
    const { container } = render(
      <QuotaExceededDialog show={false} onClose={() => {}} />,
    )
    expect(container.innerHTML).toBe('')
  })
})
