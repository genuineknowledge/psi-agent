/** Pure logic of the login panel: validation, error-code text, the two-step decision, countdowns.
 *
 * A separate file so vitest can test it directly; checks that only run by clicking the UI do not get run.
 */

/** Cloud error codes that have their own message under ``auth.error.<code>`` in every i18n catalog.
 *
 * Unlisted codes are shown as-is so "unknown error" does not hide the clue. Wrong, expired and nonexistent
 * codes arrive as one ``code_invalid``, so an expired code is not enumerable. The two SMS-provider codes
 * stay separate: FREQUENCY_FAIL means wait, BUSINESS_LIMIT_CONTROL means none left today. ``bad_response`` and ``invalid_request`` come from the transport, not the business code table.
 */
export const AUTH_ERROR_CODES = [
  'code_invalid',
  'unauthorized',
  'forbidden',
  'rate_limited',
  'invalid_input',
  'provider_failure',
  'conflict',
  'invalid_platform',
  'not_found',
  'identity_taken',
  'last_identity',
  'FREQUENCY_FAIL',
  'BUSINESS_LIMIT_CONTROL',
  'upstream_unreachable',
  'auth_endpoint_not_configured',
  'bad_response',
  'invalid_request',
  'invalid_provider',
  'phone_or_email_required',
  'code_required',
] as const

/** A message the UI renders with ``t(key, vars)``. Logic returns keys; the catalogs hold the text. */
export interface AuthMessage {
  key: string
  vars?: Record<string, string | number>
  /** Shown verbatim when there is no catalog entry: an unknown cloud code. */
  raw?: string
}

export function authErrorMessage(err: unknown): AuthMessage {
  const raw = err instanceof Error ? err.message : String(err ?? '')
  if (!raw) return { key: 'auth.error.fallback' }
  if ((AUTH_ERROR_CODES as readonly string[]).includes(raw)) return { key: `auth.error.${raw}` }
  return { key: '', raw }
}

/** Mainland mobile number: the same rule as the server's ^1[3-9]\d{9}$, so the frontend cannot accept what the backend rejects. */
const PHONE_RE = /^1[3-9]\d{9}$/

export function isValidPhone(v: string): boolean {
  return PHONE_RE.test(v.trim())
}

/**
 * The login box shows a fixed +86, so the input takes only the 11-digit national number.
 * Autofill and paste often include `+86`/`86`/`0086`; truncating to 11 digits before stripping the prefix
 * would swallow the country code (`+86138…` → `86138001380`). Strip first, then truncate.
 */
export function normalizePhoneDigits(raw: string): string {
  let d = raw.replace(/\D/g, '')
  if (d.startsWith('0086')) d = d.slice(4)
  else if (d.startsWith('86')) d = d.slice(2)
  return d.slice(0, 11)
}

export function isValidEmail(v: string): boolean {
  const s = v.trim()
  if (s.split('@').length !== 2 || /\s/.test(s)) return false
  const [local, domain] = s.split('@')
  return Boolean(local) && domain.includes('.') && !domain.startsWith('.') && !domain.endsWith('.')
}

export type Channel = 'phone' | 'email'

/** Local validation before sending a code: the message key, or ``null`` when it passed. */
export function validateAccount(channel: Channel, value: string): string | null {
  if (channel === 'phone') return isValidPhone(value) ? null : 'auth.error.invalidPhone'
  return isValidEmail(value) ? null : 'auth.error.invalidEmail'
}

/** Keep digits only and cut to 6; pasted codes often contain spaces. */
export function normalizeCode(raw: string): string {
  return raw.replace(/\D/g, '').slice(0, 6)
}

/** The server's retryAfter wins; fall back to 60 seconds when it is missing or not positive. */
export function cooldownFrom(retryAfter: unknown): number {
  return typeof retryAfter === 'number' && retryAfter > 0 ? retryAfter : 60
}

/** Whether the verify response requires two-step registration (a new user). */
export function needsComplete(res: { token?: string; registrationRequired?: boolean }): boolean {
  return Boolean(res.registrationRequired) && !res.token
}

/** No token but marked as a new user: the account still has to be created. */
export function isNewUser(res: {
  token?: string
  registrationRequired?: boolean
  isNewUser?: boolean
}): boolean {
  return needsComplete(res) || Boolean(res.isNewUser && !res.token)
}

