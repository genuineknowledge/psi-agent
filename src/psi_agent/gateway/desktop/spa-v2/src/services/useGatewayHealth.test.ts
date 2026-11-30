/**
 * @vitest-environment jsdom
 */
import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useGatewayHealth } from './useGatewayHealth'

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

const HEALTHY = { ok: true, spa_v2: true, spa_source: 'stable', version: 'v1', pid: 1 }

async function flush(ms = 0) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms)
  })
}

describe('useGatewayHealth', () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('goes offline on failure and reconnects with a nonce', async () => {
    const fetchMock = vi.fn(async () => jsonResponse(HEALTHY))
    vi.stubGlobal('fetch', fetchMock)

    const { result } = renderHook(() => useGatewayHealth())
    await flush()
    expect(result.current.status).toBe('online')
    expect(result.current.reconnectNonce).toBe(0)

    fetchMock.mockRejectedValue(new TypeError('fetch failed'))
    await flush(30_000)
    expect(result.current.status).toBe('offline')

    fetchMock.mockResolvedValue(jsonResponse(HEALTHY))
    await flush(2_000)
    expect(result.current.status).toBe('online')
    expect(result.current.reconnectNonce).toBe(1)
  })

  it('reports degraded when the gateway answers but index.html is gone', async () => {
    const fetchMock = vi.fn(async () =>
      jsonResponse({ ...HEALTHY, spa_v2: false, spa_source: 'missing', version: '' }),
    )
    vi.stubGlobal('fetch', fetchMock)

    const { result } = renderHook(() => useGatewayHealth())
    await flush()
    expect(result.current.status).toBe('degraded')
    expect(result.current.reconnectNonce).toBe(0)
  })

  it('stays quiet but keeps probing against an old gateway without /health', async () => {
    const fetchMock = vi.fn(async () => new Response('', { status: 404 }))
    vi.stubGlobal('fetch', fetchMock)

    const { result } = renderHook(() => useGatewayHealth())
    await flush()
    // No banner for an endpoint this build cannot explain — and no false "online".
    expect(result.current.status).toBe('checking')
    const calls = fetchMock.mock.calls.length

    await flush(120_000)
    // Stopping outright would hide a real outage for the rest of the tab's life,
    // so the probe continues on the backoff schedule (capped at 30s).
    expect(fetchMock.mock.calls.length).toBeGreaterThan(calls)
    expect(result.current.status).toBe('checking')
  })
})
