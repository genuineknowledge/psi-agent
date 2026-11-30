import { useEffect, useRef } from 'react'

import { fillOtp } from '../../services/authFlow'
import { useI18n } from '../../i18n'

type Props = {
  value: string
  onChange: (next: string) => void
  /** Fires once all 6 digits are in, for auto-submit (no button needed). */
  onComplete?: (code: string) => void
  /** Wrong-code error state: the whole input turns red and shakes slightly, not per cell. */
  invalid?: boolean
  disabled?: boolean
  /** Focus the first cell on mount. */
  autoFocus?: boolean
}

const SLOTS = [0, 1, 2, 3, 4, 5]

/**
 * Six-cell verification code input.
 *
 * Six separate inputs rather than one wide box: the design shows each digit in its own cell, and
 * `autocomplete="one-time-code"` still triggers the system SMS fill in this form. Fill and truncate rules
 * live in `authFlow.fillOtp`; this component only handles focus and events, so the logic stays testable.
 */
export default function HubOtpInput({
  value,
  onChange,
  onComplete,
  invalid = false,
  disabled = false,
  autoFocus = false,
}: Props) {
  const { t } = useI18n()
  const refs = useRef<(HTMLInputElement | null)[]>([])
  // Codes already auto-submitted, so a re-render cannot submit the same code twice
  const submitted = useRef('')

  useEffect(() => {
    if (autoFocus) refs.current[0]?.focus()
  }, [autoFocus])

  useEffect(() => {
    if (value.length === 6 && submitted.current !== value) {
      submitted.current = value
      onComplete?.(value)
    }
    if (value.length < 6) submitted.current = ''
  }, [value, onComplete])

  const focusAt = (i: number) => {
    const el = refs.current[Math.min(Math.max(i, 0), 5)]
    el?.focus()
    el?.select()
  }

  const onInput = (i: number, rawValue: string) => {
    const digits = rawValue.replace(/\D/g, '')
    const prev = value[i] ?? ''
    /* `e.target.value` is the cell's whole new value, not the key just typed: typing into a cell that already
     * holds a digit gives old + new. Judging intent by length alone would treat overwriting one digit as a
     * paste (turning 123456 into "19"), and repeated keys in one cell would duplicate digits, which users see
     * as "typed two identical digits at once" and "a correct code judged wrong".
     *
     * So strip the cell's old character here first, then hand a single key or a paste to fillOtp separately:
     * the component knows what each cell held, the pure function does not. */
    const typed = prev && digits.startsWith(prev) ? digits.slice(prev.length) : digits
    if (!typed) {
      // The key typed is the existing character itself (or the cell was cleared): nothing changed, not a paste
      if (!digits) onChange(value.slice(0, i) + value.slice(i + 1))
      return
    }
    const isPaste = typed.length > 1
    const next = isPaste ? fillOtp(value, i, typed) : fillOtp(value, i, typed.slice(-1))
    onChange(next)
    // After a paste focus goes to the last cell; after a single key it moves forward one
    focusAt(isPaste ? next.length - 1 : i + 1)
  }

  const onKeyDown = (i: number, e: React.KeyboardEvent<HTMLInputElement>) => {
    if (e.key === 'Backspace') {
      e.preventDefault()
      if (value[i]) {
        // Current cell has a value: delete it, focus stays
        onChange(value.slice(0, i) + value.slice(i + 1))
        return
      }
      // Current cell is empty: go back one cell and delete that one (backspace steps back)
      if (i > 0) {
        onChange(value.slice(0, i - 1) + value.slice(i))
        focusAt(i - 1)
      }
      return
    }
    if (e.key === 'ArrowLeft') {
      e.preventDefault()
      focusAt(i - 1)
    } else if (e.key === 'ArrowRight') {
      e.preventDefault()
      focusAt(i + 1)
    }
  }

  return (
    <div className={`hub-otp${invalid ? ' bad' : ''}`} role="group" aria-label={t('auth.otpGroupAria')}>
      {SLOTS.map((i) => (
        <input
          key={i}
          ref={(el) => {
            refs.current[i] = el
          }}
          value={value[i] ?? ''}
          onChange={(e) => onInput(i, e.target.value)}
          onKeyDown={(e) => onKeyDown(i, e)}
          onFocus={(e) => e.currentTarget.select()}
          disabled={disabled}
          inputMode="numeric"
          autoComplete="one-time-code"
          aria-label={t('auth.otpSlotAria', { n: i + 1 })}
          aria-invalid={invalid || undefined}
          maxLength={6}
        />
      ))}
    </div>
  )
}
