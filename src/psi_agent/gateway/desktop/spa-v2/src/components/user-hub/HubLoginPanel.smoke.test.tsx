/** Render smoke tests of the login panel: the component mounted for real, real interactions, assertions on screen text.
 *
 * authFlow.test.ts covers the pure logic (grouping, masking, screen mapping); this file checks that each
 * screen really renders and that buttons really reach the next screen. Only this layer fails when the
 * logic passes but the component wires a screen to the wrong branch.
 *
 * The backend is a fake (see the module mock below), so no server is needed.
 *
 * @vitest-environment jsdom
 */

import '@testing-library/jest-dom/vitest'

import { useState } from 'react'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  MOCK_CODE,
  SCENARIOS,
  reset as resetFake,
  seedLoggedIn,
  setCredentialEncrypted,
} from './__fixtures__/fakeAuthBackend'

/* A module stand-in replaces the eight auth endpoints with a fake backend.
 *
 * The stand-in exists only in the test process: no production file imports this fixture, so the bundler
 * never sees it and the fixed code cannot reach the build. */
vi.mock('../../services/api', async () => {
  const real = await vi.importActual<typeof import('../../services/api')>('../../services/api')
  const fake = await import('./__fixtures__/fakeAuthBackend')
  return {
    ...real,
    getAuthStatus: fake.status,
    sendAuthCode: fake.sendCode,
    verifyAuthCode: fake.verify,
    completeAuth: fake.complete,
    getAuthMe: fake.me,
    authLogout: fake.logout,
    listAuthDevices: fake.listDevices,
    revokeAuthDevice: fake.revokeDevice,
    bindAuthIdentity: fake.bind,
  }
})

// Import after vi.mock so the component gets the replaced api module
const { default: HubLoginPanel } = await import('./HubLoginPanel')

/** Clear the previous case's login state (the fake backend's state is module-level). */
beforeEach(() => {
  resetFake()
})

afterEach(cleanup)

const openPanel = () => render(<HubLoginPanel show onClose={() => {}} />)

/** Wait for A1 (the first mount probes /auth/status with a 180ms delay). */
const waitForA1 = () => screen.findByText('欢迎使用 HaiTun Agent')

const typePhone = (v: string) => {
  fireEvent.change(screen.getByLabelText('手机号'), { target: { value: v } })
}

/** Paste the 6-digit code into the first cell in one go. */
const fillCode = (code: string) => {
  fireEvent.change(screen.getByLabelText('验证码第 1 位'), { target: { value: code } })
}

describe('屏 A1：输入手机号', () => {
  it('渲染品牌头与双 Tab，登录屏上没有协议文字', async () => {
    openPanel()
    await waitForA1()
    expect(screen.getByRole('tab', { name: '手机号' })).toHaveAttribute('aria-selected', 'true')
    expect(screen.getByRole('tab', { name: '邮箱' })).toHaveAttribute('aria-selected', 'false')
    // The login screen has neither a required checkbox nor a passive notice.
    expect(screen.queryByLabelText('同意协议')).toBeNull()
    expect(screen.queryByText(/登录即表示同意/)).toBeNull()
    expect(screen.queryByRole('link', { name: '《软件许可及服务协议》' })).toBeNull()
    expect(screen.queryByRole('link', { name: '《隐私保护政策》' })).toBeNull()
  })

  it('号码格式非法时主按钮禁用，合法后亮起', async () => {
    openPanel()
    await waitForA1()
    const btn = screen.getByRole('button', { name: '获取验证码' })
    typePhone('138')
    expect(btn).toBeDisabled()
    typePhone('13800138000')
    expect(btn).not.toBeDisabled()
  })

  it('号码合法即可直接发码，没有协议勾选这道门', async () => {
    openPanel()
    await waitForA1()
    typePhone(SCENARIOS.existing)
    fireEvent.click(screen.getByRole('button', { name: '获取验证码' }))
    // With the checkbox gone, nothing may stop the user at A1
    expect(await screen.findByLabelText('验证码第 1 位')).toBeTruthy()
  })
})

