import { useCallback, useEffect, useRef, useState } from 'react'
import { HEALTH_INTERVAL_MS, healthRetryDelay, probeGatewayHealth } from './health'

export type GatewayHealthStatus = 'checking' | 'online' | 'offline' | 'degraded'

export type GatewayHealthState = {
  /** ``degraded`` = gateway answers but cannot serve the UI (index vanished). */
  status: GatewayHealthStatus
  /** Bumped once per offline → online transition. Consumers resync on change. */
  reconnectNonce: number
  /** Force an immediate probe (e.g. an SSE read timed out). */
  probeNow: () => void
}

/**
 * Lightweight Gateway watchdog for the SPA.
 *
 * Without it the page notices a dead connection only when the user sends
 * something: an in-flight SSE read can stay pending forever, and a dropped
 * network leaves stale data on screen with no banner. The watchdog
 * polls a cheap ``/health`` while the tab is visible, backs off on failure,
 * probes immediately on tab wake / ``online``, and bumps ``reconnectNonce``
 * when the gateway comes back so the workspace can re-read sessions/history.
 *
 * A gateway without ``/health`` (404) is polled on the same backoff schedule but
 * never surfaces a banner — and never reports ``online`` either, so a real outage
 * on an old gateway is still visible through the SSE/API timeouts.
 */
export function useGatewayHealth(): GatewayHealthState {
  const [status, setStatus] = useState<GatewayHealthStatus>('checking')
  const [reconnectNonce, setReconnectNonce] = useState(0)
  const probeNowRef = useRef<() => void>(() => {})

  useEffect(() => {
    if (typeof document === 'undefined' || typeof window === 'undefined') return

    let cancelled = false
    let timer: ReturnType<typeof setTimeout> | null = null
    let inFlight = false
    let attempt = 0
    let previous: GatewayHealthStatus = 'checking'

    const clearTimer = () => {
      if (timer !== null) {
        clearTimeout(timer)
        timer = null
      }
    }

    function schedule(ms: number) {
      clearTimer()
      if (cancelled || document.visibilityState === 'hidden') return
      timer = setTimeout(() => {
        void check()
      }, ms)
    }

    async function check() {
      if (cancelled || inFlight) return
      inFlight = true
      try {
        const health = await probeGatewayHealth()
        if (cancelled) return
        if (!health.supported) {
          // Old gateway / another service: keep probing on the backoff schedule,
          // but stay silent — a banner would explain nothing this endpoint cannot.
          // Stopping entirely would hide a real outage for the rest of the tab's
          // life, so the probe continues (capped at the normal interval).
          schedule(healthRetryDelay(attempt))
          attempt += 1
          return
        }
        if (health.ok) {
          const next: GatewayHealthStatus = health.spaV2 ? 'online' : 'degraded'
          setStatus(next)
          if (previous === 'offline') setReconnectNonce((n) => n + 1)
          previous = next
          attempt = 0
          schedule(HEALTH_INTERVAL_MS)
        } else {
          setStatus('offline')
          previous = 'offline'
          schedule(healthRetryDelay(attempt))
          attempt += 1
        }
      } finally {
        inFlight = false
      }
    }

    const probeNow = () => {
      attempt = 0
      clearTimer()
      void check()
    }
    probeNowRef.current = probeNow

    const onVisibility = () => {
      if (document.visibilityState === 'visible') probeNow()
    }
    const onOnline = () => {
      if (document.visibilityState !== 'hidden') probeNow()
    }
    document.addEventListener('visibilitychange', onVisibility)
    window.addEventListener('online', onOnline)
    void check()

    return () => {
      cancelled = true
      clearTimer()
      document.removeEventListener('visibilitychange', onVisibility)
      window.removeEventListener('online', onOnline)
      probeNowRef.current = () => {}
    }
  }, [])

  const probeNow = useCallback(() => {
    probeNowRef.current()
  }, [])

  return { status, reconnectNonce, probeNow }
}
