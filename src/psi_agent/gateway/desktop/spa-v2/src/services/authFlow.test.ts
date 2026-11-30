import { describe, expect, it } from 'vitest'

import {
  AUTH_ERROR_CODES,
  attemptsExhausted,
  attemptsMessage,
  authErrorMessage,
  codeTtlMinutes,
  cooldownFrom,
  errorCodeOf,
  failScreenFor,
  fillOtp,
  groupPhone,
  isDailyCap,
  isNewUser,
  isOtpComplete,
  isTempTokenExpired,
  isValidEmail,
  isValidPhone,
  maskAccount,
  maskPhone,
  needsComplete,
  normalizeCode,
  normalizePhoneDigits,
  remainingOf,
  retryAfterOf,
  screenOf,
  validateAccount,
  type ScreenId,
  type ScreenState,
} from './authFlow'
import enUS from '../i18n/en-US.json'
import zhCN from '../i18n/zh-CN.json'
import zhTW from '../i18n/zh-TW.json'

const CATALOGS: Record<string, Record<string, string>> = { 'zh-CN': zhCN, 'zh-TW': zhTW, 'en-US': enUS }

describe('手机号校验与服务端同规则', () => {
  it('接受大陆号段', () => {
    expect(isValidPhone('13800000000')).toBe(true)
    expect(isValidPhone('19912345678')).toBe(true)
    expect(isValidPhone(' 13800000000 ')).toBe(true)
  })

  it('拒绝非大陆号段与长度不符', () => {
    expect(isValidPhone('12800000000')).toBe(false) // the second digit 2 is not in 3-9
    expect(isValidPhone('1380000000')).toBe(false) // 10 digits
    expect(isValidPhone('138000000000')).toBe(false) // 12 digits
    expect(isValidPhone('')).toBe(false)
    expect(isValidPhone('abcdefghijk')).toBe(false)
  })

  it('不自行去 +86 前缀：归一化是服务端的职责，前端只做格式提示', () => {
    // isValidPhone still requires an 11-digit national number; raw text with +86 must fail here.
    // Input normalization lives in normalizePhoneDigits, not slipped in here.
    expect(isValidPhone('+8613800000000')).toBe(false)
  })
})

describe('登录框手机号归一化（左侧已有 +86）', () => {
  it('剥掉 autofill / 粘贴带来的国家码后再截 11 位', () => {
    expect(normalizePhoneDigits('+8613800138000')).toBe('13800138000')
    expect(normalizePhoneDigits('+86 138 0013 8000')).toBe('13800138000')
    expect(normalizePhoneDigits('8613800138000')).toBe('13800138000')
    expect(normalizePhoneDigits('008613800138000')).toBe('13800138000')
  })

  it('已是国内号则原样保留', () => {
    expect(normalizePhoneDigits('13800138000')).toBe('13800138000')
    expect(normalizePhoneDigits('138 0013 8000')).toBe('13800138000')
  })

  it('先剥国家码再截断，避免 +86138… 被截成 86138…', () => {
    // The old replace+slice(0,11) gave 86138001380
    expect(normalizePhoneDigits('+8613800138000999')).toBe('13800138000')
  })
})

describe('邮箱校验', () => {
  it('接受常见写法', () => {
    expect(isValidEmail('u@example.com')).toBe(true)
    expect(isValidEmail('u.s+tag@example.com')).toBe(true)
  })

  it('拒绝缺域名/多个 @/空格/点号位置异常', () => {
    for (const bad of ['', 'u@', '@x.com', 'u@x', 'a@b@example.com', 'u x@example.com', 'u@.com', 'u@x.']) {
      expect(isValidEmail(bad)).toBe(false)
    }
  })
})

describe('发码前本地校验', () => {
  it('手机号通道给出手机号专属提示', () => {
    expect(validateAccount('phone', '123')).toBe('auth.error.invalidPhone')
    expect(validateAccount('phone', '13800000000')).toBeNull()
  })

  it('邮箱通道给出邮箱专属提示', () => {
    expect(validateAccount('email', 'nope')).toBe('auth.error.invalidEmail')
    expect(validateAccount('email', 'u@example.com')).toBeNull()
  })
})

describe('验证码输入归一化', () => {
  it('剔除非数字并截到 6 位', () => {
    expect(normalizeCode('12 34 56')).toBe('123456')
    expect(normalizeCode('1234567890')).toBe('123456')
    expect(normalizeCode('abc123')).toBe('123')
    expect(normalizeCode('')).toBe('')
  })
})