describe('屏 B1：Tab 切到邮箱', () => {
  it('切 Tab 后换成邮箱输入框，文案随之改', async () => {
    openPanel()
    await waitForA1()
    fireEvent.click(screen.getByRole('tab', { name: '邮箱' }))
    expect(screen.getByLabelText('邮箱')).toBeTruthy()
    expect(screen.queryByLabelText('手机号')).toBeNull()
    expect(screen.getByText(/验证邮箱即可登录/)).toBeTruthy()
  })

  it('两侧输入互不清空', async () => {
    openPanel()
    await waitForA1()
    typePhone('13800138000')
    fireEvent.click(screen.getByRole('tab', { name: '邮箱' }))
    fireEvent.change(screen.getByLabelText('邮箱'), { target: { value: 'a@example.com' } })
    fireEvent.click(screen.getByRole('tab', { name: '手机号' }))
    // Back on the phone channel, the number typed earlier is still there
    expect(screen.getByLabelText('手机号')).toHaveValue('138 0013 8000')
    fireEvent.click(screen.getByRole('tab', { name: '邮箱' }))
    expect(screen.getByLabelText('邮箱')).toHaveValue('a@example.com')
  })
})

describe('屏 A2：验证码', () => {
  it('发码后进 A2，号码中间四位打码，有效期 5 分钟', async () => {
    openPanel()
    await waitForA1()
    typePhone(SCENARIOS.existing)
    fireEvent.click(screen.getByRole('button', { name: '获取验证码' }))
    expect(await screen.findByLabelText('验证码第 1 位')).toBeTruthy()
    expect(screen.getByText('+86 138****8000')).toBeTruthy()
    expect(screen.getByText(/请在 5 分钟内完成验证/)).toBeTruthy()
  })

  it('整段粘贴自动分填 6 格', async () => {
    openPanel()
    await waitForA1()
    typePhone(SCENARIOS.existing)
    fireEvent.click(screen.getByRole('button', { name: '获取验证码' }))
    await screen.findByLabelText('验证码第 1 位')
    fillCode('987654')
    for (let i = 0; i < 6; i += 1) {
      expect(screen.getByLabelText(`验证码第 ${i + 1} 位`)).toHaveValue('987654'[i])
    }
  })

  it('返回箭头在标题栏，回 A1 且保留已填号码', async () => {
    openPanel()
    await waitForA1()
    typePhone(SCENARIOS.existing)
    fireEvent.click(screen.getByRole('button', { name: '获取验证码' }))
    await screen.findByLabelText('验证码第 1 位')
    fireEvent.click(screen.getByLabelText('返回'))
    await waitForA1()
    expect(screen.getByLabelText('手机号')).toHaveValue('138 0013 8000')
  })
})

describe('屏 B2：邮箱验证码', () => {
  it('邮箱完整显示不打码，有效期 10 分钟，垃圾邮件提示不可点', async () => {
    openPanel()
    await waitForA1()
    fireEvent.click(screen.getByRole('tab', { name: '邮箱' }))
    fireEvent.change(screen.getByLabelText('邮箱'), {
      target: { value: SCENARIOS.existingEmail },
    })
    fireEvent.click(screen.getByRole('button', { name: '获取验证码' }))
    await screen.findByLabelText('验证码第 1 位')
    expect(screen.getByText(SCENARIOS.existingEmail)).toBeTruthy()
    expect(screen.getByText(/请在 10 分钟内完成验证/)).toBeTruthy()
    // Plain text: must not be a button
    const hint = screen.getByText('没收到？请检查垃圾邮件文件夹')
    expect(hint.tagName).not.toBe('BUTTON')
  })
})

