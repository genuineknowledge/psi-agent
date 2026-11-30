/**
 * Mid-session free-model quota exhaustion (cloud 402).
 *
 * The AI layer turns ``402 {"error":"free_quota_exceeded"}`` into a fixed
 * ``[Free Quota Exceeded]`` marker so the SPA can open a centered dialog and
 * replace the raw error bubble. A user-supplied API key can also return 402
 * for insufficient balance; that path keeps the generic upstream error.
 */

const MARKER = '[Free Quota Exceeded]'

/** True when the text carries the AI layer's fixed marker. */
export function isQuotaMarker(text: string): boolean {
  return text.includes(MARKER)
}

/** True for either the marker or a raw cloud error code (legacy text paths). */
export function looksLikeFreeQuotaExceeded(text: string): boolean {
  return isQuotaMarker(text) || text.includes('free_quota_exceeded')
}