describe('错误码文案', () => {
  it('maps a known code to its catalog key', () => {
    expect(authErrorMessage(new Error('code_invalid'))).toEqual({ key: 'auth.error.code_invalid' })
    expect(authErrorMessage(new Error('rate_limited'))).toEqual({ key: 'auth.error.rate_limited' })
  })

  it('passes an unknown code through so the clue is not hidden', () => {
    expect(authErrorMessage(new Error('some_new_code'))).toEqual({ key: '', raw: 'some_new_code' })
  })

  it('falls back for an empty error', () => {
    expect(authErrorMessage(new Error(''))).toEqual({ key: 'auth.error.fallback' })
    expect(authErrorMessage(null)).toEqual({ key: 'auth.error.fallback' })
  })

  it('has a message for every listed code and helper key in every language', () => {
    const keys = [
      ...AUTH_ERROR_CODES.map((c) => `auth.error.${c}`),
      'auth.error.fallback',
      'auth.error.invalidPhone',
      'auth.error.invalidEmail',
      'auth.error.codeWrong',
      'auth.error.attemptsExhausted',
      'auth.error.attemptsLeft',
    ]
    for (const [lang, catalog] of Object.entries(CATALOGS)) {
      for (const key of keys) expect(catalog[key], `${lang} is missing ${key}`).toBeTruthy()
    }
  })

  // These codes are the constants the cloud actually emits, plus FastAPI's validation-failure
  // invalid_request, not codes from the contract document: the document may list codes the server
  // never sends (such as invalid_code / code_expired), and tests written from it only check a consistent fiction.
  it('云端实际发出的每个错误码都有文案（漏一个用户就会看到英文码）', () => {
    for (const code of [
      'code_invalid',
      'rate_limited',
      'unauthorized',
      'forbidden',
      'not_found',
      'conflict',
      'identity_taken',
      'last_identity',
      'invalid_input',
      'provider_failure',
      'invalid_request',
    ]) {
      expect(AUTH_ERROR_CODES as readonly string[], `missing ${code}`).toContain(code)
    }
  })
})

describe('倒计时以服务端 retryAfter 为准', () => {
  it('用服务端给的秒数', () => {
    expect(cooldownFrom(60)).toBe(60)
    expect(cooldownFrom(15)).toBe(15)
  })

  it('缺失或非法时回落 60 秒，不给 0（否则按钮立刻可再点、必被限频拒）', () => {
    expect(cooldownFrom(undefined)).toBe(60)
    expect(cooldownFrom(0)).toBe(60)
    expect(cooldownFrom(-5)).toBe(60)
    expect(cooldownFrom('60')).toBe(60)
  })
})

// The Gateway keeps tempToken in process and never sends it, so the new-user signal can only be registrationRequired.
// Deciding on tempToken would treat a new user as a failed login and send them back to the input screen.
describe('两段式注册判断', () => {
  it('registrationRequired 时需要走 complete', () => {
    expect(needsComplete({ registrationRequired: true })).toBe(true)
    expect(isNewUser({ registrationRequired: true, isNewUser: true })).toBe(true)
  })

  it('拿到 token 即老用户，不该再调 complete', () => {
    expect(needsComplete({ token: 'tok-1' })).toBe(false)
    expect(isNewUser({ token: 'tok-1' })).toBe(false)
  })

  it('token 与 registrationRequired 同时存在时按老用户处理（不重复建号）', () => {
    expect(needsComplete({ token: 'tok-1', registrationRequired: true })).toBe(false)
    expect(isNewUser({ token: 'tok-1', registrationRequired: true, isNewUser: true })).toBe(false)
  })

  /* Guards against: `tempToken` is no longer the new-user signal (the Gateway keeps the credential), and a
   * check still reading it would treat a new user as logged out and bounce them to input. Pins that the old field is dead. */
  it('残留的 tempToken 字段不再被当作新用户信号', () => {
    expect(needsComplete({ tempToken: 'tt-1' } as { token?: string })).toBe(false)
  })
})