describe('屏 A3 → D4：新用户建号后关窗回工作台', () => {
  it('新号验证通过进 A3，提交后关窗并 toast', async () => {
    const onClose = vi.fn()
    const onToast = vi.fn()
    render(<HubLoginPanel show onClose={onClose} onToast={onToast} />)
    await waitForA1()
    typePhone('13900001111') // not SCENARIOS.existing, so a new user
    fireEvent.click(screen.getByRole('button', { name: '获取验证码' }))
    await screen.findByLabelText('验证码第 1 位')
    fillCode(MOCK_CODE) // submits once full
    // A3
    expect(await screen.findByText(/为您创建新账号/)).toBeTruthy()
    fireEvent.change(screen.getByLabelText('昵称'), { target: { value: '测试用户' } })
    fireEvent.click(screen.getByRole('button', { name: '开始使用' }))
    // D4: account creation cannot be interrupted
    expect(await screen.findByText('正在为您准备账号…')).toBeTruthy()
    expect(screen.queryByLabelText('关闭')).toBeNull()
    /* Account created = dialog closes + one toast, never C1 (no "login succeeded" screen).
       Guards against refresh() rendering C1 before fetching me and devices, which flashes an empty account
       panel for over a second. timeout 4s: complete (700ms) + status (180ms) mock delays in series. */
    await waitFor(() => expect(onClose).toHaveBeenCalled(), { timeout: 4000 })
    expect(onToast).toHaveBeenCalledWith('账号已创建')
    expect(screen.queryByText(/退出登录不会删除任何本地数据/)).toBeNull()
  })
})

describe('屏 C1 → C2：设备管理', () => {
  /* Opening while logged in is C1's only real entry (from the sidebar, to see the account).
   *
   * Do not reach C1 by logging in inside the panel: a successful login closes back to the workbench.
   * This harness pins show to true with a no-op onClose, so the panel cannot close and C1
   * would render, testing the empty-panel flash instead. So this starts from a logged-in state. */
  const openAsLoggedIn = async () => {
    seedLoggedIn()
    openPanel()
    await screen.findByText('已登录')
  }

  it('已登录时开窗直接落在 C1', async () => {
    await openAsLoggedIn()
    expect(screen.getByText('海豚用户 8000')).toBeTruthy()
    expect(screen.getByText(/退出登录不会删除任何本地数据/)).toBeTruthy()
  })

  /* Guards against: after the code passes, the account and device panel shows briefly with only its frame
     and title, then closes. That happens if refresh() renders C1 with setStage('done') and waits for me and
     devices before closing. So the closing path only probes the login state and never enters C1. */
  it('老用户登录成功直接关窗，中途不渲染账户面板', async () => {
    const onClose = vi.fn()
    const onToast = vi.fn()
    render(<HubLoginPanel show onClose={onClose} onToast={onToast} />)
    await waitForA1()
    typePhone(SCENARIOS.existing)
    fireEvent.click(screen.getByRole('button', { name: '获取验证码' }))
    await screen.findByLabelText('验证码第 1 位')
    fillCode(MOCK_CODE)

    await waitFor(() => expect(onClose).toHaveBeenCalled(), { timeout: 4000 })
    expect(onToast).toHaveBeenCalledWith('已登录')
    // Neither of C1's markers may ever have appeared
    expect(screen.queryByText(/退出登录不会删除任何本地数据/)).toBeNull()
    expect(screen.queryByRole('button', { name: /管理登录设备/ })).toBeNull()
  })

  it('进 C2 列出 3 台设备，本机行无移除按钮', async () => {
    await openAsLoggedIn()
    fireEvent.click(screen.getByRole('button', { name: /管理登录设备/ }))
    expect(await screen.findByText(/移除设备后/)).toBeTruthy()
    expect(screen.getByText('本机')).toBeTruthy()
    // Only 2 of the 3 devices can be removed
    expect(screen.getAllByRole('button', { name: '移除设备' })).toHaveLength(2)
  })

  it('移除一台后列表少一行', async () => {
    await openAsLoggedIn()
    fireEvent.click(screen.getByRole('button', { name: /管理登录设备/ }))
    await screen.findByText(/移除设备后/)
    fireEvent.click(screen.getAllByRole('button', { name: '移除设备' })[0])
    await waitFor(() => {
      expect(screen.getAllByRole('button', { name: '移除设备' })).toHaveLength(1)
    })
  })
})

