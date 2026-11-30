/**
 * @vitest-environment jsdom
 */
import { describe, expect, it, vi } from 'vitest'
import { healthRetryDelay, probeGatewayHealth } from './health'

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

const HEALTHY = {
  ok: true,
  spa_v2: true,
  spa_source: 'stable',
  version: 'abc123',
  app_version: '1.0.22',
  pid: 4242,
  frozen: true,
  uptime_sec: 12.5,
}

describe('healthRetryDelay', () => {
  it('backs off then caps at the normal interval', () => {
    expect(healthRetryDelay(0)).toBe(2_000)
    expect(healthRetryDelay(1)).toBe(5_000)
    expect(healthRetryDelay(2)).toBe(10_000)
    expect(healthRetryDelay(3)).toBe(30_000)
    expect(healthRetryDelay(99)).toBe(30_000)
  })
})

describe('probeGatewayHealth', () => {
  it('parses a healthy gateway', async () => {
    const fetchImpl = vi.fn(async () => jsonResponse(HEALTHY)) as unknown as typeof fetch
    const health = await probeGatewayHealth(fetchImpl)
    expect(health).toMatchObject({
      supported: true,
      ok: true,
      spaV2: true,
      spaSource: 'stable',
      version: 'abc123',
      appVersion: '1.0.22',
      pid: 4242,
      uptimeSec: 12.5,
    })
  })

  it('reports a running gateway whose SPA assets vanished', async () => {
    const fetchImpl = vi.fn(async () =>
      jsonResponse({ ...HEALTHY, spa_v2: false, spa_source: 'missing', version: '' }),
    ) as unknown as typeof fetch
    const health = await probeGatewayHealth(fetchImpl)
    expect(health.ok).toBe(true)
    expect(health.spaV2).toBe(false)
    expect(health.spaSource).toBe('missing')
  })

  it('treats 404 as an old gateway and stops probing silently', async () => {
    const fetchImpl = vi.fn(async () => new Response('', { status: 404 })) as unknown as typeof fetch
    const health = await probeGatewayHealth(fetchImpl)
    expect(health).toMatchObject({ supported: false, ok: true, spaV2: true })
  })

  it('reports a 5xx as offline', async () => {
    const fetchImpl = vi.fn(async () => new Response('', { status: 503 })) as unknown as typeof fetch
    const health = await probeGatewayHealth(fetchImpl)
    expect(health).toMatchObject({ supported: true, ok: false })
  })

  it('reports a network failure as offline', async () => {
    const fetchImpl = vi.fn(async () => {
      throw new TypeError('fetch failed')
    }) as unknown as typeof fetch
    const health = await probeGatewayHealth(fetchImpl)
    expect(health).toMatchObject({ supported: true, ok: false })
  })

  it('times out a black-holed request', async () => {
    const fetchImpl = vi.fn(
      (_url: RequestInfo | URL, init?: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () =>
            reject(new DOMException('Aborted', 'AbortError')),
          )
        }),
    ) as unknown as typeof fetch
    const health = await probeGatewayHealth(fetchImpl, 10)
    expect(health).toMatchObject({ supported: true, ok: false })
  })
})