describe('手机号显示：3-4-4 分组与中间四位打码', () => {
  it('按 3-4-4 分组（A1）', () => {
    expect(groupPhone('13800138000')).toBe('138 0013 8000')
    expect(groupPhone('138')).toBe('138')
    expect(groupPhone('1380')).toBe('138 0')
    expect(groupPhone('')).toBe('')
  })

  it('超出 11 位截断，非数字剔除', () => {
    expect(groupPhone('138001380009999')).toBe('138 0013 8000')
    expect(groupPhone('138-0013-8000')).toBe('138 0013 8000')
  })

  it('中间四位打码（A2）', () => {
    expect(maskPhone('13800138000')).toBe('+86 138****8000')
  })

  it('位数不足不打码：宁可原样显示，也不给一个看起来像完整号的假串', () => {
    expect(maskPhone('1380013')).toBe('1380013')
  })

  it('邮箱完整显示不打码 —— 用户要核对域名是否填错（B2）', () => {
    expect(maskAccount('email', ' User@Example.com ')).toBe('User@Example.com')
    expect(maskAccount('phone', '13800138000')).toBe('+86 138****8000')
  })
})

describe('验证码有效期文案随通道不同', () => {
  it('短信 5 分钟，邮箱 10 分钟', () => {
    expect(codeTtlMinutes('phone')).toBe(5)
    expect(codeTtlMinutes('email')).toBe(10)
  })
})

describe('OTP 6 格分填', () => {
  it('整段粘贴从头铺满，超出截断', () => {
    expect(fillOtp('', 0, '123456')).toBe('123456')
    expect(fillOtp('', 3, '123456')).toBe('123456') // pasting into the fourth cell still fills from the start
    expect(fillOtp('', 0, '1234567890')).toBe('123456')
  })

  it('单键输入只改当前格', () => {
    expect(fillOtp('123456', 0, '9')).toBe('923456')
    expect(fillOtp('123456', 5, '9')).toBe('123459')
  })

  it('在末尾之后的空格里打字等价于追加', () => {
    expect(fillOtp('12', 5, '9')).toBe('129')
    expect(fillOtp('', 4, '7')).toBe('7')
  })

  it('非数字输入被忽略，不清空已填', () => {
    expect(fillOtp('123', 3, 'a')).toBe('123')
    expect(fillOtp('123', 3, '')).toBe('123')
  })

  it('填满 6 位才算完整', () => {
    expect(isOtpComplete('123456')).toBe(true)
    expect(isOtpComplete('12345')).toBe(false)
    expect(isOtpComplete('12345a')).toBe(false)
  })
})

describe('错误码归屏', () => {
  it('限频类归 D2（带倒计时的黄条）', () => {
    expect(failScreenFor('rate_limited')).toBe('D2')
    expect(failScreenFor('FREQUENCY_FAIL')).toBe('D2')
    expect(failScreenFor('BUSINESS_LIMIT_CONTROL')).toBe('D2')
  })

  it('断网与登录态失效归 D3', () => {
    expect(failScreenFor('upstream_unreachable')).toBe('D3')
    expect(failScreenFor('unauthorized')).toBe('D3')
  })

  it('码错类归 D1，就地提示不跳屏（跳屏会丢用户已填内容）', () => {
    expect(failScreenFor('code_invalid')).toBe('D1')
    expect(failScreenFor('invalid_input')).toBe('D1')
    expect(failScreenFor('some_unknown_code')).toBe('D1')
  })

  it('当日上限单列：处置是「改用邮箱」而非「等一会儿」', () => {
    expect(isDailyCap('BUSINESS_LIMIT_CONTROL')).toBe(true)
    expect(isDailyCap('FREQUENCY_FAIL')).toBe(false)
    expect(isDailyCap('rate_limited')).toBe(false)
  })

  it('两个短信服务商错误码都有中文文案，否则用户看到英文码', () => {
    // The two must differ: one "too frequent" message would leave users at the daily limit waiting forever
    for (const catalog of Object.values(CATALOGS)) {
      expect(catalog['auth.error.FREQUENCY_FAIL']).toBeTruthy()
      expect(catalog['auth.error.FREQUENCY_FAIL']).not.toBe(catalog['auth.error.BUSINESS_LIMIT_CONTROL'])
    }
  })

  it('tempToken 过期可识别，用于退回 A1 而非停在 A3 死等', () => {
    expect(isTempTokenExpired('temp_token_invalid')).toBe(true)
    expect(isTempTokenExpired('code_invalid')).toBe(false)
  })
})

