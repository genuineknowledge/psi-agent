export type SseChunk =
  | { type: 'text'; text: string }
  | { type: 'reasoning'; text: string; kind?: string; tool_name?: string; tool_args?: string }
  // ``path`` is the field backend blob events actually carry (chatStream reads it), so the type needs it.
  | { type: 'blob'; name: string; data: string; path?: string }
  | { type: 'error'; error: string }
  | Record<string, unknown>

/** Gateway sends a `: keepalive` comment every 15s while a turn is running
 *  (``_SSE_KEEPALIVE_SEC``). 90s means six missed keepalives — long enough to
 *  survive slow tools, short enough that a dead connection does not leave the
 *  UI stuck in "busy" forever after a laptop sleep / Wi-Fi switch. */
export const DEFAULT_SSE_IDLE_TIMEOUT_MS = 90_000

export class SseIdleTimeoutError extends Error {
  readonly idleTimeoutMs: number
  constructor(idleTimeoutMs: number) {
    super(`SSE idle for ${idleTimeoutMs}ms`)
    this.name = 'SseIdleTimeoutError'
    this.idleTimeoutMs = idleTimeoutMs
  }
}

export type ReadSseOptions = {
  /** Per-read idle timeout. ``<= 0`` disables it (tests / callers that own timing). */
  idleTimeoutMs?: number
}

/** Parse Gateway chat SSE (same framing as spa v1 `useSSE.js`). */
export async function* readSSE(
  reader: ReadableStreamDefaultReader<Uint8Array>,
  opts: ReadSseOptions = {},
): AsyncGenerator<SseChunk> {
  const dec = new TextDecoder()
  const idleTimeoutMs = opts.idleTimeoutMs ?? DEFAULT_SSE_IDLE_TIMEOUT_MS
  let buf = ''

  while (true) {
    const { done, value } = await readWithIdleTimeout(reader, idleTimeoutMs)
    if (done) break
    buf += dec.decode(value, { stream: true })
    buf = buf.replace(/\r\n/g, '\n')

    let idx
    while ((idx = buf.indexOf('\n')) >= 0) {
      const line = buf.slice(0, idx).trim()
      buf = buf.slice(idx + 1)
      if (!line || !line.startsWith('data:')) continue
      const p = line.slice(5).trim()
      if (!p) continue
      // ``[DONE]`` ends the turn. Waiting for the TCP body to close leaves the
      // stop button up whenever the server keeps the socket after the marker
      // (keepalive, tail work). The next send then queues and never flushes.
      if (p === '[DONE]') return

      try {
        yield JSON.parse(p) as SseChunk
      } catch {
        if (!p.startsWith('{') && !p.startsWith('[')) {
          yield { type: 'text', text: p }
        }
      }
    }
  }
}

async function readWithIdleTimeout(
  reader: ReadableStreamDefaultReader<Uint8Array>,
  idleTimeoutMs: number,
): Promise<ReadableStreamReadResult<Uint8Array>> {
  if (idleTimeoutMs <= 0) return reader.read()

  let timer: ReturnType<typeof setTimeout> | undefined
  let timedOut = false
  const timeout = new Promise<never>((_, reject) => {
    timer = setTimeout(() => {
      timedOut = true
      reject(new SseIdleTimeoutError(idleTimeoutMs))
    }, idleTimeoutMs)
  })
  try {
    return await Promise.race([reader.read(), timeout])
  } catch (e) {
    if (timedOut) {
      // Stop the fetch body; otherwise the reader stays pending in the
      // background and the socket lingers until the browser reaps it.
      void reader.cancel().catch(() => {})
    }
    throw e
  } finally {
    if (timer !== undefined) clearTimeout(timer)
  }
}
