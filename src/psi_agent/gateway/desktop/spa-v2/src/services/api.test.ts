/**
 * @vitest-environment jsdom
 */
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  api,
  DEFAULT_API_TIMEOUT_MS,
  GatewayTimeoutError,
  gatewayOrigin,
  readWorkspaceFile,
  WorkspaceFileError,
} from './api'

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

describe('api', () => {
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('uses the page origin as the gateway base', () => {
    expect(gatewayOrigin()).toBe(window.location.origin)
  })

  it('the product default timeout is enabled', () => {
    // ``<= 0`` means "never abort"; a request that never settles leaves the UI
    // stuck on busy forever. Only explicit long-running calls may override it.
    expect(DEFAULT_API_TIMEOUT_MS).toBeGreaterThan(0)
  })

  it('parses a JSON response', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ ok: 1 })))
    await expect(api('GET', '/defaults')).resolves.toEqual({ ok: 1 })
  })

  it('surfaces the gateway error message', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ error: 'nope' }, 400)))
    await expect(api('GET', '/defaults')).rejects.toThrow('nope')
  })

  it('aborts a request that never settles', async () => {
    const fetchMock = vi.fn(
      (_url: RequestInfo | URL, init?: RequestInit) =>
        new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () =>
            reject(new DOMException('Aborted', 'AbortError')),
          )
        }),
    )
    vi.stubGlobal('fetch', fetchMock)
    await expect(api('GET', '/defaults', undefined, 10)).rejects.toBeInstanceOf(
      GatewayTimeoutError,
    )
  })

  describe('readWorkspaceFile', () => {
    it('returns the file payload on 200', async () => {
      vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ name: 'a.pdf', data: 'eA==', path: '/p/a.pdf' })))
      await expect(readWorkspaceFile('/p/a.pdf', 's1')).resolves.toEqual({
        name: 'a.pdf',
        data: 'eA==',
        path: '/p/a.pdf',
      })
    })

    it.each([
      [409, { error: 'changed', code: 'upload_changed' }, 'upload_changed'],
      [404, { error: 'gone', code: 'upload_missing' }, 'upload_missing'],
      [404, { error: 'Path not found' }, 'unknown'],
      [403, { error: 'nope' }, 'forbidden'],
      [500, { error: 'boom' }, 'unknown'],
    ] as const)('maps HTTP %i %j to code %s', async (status, body, code) => {
      vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(body, status)))
      const err = await readWorkspaceFile('/p/a.pdf', 's1').catch((e: unknown) => e)
      expect(err).toBeInstanceOf(WorkspaceFileError)
      expect((err as WorkspaceFileError).code).toBe(code)
      expect((err as WorkspaceFileError).status).toBe(status)
      expect((err as WorkspaceFileError).message).toBe(body.error)
    })

    it('does not turn a non-JSON error body into a crash', async () => {
      vi.stubGlobal('fetch', vi.fn(async () => new Response('<html>', { status: 502 })))
      const err = await readWorkspaceFile('/p/a.pdf', 's1').catch((e: unknown) => e)
      expect(err).toBeInstanceOf(WorkspaceFileError)
      expect((err as WorkspaceFileError).code).toBe('unknown')
      expect((err as WorkspaceFileError).status).toBe(502)
    })

    it('keeps the timeout error for a request that never settles', async () => {
      vi.stubGlobal(
        'fetch',
        vi.fn(
          (_url: RequestInfo | URL, init?: RequestInit) =>
            new Promise<Response>((_resolve, reject) => {
              init?.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
            }),
        ),
      )
      await expect(readWorkspaceFile('/p/a.pdf', 's1', '', 10)).rejects.toBeInstanceOf(GatewayTimeoutError)
    })
  })
})