describe('从错误对象取限频字段', () => {
  it('AuthApiError 形状的 retryAfter / remaining 能取到', () => {
    const e = Object.assign(new Error('rate_limited'), { retryAfter: 48, remaining: 3 })
    expect(retryAfterOf(e)).toBe(48)
    expect(remainingOf(e)).toBe(3)
    expect(errorCodeOf(e)).toBe('rate_limited')
  })

  it('普通 Error 取不到，回落 undefined 而非 0', () => {
    // Falling back to 0 would make the countdown clickable at once, and the next click hits the limit again
    expect(retryAfterOf(new Error('x'))).toBeUndefined()
    expect(remainingOf(new Error('x'))).toBeUndefined()
    expect(retryAfterOf(null)).toBeUndefined()
    expect(remainingOf(undefined)).toBeUndefined()
  })

  it('remaining 为 0 要能取到（0 是有效值，不能被当成缺失）', () => {
    const e = Object.assign(new Error('code_invalid'), { remaining: 0 })
    expect(remainingOf(e)).toBe(0)
  })

  it('非正 retryAfter 视为缺失，交给 cooldownFrom 回落 60s', () => {
    expect(retryAfterOf(Object.assign(new Error('x'), { retryAfter: 0 }))).toBeUndefined()
    expect(retryAfterOf(Object.assign(new Error('x'), { retryAfter: -3 }))).toBeUndefined()
  })
})

describe('校验剩余次数文案', () => {
  it('给了次数就明示，让用户自己决定重发还是重试', () => {
    expect(attemptsMessage(3)).toEqual({ key: 'auth.error.attemptsLeft', vars: { count: 3 } })
    expect(attemptsMessage(1)).toEqual({ key: 'auth.error.attemptsLeft', vars: { count: 1 } })
  })

  it('次数耗尽转为要求重新获取', () => {
    expect(attemptsMessage(0)).toEqual({ key: 'auth.error.attemptsExhausted' })
    expect(attemptsExhausted(0)).toBe(true)
  })

  it('服务端没给次数就只说不正确，不猜数字', () => {
    // A wrong guess is worse than none: the user thinks there are 3 tries left and the next one locks them out
    expect(attemptsMessage(undefined)).toEqual({ key: 'auth.error.codeWrong' })
    expect(attemptsMessage('3')).toEqual({ key: 'auth.error.codeWrong' })
    expect(attemptsExhausted(undefined)).toBe(false)
  })
})

describe('登录流程 12 屏可达性', () => {
  // One row of states per screen. This table is the executable form of "can every screen be reached":
  // a missing screen, or two states on the same screen, fails here.
  const cases: [ScreenId, ScreenState][] = [
    ['A1', { step: 'input', channel: 'phone' }],
    ['A1b', { step: 'input', channel: 'phone', sending: true }],
    ['A2', { step: 'code', channel: 'phone' }],
    ['A3', { step: 'profile', channel: 'phone' }],
    ['B1', { step: 'input', channel: 'email' }],
    ['B2', { step: 'code', channel: 'email' }],
    ['C1', { step: 'account', channel: 'phone' }],
    ['C2', { step: 'devices', channel: 'phone' }],
    ['D1', { step: 'code', channel: 'phone', codeError: true }],
    ['D2', { step: 'input', channel: 'phone', rateLimited: true }],
    ['D3', { step: 'offline', channel: 'phone' }],
    ['D4', { step: 'finishing', channel: 'phone' }],
  ]

  it.each(cases)('%s 可达', (want, state) => {
    expect(screenOf(state)).toBe(want)
  })

  it('12 屏全部覆盖，无重复', () => {
    const ids = cases.map(([id]) => id)
    expect(new Set(ids).size).toBe(12)
  })

  it('失败态优先于正常态：限频要盖住 A1，码错要盖住 A2', () => {
    // Otherwise the user sees a normal-looking screen with a small error line, instead of the failure screen
    expect(screenOf({ step: 'input', channel: 'phone', rateLimited: true })).toBe('D2')
    expect(screenOf({ step: 'code', channel: 'email', codeError: true })).toBe('D1')
  })

  it('D1 不分通道：手机与邮箱的码错都落同一屏', () => {
    expect(screenOf({ step: 'code', channel: 'phone', codeError: true })).toBe('D1')
    expect(screenOf({ step: 'code', channel: 'email', codeError: true })).toBe('D1')
  })
})
