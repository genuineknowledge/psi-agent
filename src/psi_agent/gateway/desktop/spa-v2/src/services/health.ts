import { gatewayOrigin } from './api'

/** How often the SPA checks a healthy gateway. Cheap: localhost stat + JSON. */
export const HEALTH_INTERVAL_MS = 30_000

/** Probe timeout. Must be shorter than the interval so probes never overlap. */
export const HEALTH_PROBE_TIMEOUT_MS = 5_000

/** Backoff after a failed probe. Capped at the normal interval. */
export const HEALTH_RETRY_DELAYS_MS = [2_000, 5_000, 10_000, 30_000] as const

export function healthRetryDelay(attempt: number): number {
  const index = Math.min(Math.max(attempt, 0), HEALTH_RETRY_DELAYS_MS.length - 1)
  return HEALTH_RETRY_DELAYS_MS[index]!
}

export type GatewayHealth = {
  /** False when the gateway has no ``/health`` (404). Callers keep probing on
   *  the same backoff but show no banner the gateway cannot explain. */
  supported: boolean
  /** Process reachable and answering. */
  ok: boolean
  /** ``index.html`` is readable *right now* — the UI can be re-served. */
  spaV2: boolean
  spaSource: string
  /** Frontend build id (index hash). */
  version: string
  appVersion: string
  pid: number
  uptimeSec: number
}

export const UNSUPPORTED_HEALTH: GatewayHealth = {
  supported: false,
  ok: true,
  spaV2: true,
  spaSource: '',
  version: '',
  appVersion: '',
  pid: 0,
  uptimeSec: 0,
}

function asString(value: unknown): string {
  return typeof value === 'string' ? value : ''
}

function asNumber(value: unknown): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : 0
}

function asBool(value: unknown, fallback: boolean): boolean {
  return typeof value === 'boolean' ? value : fallback
}

/** Probe ``GET /health`` once. Never throws: a failed probe is data, not an error. */
export async function probeGatewayHealth(
  fetchImpl: typeof fetch = fetch,
  timeoutMs: number = HEALTH_PROBE_TIMEOUT_MS,
): Promise<GatewayHealth> {
  const controller = new AbortController()
  const timer = timeoutMs > 0 ? setTimeout(() => controller.abort(), timeoutMs) : undefined
  try {
    const r = await fetchImpl(`${gatewayOrigin()}/health`, {
      method: 'GET',
      cache: 'no-store',
      signal: controller.signal,
    })
    if (r.status === 404) {
      // Old gateway (or a proxy that does not expose /health): stay silent.
      return UNSUPPORTED_HEALTH
    }
    if (!r.ok) {
      return { ...UNSUPPORTED_HEALTH, supported: true, ok: false }
    }
    const body = (await r.json().catch(() => null)) as Record<string, unknown> | null
    if (!body || typeof body !== 'object') {
      // A 200 that is not our JSON: assume it is not this endpoint and stay quiet.
      return UNSUPPORTED_HEALTH
    }
    return {
      supported: true,
      ok: asBool(body.ok, true),
      spaV2: asBool(body.spa_v2, true),
      spaSource: asString(body.spa_source),
      version: asString(body.version),
      appVersion: asString(body.app_version),
      pid: asNumber(body.pid),
      uptimeSec: asNumber(body.uptime_sec),
    }
  } catch {
    return { ...UNSUPPORTED_HEALTH, supported: true, ok: false }
  } finally {
    if (timer !== undefined) clearTimeout(timer)
  }
}
