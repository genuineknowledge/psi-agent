/** Fake backend for the login UI smoke tests only. Not on any production code path.
 *
 * It lives under __fixtures__ and is injected only by *.test.tsx through vi.mock, so the bundler never
 * includes it (no production file imports it) and its fixed code can never ship.
 *
 * Do not import it statically from api.ts behind a switch such as `?authMock=1`: that would ship every user
 * a bypass into a fake logged-in state, and the fixed code would reach the build.
 *
 * The real login flow never goes through this file, and its fake data is no substitute for the real backend.
 */

import type { AuthDevice, AuthIdentity, AuthStatus, AuthUser } from '../../../services/api'

/** Fixed code. Real sending never uses a fixed value; this is only for clicking through by hand. */
export const MOCK_CODE = '123456'

/** Agreed inputs that trigger each failure state. */
export const SCENARIOS = {
  /** Phone: sending returns 429 (rate-limited, retryAfter 48) */
  rateLimited: '13800000429',
  /** Phone: sending returns the daily limit (the other rate-limit text) */
  dailyCap: '13800000888',
  /** Phone: sending fails on the network (offline) */
  offline: '13800000503',
  /** Phone: an existing user, logged in right after verification (skips create account) */
  existing: '13800138000',
  /** Email: an existing user */
  existingEmail: 'old@example.com',
} as const



const sleep = (ms: number) => new Promise((r) => window.setTimeout(r, ms))

type MockError = Error & { retryAfter?: number; remaining?: number }

function fail(code: string, extra: { retryAfter?: number; remaining?: number } = {}): never {
  const e = new Error(code) as MockError
  Object.assign(e, extra)
  throw e
}

/* ---------------------------------------------------------------- Session state */

let loggedIn = false
let credentialEncrypted = true
let pendingTemp = ''
let pendingChannel: 'phone' | 'email' = 'phone'
let pendingId = ''
/** Remaining verify attempts, to show the "N attempts left" and the text after they run out. */
let attemptsLeft = 5

const identities: AuthIdentity[] = []
let user: AuthUser = { id: '', displayName: null, avatarUrl: null, createdAt: '' }

const devices: AuthDevice[] = []

/** The initial three devices. reset deep-copies them back so cases do not contaminate each other. */
function seedDevices(): AuthDevice[] {
  return [
    {
      id: 'dev-local',
      platform: 'windows',
      name: 'DESKTOP-LOCAL',
      createdAt: '2026-08-01T09:00:00Z',
      lastSeenAt: new Date().toISOString(),
      current: true,
    },
    {
      id: 'dev-mac',
      platform: 'macos',
      name: 'MacBook Pro',
      createdAt: '2026-07-20T09:00:00Z',
      lastSeenAt: new Date(Date.now() - 2 * 3600_000).toISOString(),
      current: false,
    },
    {
      id: 'dev-desk',
      platform: 'windows',
      name: 'DESKTOP-A19F',
      createdAt: '2026-07-01T09:00:00Z',
      lastSeenAt: new Date(Date.now() - 3 * 86400_000).toISOString(),
      current: false,
    },
  ]
}

/**
 * Reset to the initial state: logged out, three devices.
 *
 * State is module-level and shared by every case in one import. Without a reset, a case that logs in leaves
 * the next one starting on the account panel, so the enter-account screen never renders and a string of "welcome text not found" failures hides
 * the real defect. When clicking by hand, reloading the page is enough.
 */
/** Simulate the gateway's reported credentialEncrypted (reset() restores true). */
export function setCredentialEncrypted(value: boolean): void {
  credentialEncrypted = value
}

export function reset(): void {
  credentialEncrypted = true
  loggedIn = false
  pendingTemp = ''
  pendingChannel = 'phone'
  pendingId = ''
  attemptsLeft = 5
  identities.length = 0
  user = { id: '', displayName: null, avatarUrl: null, createdAt: '' }
  devices.length = 0
  devices.push(...seedDevices())
}

/**
 * Set the state to logged in directly, without sending and verifying a code.
 *
 * For cases that must start on the account panel (the device management ones). It cannot be reached by logging in inside
 * the panel: a successful login closes back to the workbench and never enters the account panel; only
 * opening the account from the sidebar does. Setting up through login would build on a screen that never shows.
 *
 * The fields match `verify()`'s existing-user branch; change both together.
 */
export function seedLoggedIn(): void {
  loggedIn = true
  user = {
    id: 'u-mock-1',
    displayName: '海豚用户 8000',
    avatarUrl: null,
    createdAt: '2026-07-01T09:00:00Z',
  }
  identities.length = 0
  identities.push({
    provider: 'phone',
    identifier: SCENARIOS.existing,
    verifiedAt: new Date().toISOString(),
  })
}

reset()