describe('屏 D1：验证码错误', () => {
  it('码错时 6 格整体转红并显示剩余次数', async () => {
    openPanel()
    await waitForA1()
    typePhone(SCENARIOS.existing)
    fireEvent.click(screen.getByRole('button', { name: '获取验证码' }))
    await screen.findByLabelText('验证码第 1 位')
    fillCode('000000')
    expect(await screen.findByText('验证码不正确，还可尝试 4 次')).toBeTruthy()
    expect(document.querySelector('.hub-otp.bad')).toBeTruthy()
  })
})

describe('屏 D2：发码被限频', () => {
  it('429 时显示黄条与按钮内倒计时，秒数取服务端 retryAfter', async () => {
    openPanel()
    await waitForA1()
    typePhone(SCENARIOS.rateLimited)
    fireEvent.click(screen.getByRole('button', { name: '获取验证码' }))
    expect(await screen.findByText(/发送过于频繁/)).toBeTruthy()
    // 48 comes from the mock's retryAfter, not a frontend default of 60
    expect(screen.getByRole('button', { name: /重新获取（48s）/ })).toBeDisabled()
  })

  it('当日上限换成另一套文案，指向邮箱兜底', async () => {
    openPanel()
    await waitForA1()
    typePhone(SCENARIOS.dailyCap)
    fireEvent.click(screen.getByRole('button', { name: '获取验证码' }))
    expect(await screen.findByText(/今日发送次数已达上限/)).toBeTruthy()
  })
})

describe('屏 D3：无法连接', () => {
  it('上游不可达时转 D3，给重试与「暂不登录」两个出口', async () => {
    openPanel()
    await waitForA1()
    typePhone(SCENARIOS.offline)
    fireEvent.click(screen.getByRole('button', { name: '获取验证码' }))
    expect(await screen.findByText('暂时无法连接')).toBeTruthy()
    expect(screen.getByText('登录需要联网，本机功能不受影响')).toBeTruthy()
    expect(screen.getByRole('button', { name: '重试' })).toBeTruthy()
    expect(screen.getByRole('button', { name: '暂不登录，继续使用' })).toBeTruthy()
  })

  // Regression: a failure on the very first probe must not spin forever.
  //
  // refresh()'s catch only calls setFail('D3') and leaves status null.
  // If body selection checked `status === null` before `fail === 'D3'`, the UI would stay on
  // "checking login state…" forever, and renderOffline()'s "retry" and
  // "continue without login" exits would be unreachable.
  // The case above fails on sending, after status was probed, so it cannot catch this ordering.
  it('初次探测 /auth/status 就抛错时，显示错误屏而不是一直 loading', async () => {
    const api = await import('../../services/api')
    const spy = vi.spyOn(api, 'getAuthStatus').mockRejectedValue(new Error('network down'))
    try {
      openPanel()
      // The exit buttons must appear; "checking login state…" would mean it is stuck loading
      expect(await screen.findByRole('button', { name: '重试' })).toBeTruthy()
      expect(screen.getByRole('button', { name: '暂不登录，继续使用' })).toBeTruthy()
      expect(screen.queryByText('正在检查登录状态…')).toBeNull()
    } finally {
      spy.mockRestore()
    }
  })
})

/* D4: after success the dialog closes back to the workbench and the sidebar account area updates
 * in place, with no "login succeeded" screen. Staying on the account panel (C1) suggests another step; C1 is
 * reached only by opening it from the sidebar while logged in. */
