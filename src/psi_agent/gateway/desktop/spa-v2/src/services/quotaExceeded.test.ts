import { describe, expect, it } from 'vitest'
import { isQuotaMarker, looksLikeFreeQuotaExceeded } from './quotaExceeded'

describe('quotaExceeded', () => {
  it('detects the AI layer marker', () => {
    expect(isQuotaMarker('[Free Quota Exceeded] 免费模型额度已用完')).toBe(true)
    expect(looksLikeFreeQuotaExceeded('[Free Quota Exceeded] 免费模型额度已用完')).toBe(true)
  })

  it('detects the raw cloud error code on legacy text paths', () => {
    expect(looksLikeFreeQuotaExceeded('HTTP 402: free_quota_exceeded')).toBe(true)
    expect(isQuotaMarker('HTTP 402: free_quota_exceeded')).toBe(false)
  })

  it('leaves unrelated upstream errors alone', () => {
    expect(looksLikeFreeQuotaExceeded('[Upstream Error]: rate limit exceeded')).toBe(false)
    expect(looksLikeFreeQuotaExceeded('Your own API key has insufficient balance')).toBe(false)
    expect(looksLikeFreeQuotaExceeded('')).toBe(false)
  })
})
