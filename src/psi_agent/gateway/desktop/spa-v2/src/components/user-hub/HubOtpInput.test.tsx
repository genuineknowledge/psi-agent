/** Real-DOM tests for HubOtpInput.
 *
 * The bug is in what `e.target.value` means: each of the six cells is its own input, and typing into a
 * cell that already holds a digit gives `e.target.value` as old + new (two characters), not the key just
 * typed. A pure-function test of authFlow.fillOtp with one character always passes; only a real DOM and
 * real change events expose it.
 *
 * @vitest-environment jsdom
 */

import '@testing-library/jest-dom/vitest'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { useState } from 'react'

import HubOtpInput from './HubOtpInput'

afterEach(cleanup)

/** Controlled wrapper, used like HubLoginPanel uses it (value + onChange writing back to state). */
function Harness({ onComplete }: { onComplete?: (c: string) => void }) {
  const [code, setCode] = useState('')
  return (
    <>
      <HubOtpInput value={code} onChange={setCode} onComplete={onComplete} />
      <output data-testid="code">{code}</output>
    </>
  )
}

const slots = () => screen.getAllByRole('textbox') as HTMLInputElement[]
const codeText = () => screen.getByTestId('code').textContent

/** Mimic the browser: insert one character at the end of the input, then fire change.
 *
 * This is the source of the bug, not a fireEvent quirk: real typing includes the cell's existing digit
 * in `e.target.value`.
 */
function typeInto(el: HTMLInputElement, ch: string) {
  fireEvent.change(el, { target: { value: (el.value ?? '') + ch } })
}

describe('逐格键入', () => {
  it('空格子依次键入 6 位，结果就是所键顺序', () => {
    render(<Harness />)
    const s = slots()
    for (const [i, ch] of [...'123456'].entries()) typeInto(s[i], ch)
    expect(codeText()).toBe('123456')
  })

  it('回归：格内已有值时改写该格，不能把整串冲成两位', () => {
    render(<Harness />)
    const s = slots()
    for (const [i, ch] of [...'123456'].entries()) typeInto(s[i], ch)
    expect(codeText()).toBe('123456')

    // Back to cell 1 and change it to 9: the browser gives "19" (old "1" + new "9")
    typeInto(s[0], '9')
    expect(codeText()).toBe('923456')
  })

  it('回归：同一格连敲两下同一数字，不产生重复位', () => {
    render(<Harness />)
    const s = slots()
    typeInto(s[0], '1')
    expect(codeText()).toBe('1')
    // Focus has moved on, but the user types 1 into cell 0 again
    typeInto(s[0], '1')
    expect(codeText()).toBe('1')
  })
})

describe('粘贴', () => {
  it('整段 6 位从头铺满', () => {
    render(<Harness />)
    fireEvent.change(slots()[0], { target: { value: '654321' } })
    expect(codeText()).toBe('654321')
  })

  it('超长截断到 6 位', () => {
    render(<Harness />)
    fireEvent.change(slots()[0], { target: { value: '1234567890' } })
    expect(codeText()).toBe('123456')
  })

  it('非数字被剔除', () => {
    render(<Harness />)
    fireEvent.change(slots()[0], { target: { value: 'a1b2c3' } })
    expect(codeText()).toBe('123')
  })
})

describe('退格', () => {
  it('当前格有值：删本格', () => {
    render(<Harness />)
    const s = slots()
    for (const [i, ch] of [...'123'].entries()) typeInto(s[i], ch)
    fireEvent.keyDown(s[2], { key: 'Backspace' })
    expect(codeText()).toBe('12')
  })

  it('当前格为空：回退并删上一格', () => {
    render(<Harness />)
    const s = slots()
    for (const [i, ch] of [...'12'].entries()) typeInto(s[i], ch)
    fireEvent.keyDown(s[2], { key: 'Backspace' })
    expect(codeText()).toBe('1')
  })
})

describe('自动提交', () => {
  it('填满 6 位触发一次，且提交的是正确的码', () => {
    const onComplete = vi.fn()
    render(<Harness onComplete={onComplete} />)
    const s = slots()
    for (const [i, ch] of [...'112233'].entries()) typeInto(s[i], ch)
    expect(codeText()).toBe('112233')
    expect(onComplete).toHaveBeenCalledTimes(1)
    expect(onComplete).toHaveBeenCalledWith('112233')
  })

  it('改写其中一位后重新填满，提交改写后的码', () => {
    const onComplete = vi.fn()
    render(<Harness onComplete={onComplete} />)
    const s = slots()
    for (const [i, ch] of [...'123456'].entries()) typeInto(s[i], ch)
    onComplete.mockClear()
    fireEvent.keyDown(s[5], { key: 'Backspace' })   // delete one, back to 5 digits
    typeInto(s[5], '9')                              // fill it again
    expect(codeText()).toBe('123459')
    expect(onComplete).toHaveBeenLastCalledWith('123459')
  })
})