describe('登录成功的落点', () => {
  /** Controlled wrapper: `onClose` really sets `show` to false, as UserHub does.
   *  A fixed `show` with a mock onClose cannot test whether it closed: the component is never removed. */
  const Controlled = ({ onToast }: { onToast: (m: string) => void }) => {
    const [open, setOpen] = useState(true)
    return <HubLoginPanel show={open} onClose={() => setOpen(false)} onToast={onToast} />
  }

  it('老用户验码成功后关窗并 toast，不停在账户面板', async () => {
    const onToast = vi.fn()
    render(<Controlled onToast={onToast} />)
    await waitForA1()
    typePhone(SCENARIOS.existing)
    fireEvent.click(screen.getByRole('button', { name: '获取验证码' }))
    await screen.findByLabelText('验证码第 1 位')
    fillCode(MOCK_CODE)

    await waitFor(() => expect(onToast).toHaveBeenCalledWith('已登录'))
    // The account panel's distinctive content must not stay on screen
    await waitFor(() => expect(screen.queryByText('登录方式')).toBeNull())
    expect(screen.queryByRole('button', { name: '退出登录' })).toBeNull()
  })

  it('新用户建号成功后同样关窗', async () => {
    const onToast = vi.fn()
    render(<Controlled onToast={onToast} />)
    await waitForA1()
    typePhone('13900001234') // not registered, so account creation
    fireEvent.click(screen.getByRole('button', { name: '获取验证码' }))
    await screen.findByLabelText('验证码第 1 位')
    fillCode(MOCK_CODE)

    // A3 account creation screen
    const skip = await screen.findByRole('button', { name: '稍后设置' })
    fireEvent.click(skip)

    // The fake complete() sleeps 700ms plus two refresh requests, beyond waitFor's default 1s
    await waitFor(() => expect(onToast).toHaveBeenCalledWith('账号已创建'), { timeout: 5000 })
    await waitFor(() => expect(screen.queryByText('登录方式')).toBeNull())
  })
})

/* There is no describe for agreement links: the login screen shows no agreement text or links.
   `public/terms.html` and `public/privacy.html` still ship but have no entry in the UI; if they return in
   settings or an about page, the assertions belong in that component's tests. */

/* The first-screen hard gate: login is required, so there must be no exit at all.
 *
 * Why hard: the desktop free model's key comes from the cloud per login. Logged out, the AI process gets
 * an empty key and the first chat fails locally with an unrelated "No openai API key provided". Letting
 * the user in only moves the stop to the first chat.
 *
 * These cases check the gate really holds. There is no single exit button to remove: every way to close
 * must be absent, and ✕, backdrop click and Esc live in two places (HubDialog / UserHub), easy to miss. */
describe('硬门禁：不可跳过', () => {
  it('mandatory 时 A1 上没有「暂不登录，继续使用」', async () => {
    render(<HubLoginPanel show mandatory onClose={() => {}} />)
    await waitForA1()
    expect(screen.queryByRole('button', { name: '暂不登录，继续使用' })).toBeNull()
  })

  it('mandatory 时没有 ✕，点遮罩也不关窗', async () => {
    const onClose = vi.fn()
    render(<HubLoginPanel show mandatory onClose={onClose} />)
    await waitForA1()
    expect(screen.queryByRole('button', { name: '关闭' })).toBeNull()
    // The backdrop becomes an aria-hidden decoration: no clickable role, and it must not call onClose
    const backdrop = document.querySelector('.hub-dialog-backdrop')
    expect(backdrop?.getAttribute('aria-hidden')).toBe('true')
    if (backdrop) fireEvent.click(backdrop)
    expect(onClose).not.toHaveBeenCalled()
  })

  it('mandatory 时断网屏也不放行，只给重试', async () => {
    const api = await import('../../services/api')
    const spy = vi.spyOn(api, 'getAuthStatus').mockRejectedValue(new Error('network down'))
    try {
      render(<HubLoginPanel show mandatory onClose={() => {}} />)
      expect(await screen.findByRole('button', { name: '重试' })).toBeTruthy()
      expect(screen.queryByRole('button', { name: '暂不登录，继续使用' })).toBeNull()
      // It has to say why there is no way out, or it is a wall with no explanation
      expect(screen.getByText(/登录后才能使用/)).toBeTruthy()
      // Under the hard gate it must not say "local features are unaffected": the user really cannot get in
      expect(screen.queryByText('登录需要联网，本机功能不受影响')).toBeNull()
      expect(screen.getByText('登录需要联网，请检查网络后重试')).toBeTruthy()
    } finally {
      spy.mockRestore()
    }
  })

  it('非 mandatory（用户自己点开）时不显示该出口，但 ✕ 在', async () => {
    openPanel()
    await waitForA1()
    expect(screen.queryByRole('button', { name: '暂不登录，继续使用' })).toBeNull()
    // ✕ and a clickable backdrop are both present (both labelled "close")
    expect(screen.getAllByRole('button', { name: '关闭' })).toHaveLength(2)
  })
})

