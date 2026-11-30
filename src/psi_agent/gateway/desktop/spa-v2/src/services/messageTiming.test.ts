import { describe, expect, it } from 'vitest'
import { translate, type Language, type TranslateFn } from '../i18n'
import {
  formatDuration,
  formatMessageClock,
  formatThinkingDuration,
  thinkingHeaderWithDuration,
} from './messageTiming'

const CJK = /[\u4e00-\u9fff]/
const tFor =
  (language: Language): TranslateFn =>
  (key, vars) =>
    translate(language, key, vars)
const zh = tFor('zh-CN')
const tw = tFor('zh-TW')
const en = tFor('en-US')

describe('formatThinkingDuration', () => {
  it('formats seconds / minutes / hours', () => {
    expect(formatThinkingDuration(0, zh)).toBe('0秒')
    expect(formatThinkingDuration(4500, zh)).toBe('5秒')
    expect(formatThinkingDuration(65_000, zh)).toBe('1分5秒')
    expect(formatThinkingDuration(120_000, zh)).toBe('2分')
    expect(formatThinkingDuration(3_661_000, zh)).toBe('1小时1分')
    expect(formatThinkingDuration(3_600_000, zh)).toBe('1小时')
  })

  it('follows the UI language for 65 seconds', () => {
    expect(formatThinkingDuration(65_000, zh)).toBe('1分5秒')
    expect(formatThinkingDuration(65_000, en)).toBe('1m 5s')
    expect(formatThinkingDuration(65_000, tw)).toBe('1分5秒')
  })

  it('English output has no CJK for every branch', () => {
    for (const ms of [0, 4500, 65_000, 120_000, 3_661_000, 3_600_000]) {
      expect(formatThinkingDuration(ms, en)).not.toMatch(CJK)
    }
  })

  it('uses Traditional characters in zh-TW', () => {
    expect(formatThinkingDuration(3_661_000, tw)).toBe('1小時1分')
  })

  it('rejects non-finite', () => {
    expect(formatThinkingDuration(Number.NaN, zh)).toBe('')
    expect(formatThinkingDuration(-1, zh)).toBe('')
  })
})

describe('formatDuration', () => {
  it('is the same function as formatThinkingDuration', () => {
    expect(formatDuration).toBe(formatThinkingDuration)
    expect(formatDuration(65_000, en)).toBe('1m 5s')
  })
})

describe('formatMessageClock', () => {
  const now = new Date(2026, 8, 12, 15, 30, 0) // local Sep 12 15:30

  it('shows HH:mm for today', () => {
    const iso = new Date(2026, 8, 12, 15, 5, 0).toISOString()
    expect(formatMessageClock(iso, now, zh)).toBe('15:05')
    expect(formatMessageClock(iso, now, en)).toBe('15:05')
  })

  it('labels yesterday in the UI language', () => {
    const iso = new Date(2026, 8, 11, 9, 30, 0).toISOString()
    expect(formatMessageClock(iso, now, zh)).toBe('昨天 09:30')
    expect(formatMessageClock(iso, now, en)).toBe('Yesterday 09:30')
    expect(formatMessageClock(iso, now, tw)).toBe('昨天 09:30')
    expect(formatMessageClock(iso, now, en)).not.toMatch(CJK)
  })

  it('older dates in the same year follow the language', () => {
    const iso = new Date(2026, 7, 3, 9, 30, 0).toISOString()
    expect(formatMessageClock(iso, now, zh)).toBe('8月3日 09:30')
    expect(formatMessageClock(iso, now, en)).toBe('Aug 3 09:30')
    expect(formatMessageClock(iso, now, en)).not.toMatch(CJK)
  })

  it('older dates in another year have no CJK in English', () => {
    const iso = new Date(2025, 11, 31, 9, 30, 0).toISOString()
    expect(formatMessageClock(iso, now, zh)).toBe('2025/12/31 09:30')
    expect(formatMessageClock(iso, now, en)).not.toMatch(CJK)
  })

  it('returns empty for bad iso', () => {
    expect(formatMessageClock('not-a-date', now, zh)).toBe('')
  })
})

describe('thinkingHeaderWithDuration', () => {
  it('appends duration to base label', () => {
    expect(thinkingHeaderWithDuration('已思考', 12_000, zh)).toBe('已思考 · 12秒')
    expect(thinkingHeaderWithDuration('Thought', 12_000, en)).toBe('Thought · 12s')
    expect(thinkingHeaderWithDuration('已思考', undefined, zh)).toBe('已思考')
  })
})
