/**
 * Format Session display timing for spa-v2 bubbles and the thinking label.
 * ``created_at`` is ISO-8601 UTC from JSONL; ``thinking_ms`` is whole-turn wall ms.
 */

import type { TranslateFn } from '../i18n'

export function formatThinkingDuration(ms: number, t: TranslateFn): string {
  if (!Number.isFinite(ms) || ms < 0) return ''
  const totalSec = Math.max(0, Math.round(ms / 1000))
  if (totalSec < 60) return t('time.seconds', { n: totalSec })
  const minutes = Math.floor(totalSec / 60)
  const seconds = totalSec % 60
  if (minutes < 60) {
    return seconds > 0
      ? t('time.minutesSeconds', { m: minutes, s: seconds })
      : t('time.minutes', { m: minutes })
  }
  const hours = Math.floor(minutes / 60)
  const remMin = minutes % 60
  return remMin > 0
    ? t('time.hoursMinutes', { h: hours, m: remMin })
    : t('time.hours', { h: hours })
}

/** Alias; same function as ``formatThinkingDuration``. */
export const formatDuration = formatThinkingDuration

/** Local wall-clock label for a message (today → HH:mm; older → short date). */
export function formatMessageClock(
  iso: string,
  now: Date,
  t: TranslateFn,
): string {
  const parsed = Date.parse(iso)
  if (!Number.isFinite(parsed)) return ''
  const then = new Date(parsed)
  const pad = (n: number) => String(n).padStart(2, '0')
  const hm = `${pad(then.getHours())}:${pad(then.getMinutes())}`

  const startOfDay = (d: Date) =>
    new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()
  const dayDiff = Math.round((startOfDay(now) - startOfDay(then)) / 86_400_000)

  if (dayDiff === 0) return hm
  if (dayDiff === 1) return `${t('time.yesterday')} ${hm}`
  if (then.getFullYear() === now.getFullYear()) {
    const month = then.getMonth() + 1
    const day = then.getDate()
    const monthName = t(`time.monthShort.${month}`)
    return `${t('time.monthDay', { month, day, monthName })} ${hm}`
  }
  const date = t('time.fullDate', {
    year: then.getFullYear(),
    month: then.getMonth() + 1,
    day: then.getDate(),
  })
  return `${date} ${hm}`
}

export function thinkingHeaderWithDuration(
  baseLabel: string,
  thinkingMs: number | undefined,
  t: TranslateFn,
): string {
  if (typeof thinkingMs !== 'number' || thinkingMs < 0) return baseLabel
  const duration = formatThinkingDuration(thinkingMs, t)
  return duration ? `${baseLabel} · ${duration}` : baseLabel
}