/* ---------------------------------------------------------------- Display logic for the input and code screens
 *
 * These are UI behaviors, as pure functions so vitest can assert them. Grouping,
 * masking and fill rules written inside the component could only be checked by clicking.
 */

/** Show a phone number grouped 3-4-4 (`138 0013 8000`). Display only; the raw value is submitted. */
export function groupPhone(digits: string): string {
  const d = digits.replace(/\D/g, '').slice(0, 11)
  const parts = [d.slice(0, 3), d.slice(3, 7), d.slice(7, 11)].filter(Boolean)
  return parts.join(' ')
}

/** Mask the middle four digits of a phone number (`+86 138****8000`), as logs never print a full number. */
export function maskPhone(digits: string): string {
  const d = digits.replace(/\D/g, '')
  if (d.length !== 11) return d
  return `+86 ${d.slice(0, 3)}****${d.slice(7)}`
}

/**
 * Display text for where the code was sent.
 *
 * Phone numbers are masked; email addresses are shown in full: users need to check the
 * domain for typos, the main reason mail does not arrive.
 */
export function maskAccount(channel: Channel, value: string): string {
  return channel === 'phone' ? maskPhone(value) : value.trim()
}

/** Code validity text shown to the user: 10 minutes for email, 5 minutes for SMS. */
export function codeTtlMinutes(channel: Channel): number {
  return channel === 'phone' ? 5 : 10
}

/**
 * Distribute user input into the six OTP cells.
 *
 * `index` is the focused cell. A paste (length > 1) fills from the first cell; a single character only
 * changes the current cell. Paste must fill automatically, and one keystroke must
 * not wipe digits already entered after it.
 */
export function fillOtp(current: string, index: number, raw: string): string {
  const typed = raw.replace(/\D/g, '')
  if (!typed) return current
  // Paste: fill from the start, truncating beyond 6 digits
  if (typed.length > 1) return typed.slice(0, 6)
  const digits = current.replace(/\D/g, '').slice(0, 6)
  /* Single key: change only the current cell. index is clamped to the filled length, so typing in an empty
   * cell past the end appends. Not clamping gives the same result (join('') collapses the holes of a sparse
   * array; both forms were checked over every input); the clamp only makes the intent explicit. */
  const at = Math.min(Math.max(index, 0), Math.min(digits.length, 5))
  const slots = digits.split('')
  slots[at] = typed
  return slots.join('').slice(0, 6)
}

/** Submit automatically once all 6 digits are in (no button needed). */
export function isOtpComplete(code: string): boolean {
  return /^\d{6}$/.test(code)
}

/* ---------------------------------------------------------------- Screen mapping
 *
 * The login flow has 12 screens (see ScreenId). "Current state → screen number" is a pure function so unit tests can
 * assert every screen is reachable and each state maps to exactly one screen; otherwise an unreachable
 * screen would only be found by clicking through by eye.
 */

/** Panel steps, one per screen group; see screenOf. */
export type LoginStep =
  | 'input' /* A1 / B1: enter phone or email */
  | 'code' /* A2 / B2: enter the code */
  | 'profile' /* A3: new user enters a nickname */
  | 'finishing' /* D4: between verify and complete */
  | 'account' /* C1: logged-in account panel */
  | 'devices' /* C2: device management sub-screen */
  | 'offline' /* D3: unreachable / session invalid */

export type ScreenState = {
  step: LoginStep
  channel: Channel
  /** A send-code request is in flight (A1b) */
  sending?: boolean
  /** Wrong code (D1) */
  codeError?: boolean
  /** Sending was rate-limited (D2) */
  rateLimited?: boolean
}

/** Screen id. A = phone, B = email, C = logged in, D = failure or finishing states. For self-checks and debugging only; it does not affect rendering. */
export type ScreenId =
  | 'A1' | 'A1b' | 'A2' | 'A3'
  | 'B1' | 'B2'
  | 'C1' | 'C2'
  | 'D1' | 'D2' | 'D3' | 'D4'

/**
 * Which screen the current state corresponds to.
 *
 * Order matters: failure states win over normal ones (rate limiting covers A1, a wrong code covers A2);
 * otherwise the user sees a normal screen with a small error line instead of the failure screen.
 */
