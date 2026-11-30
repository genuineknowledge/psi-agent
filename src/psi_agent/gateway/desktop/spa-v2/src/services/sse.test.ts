import { describe, expect, it } from 'vitest'
import { DEFAULT_SSE_IDLE_TIMEOUT_MS, readSSE, SseIdleTimeoutError } from './sse'

function readerFrom(text: string): ReadableStreamDefaultReader<Uint8Array> {
  return new ReadableStream({
    start(controller) {
      controller.enqueue(new TextEncoder().encode(text))
      // Body stays open on purpose: the turn marker must end the reader
      // without waiting for this close.
    },
  }).getReader()
}

function silentReader(): ReadableStreamDefaultReader<Uint8Array> {
  return new ReadableStream<Uint8Array>({
    start() {
      // Never enqueues and never closes: simulates a connection that died
      // without a FIN (laptop sleep / Wi-Fi switch / middlebox timeout).
    },
  }).getReader()
}

describe('readSSE', () => {
  it('the product default idle timeout is enabled', () => {
    // ``<= 0`` disables the timeout; only tests / callers that own timing may do
    // that. A regression to 0 would make a dead connection hang forever again.
    expect(DEFAULT_SSE_IDLE_TIMEOUT_MS).toBeGreaterThan(0)
  })

  // If the reader waited for the connection to close instead, a server that keeps the
  // socket open after the marker would leave the stop button lit, so a queued follow-up
  // never sends and a second Stop retracts an answer that had already finished.
  it('stops at [DONE] even if the body stays open', async () => {
    const body = [
      'data: {"type":"text","text":"done"}',
      '',
      'data: [DONE]',
      '',
      'data: {"type":"text","text":"late"}',
      '',
    ].join('\n')
    const chunks = []
    for await (const chunk of readSSE(readerFrom(body))) {
      chunks.push(chunk)
    }
    expect(chunks).toEqual([{ type: 'text', text: 'done' }])
  })

  it('rejects instead of hanging forever when the body goes silent', async () => {
    const collect = async () => {
      for await (const _chunk of readSSE(silentReader(), { idleTimeoutMs: 20 })) {
        // no frames
      }
    }
    await expect(collect()).rejects.toBeInstanceOf(SseIdleTimeoutError)
  })

  it('resets the idle timer when keepalive comments arrive', async () => {
    const encoder = new TextEncoder()
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        let sent = 0
        const id = setInterval(() => {
          sent += 1
          if (sent <= 3) {
            controller.enqueue(encoder.encode(': keepalive\n\n'))
            return
          }
          clearInterval(id)
          controller.enqueue(encoder.encode('data: [DONE]\n\n'))
        }, 15)
      },
    })
    const chunks = []
    for await (const chunk of readSSE(stream.getReader(), { idleTimeoutMs: 45 })) {
      chunks.push(chunk)
    }
    expect(chunks).toEqual([])
  })

  it('can disable the idle timeout explicitly', async () => {
    const body = 'data: {"type":"text","text":"ok"}\n\ndata: [DONE]\n\n'
    const chunks = []
    for await (const chunk of readSSE(readerFrom(body), { idleTimeoutMs: 0 })) {
      chunks.push(chunk)
    }
    expect(chunks).toEqual([{ type: 'text', text: 'ok' }])
  })
})