/* ---------------------------------------------------------------- Endpoints */

export async function status(): Promise<AuthStatus> {
  await sleep(180)
  return {
    available: true,
    endpoint: 'mock://local',
    loggedIn,
    deviceKey: 'mock-device-key',
    platform: 'windows',
    // Defaults to true; use setCredentialEncrypted(false) to see the "credential not encrypted" warning
    credentialEncrypted,
  }
}

export async function sendCode(body: { phone?: string; email?: string }): Promise<{ retryAfter: number }> {
  await sleep(600) // long enough to see A1b's button spinner
  const id = body.phone ?? body.email ?? ''
  if (id === SCENARIOS.rateLimited) fail('rate_limited', { retryAfter: 48 })
  if (id === SCENARIOS.dailyCap) fail('BUSINESS_LIMIT_CONTROL', { retryAfter: 60 })
  if (id === SCENARIOS.offline) fail('upstream_unreachable')
  pendingChannel = body.phone ? 'phone' : 'email'
  pendingId = id
  attemptsLeft = 5
  return { retryAfter: 60 }
}

export async function verify(body: {
  code: string
  phone?: string
  email?: string
}): Promise<{
  token?: string
  registrationRequired?: boolean
  isNewUser?: boolean
  user?: AuthUser
}> {
  await sleep(500)
  if (body.code !== MOCK_CODE) {
    attemptsLeft -= 1
    if (attemptsLeft <= 0) fail('rate_limited') // attempts used up → verify-side rate limit
    fail('code_invalid', { remaining: attemptsLeft })
  }
  const id = body.phone ?? body.email ?? pendingId
  const known = id === SCENARIOS.existing || id === SCENARIOS.existingEmail
  if (known) {
    // Existing user: logged in directly, without create account
    loggedIn = true
    user = {
      id: 'u-mock-1',
      displayName: '海豚用户 8000',
      avatarUrl: null,
      createdAt: '2026-07-01T09:00:00Z',
    }
    if (!identities.length) {
      identities.push({
        provider: pendingChannel,
        identifier: id,
        verifiedAt: new Date().toISOString(),
      })
    }
    return { token: 'mock-token', user }
  }
  // The credential stays on the "gateway" side; only the credential-free new-user flag is returned, as the real /auth/verify does
  pendingTemp = 'mock-temp-token'
  return { registrationRequired: true, isNewUser: true }
}

export async function complete(body: { displayName?: string }): Promise<{ token: string; user: AuthUser }> {
  await sleep(700)
  if (!pendingTemp) fail('temp_token_invalid')
  pendingTemp = ''
  loggedIn = true
  user = {
    id: 'u-mock-new',
    displayName: body.displayName?.trim() || '海豚用户',
    avatarUrl: null,
    createdAt: new Date().toISOString(),
  }
  identities.length = 0
  identities.push({
    provider: pendingChannel,
    identifier: pendingId,
    verifiedAt: new Date().toISOString(),
  })
  return { token: 'mock-token', user }
}

export async function me(): Promise<{ user: AuthUser; identities: AuthIdentity[] }> {
  await sleep(150)
  if (!loggedIn) fail('unauthorized')
  return { user, identities: [...identities] }
}

export async function logout(): Promise<{ ok: boolean }> {
  await sleep(200)
  loggedIn = false
  identities.length = 0
  return { ok: true }
}

export async function listDevices(): Promise<{ devices: AuthDevice[] }> {
  await sleep(150)
  if (!loggedIn) fail('unauthorized')
  return { devices: [...devices] }
}

export async function revokeDevice(id: string): Promise<{ ok: boolean }> {
  await sleep(300)
  const i = devices.findIndex((d) => d.id === id)
  if (i < 0) fail('not_found')
  if (devices[i].current) fail('invalid_request') // the current device's row never offers a remove button
  devices.splice(i, 1)
  return { ok: true }
}

export async function bind(body: { code: string; phone?: string; email?: string }): Promise<{ ok: boolean }> {
  await sleep(400)
  if (body.code !== MOCK_CODE) fail('code_invalid', { remaining: 4 })
  const provider = body.phone ? 'phone' : 'email'
  const identifier = body.phone ?? body.email ?? ''
  if (identities.some((x) => x.provider === provider)) fail('invalid_request')
  identities.push({ provider, identifier, verifiedAt: new Date().toISOString() })
  return { ok: true }
}

export async function unbind(provider: 'phone' | 'email'): Promise<{ ok: boolean }> {
  await sleep(300)
  // Same rule as the cloud: the last identity cannot be unbound, or the account could never log in again
  if (identities.length <= 1) fail('conflict')
  const i = identities.findIndex((x) => x.provider === provider)
  if (i >= 0) identities.splice(i, 1)
  return { ok: true }
}