export function screenOf(s: ScreenState): ScreenId {
  if (s.step === 'offline') return 'D3'
  if (s.step === 'finishing') return 'D4'
  if (s.step === 'account') return 'C1'
  if (s.step === 'devices') return 'C2'
  if (s.step === 'profile') return 'A3'
  if (s.step === 'code') {
    if (s.codeError) return 'D1'
    return s.channel === 'phone' ? 'A2' : 'B2'
  }
  // step === 'input'
  if (s.rateLimited) return 'D2'
  if (s.sending) return 'A1b'
  return s.channel === 'phone' ? 'A1' : 'B1'
}

/* ---------------------------------------------------------------- Error code → screen
 *
 * The D screens split failures into four screens. Each error code must map to exactly one, or rate
 * limiting would show as an ordinary error on A2 without its countdown.
 */

/** D1 inline error (stay on the code screen) / D2 send rate-limited / D3 offline or session invalid. */
export type FailScreen = 'D1' | 'D2' | 'D3'

const D2_CODES = new Set(['rate_limited', 'FREQUENCY_FAIL', 'BUSINESS_LIMIT_CONTROL'])
const D3_CODES = new Set(['unauthorized', 'upstream_unreachable', 'auth_endpoint_not_configured'])

/** Codes meaning the code itself is wrong; only these make D1 say so and decrement the attempts.
 *
 * One member: the cloud merges wrong, expired and nonexistent into ``code_invalid``. */
const CODE_WRONG_CODES = new Set(['code_invalid'])

/** Whether the error really says the user typed a wrong code.
 *
 * D1 is the fallback screen for every unlisted code, and its text is always "wrong code", so any backend
 * failure (404 missing route, 409 taken, 500) would be blamed on the user, who would keep retyping while
 * the real cause stayed hidden. So D1 has a second split: say "wrong code" only when that is confirmed.
 */
export function isCodeWrong(code: string): boolean {
  return CODE_WRONG_CODES.has(code)
}

/** Which screen an error code goes to. Unlisted codes stay on the current screen inline; jumping would lose what the user typed. */
export function failScreenFor(code: string): FailScreen {
  if (D2_CODES.has(code)) return 'D2'
  if (D3_CODES.has(code)) return 'D3'
  return 'D1'
}

/**
 * The daily limit gets its own text: not "wait a few seconds" but "none left today", with the email
 * channel as the way out (D2).
 */
export function isDailyCap(code: string): boolean {
  return code === 'BUSINESS_LIMIT_CONTROL'
}

/** Get the raw error code from an error (api.ts puts `{error}` into Error.message). */
export function errorCodeOf(err: unknown): string {
  return err instanceof Error ? err.message : String(err ?? '')
}

/**
 * Get `retryAfter` (seconds) from an error. AuthApiError has it; a plain Error does not.
 *
 * Deliberately no import of AuthApiError: this file is pure logic and must not depend on the api layer
 * (the unit tests would then need fetch). Read the field by shape.
 */
export function retryAfterOf(err: unknown): number | undefined {
  const v = (err as { retryAfter?: unknown } | null)?.retryAfter
  return typeof v === 'number' && v > 0 ? v : undefined
}

/** Get the remaining verify attempts from an error; undefined when absent, so the UI decides whether to mention them. */
export function remainingOf(err: unknown): number | undefined {
  const v = (err as { remaining?: unknown } | null)?.remaining
  return typeof v === 'number' && Number.isFinite(v) ? v : undefined
}

/**
 * Whether the registration credential (tempToken) expired or is invalid. It lives here so the component needs
 * no literal containing "token": a self-check requires that the login component source never mentions it,
 * so the frontend cannot hold a credential that XSS could read.
 */
export function isTempTokenExpired(code: string): boolean {
  return code === 'temp_token_invalid'
}

/**
 * Message for remaining verify attempts (D1: "wrong code, 3 attempts left").
 *
 * Use the server's `remaining` when given; otherwise only say the code is wrong and never guess a count,
 * which would be worse than silence, since the user would think they have chances left. At zero the text
 * asks for a new code.
 */
export function attemptsMessage(remaining: unknown): AuthMessage {
  if (typeof remaining !== 'number' || !Number.isFinite(remaining)) return { key: 'auth.error.codeWrong' }
  if (remaining <= 0) return { key: 'auth.error.attemptsExhausted' }
  return { key: 'auth.error.attemptsLeft', vars: { count: remaining } }
}

/** Attempts used up: clear the input and disable submit (D1). */
export function attemptsExhausted(remaining: unknown): boolean {
  return typeof remaining === 'number' && remaining <= 0
}