describe('登出后必须重新被拦住', () => {
  /* Guards a hole: the parent sets the hard gate from /auth/status, but logout happens inside this panel.
     Without notifying the parent, its authGate stays at the passed it saw at startup, and after logout the
     login window gets a ✕ and closes on a backdrop click: the gate exists only at cold start. */
  it('登出成功后回调父层，让它重判门禁', async () => {
    const onLoginStateChanged = vi.fn()
    // Start logged in: the login path closes back to the workbench and never stays on C1, so it cannot set this up
    seedLoggedIn()
    render(<HubLoginPanel show onClose={() => {}} onLoginStateChanged={onLoginStateChanged} />)
    await screen.findByText('已登录')

    expect(onLoginStateChanged).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: '退出登录' }))
    // The callback must come after the panel is back on the input screen, or setting mandatory flashes the account panel
    await waitFor(() => expect(onLoginStateChanged).toHaveBeenCalled())
    expect(await waitForA1()).toBeTruthy()
  })

  it('父层随后把 mandatory 置真时，✕ 与可点遮罩都消失', async () => {
    // Simulate the parent re-evaluating the gate: the same panel goes from non-mandatory to mandatory
    const { rerender } = render(<HubLoginPanel show onClose={() => {}} />)
    await waitForA1()
    expect(screen.getAllByRole('button', { name: '关闭' })).toHaveLength(2)

    rerender(<HubLoginPanel show mandatory onClose={() => {}} />)
    await waitForA1()
    expect(screen.queryByRole('button', { name: '关闭' })).toBeNull()
  })
})

/* The "protection status" text depends only on the gateway's reported credentialEncrypted.
 * tests/psi_agent/gateway/test_auth_store.py proves that value matches the disk; this proves the UI shows
 * it faithfully. Each side covers half. The warning text is i18n's auth.keyringWarning (zh-CN), shown only
 * on the logged-in account screen. */
describe('凭证保护状态文案', () => {
  const WARNING = /系统钥匙串不可用，本机凭证以明文保存/

  const openLoggedIn = async () => {
    seedLoggedIn()
    openPanel()
    await screen.findByText('已登录')
  }

  it('credentialEncrypted 为 false 时显示明文警告', async () => {
    setCredentialEncrypted(false)
    await openLoggedIn()
    expect(screen.getByText(WARNING)).toBeInTheDocument()
  })

  it('credentialEncrypted 为 true 时不显示警告', async () => {
    setCredentialEncrypted(true)
    await openLoggedIn()
    // Control: the account screen did render, so "no warning" is not because the screen never appeared
    expect(screen.getByText('海豚用户 8000')).toBeInTheDocument()
    expect(screen.queryByText(WARNING)).toBeNull()
  })
})
