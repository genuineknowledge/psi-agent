import { useCallback, useEffect, useMemo, useState } from 'react'
import { Loader2, Mail, Monitor, Smartphone, Trash2 } from 'lucide-react'

import { notifyAuthChanged } from '../../services/useAuthAccount'
import { isIdentityLikeDisplayName, resolveAccountDisplayName } from '../../services/accountDisplayName'
import { readStoredAvatar, readStoredName, writeStoredProfile } from '../../services/userProfile'

import {
  authLogout,
  bindAuthIdentity,
  completeAuth,
  getAuthMe,
  getAuthStatus,
  listAuthDevices,
  revokeAuthDevice,
  sendAuthCode,
  unbindAuthIdentity,
  verifyAuthCode,
  type AuthDevice,
  type AuthIdentity,
  type AuthStatus,
  type AuthUser,
} from '../../services/api'
import {
  attemptsExhausted,
  codeTtlMinutes,
  cooldownFrom,
  errorCodeOf,
  failScreenFor,
  groupPhone,
  authErrorMessage,
  attemptsMessage,
  type AuthMessage,
  isCodeWrong,
  isDailyCap,
  isOtpComplete,
  isTempTokenExpired,
  maskAccount,
  needsComplete,
  normalizePhoneDigits,
  remainingOf,
  retryAfterOf,
  validateAccount,
  type Channel,
} from '../../services/authFlow'
import HubDialog from './HubDialog'
import HubOtpInput from './HubOtpInput'
import { useI18n } from '../../i18n'

type Props = {
  show: boolean
  onClose: () => void
  /** A notice after a successful login. No "login succeeded" screen; a toast reports it. */
  onToast?: (message: string) => void
  /**
   * Hard gate: login is required to use the product (the desktop default model is forwarded through the
   * cloud, so there is no usable key without it). When true there is no "skip" exit and no ✕, and neither
   * a backdrop click nor Esc closes it; the only exit is a successful login. It is false when the user
   * opens it from the sidebar (already logged in, or wanting to see the account).
   */
  mandatory?: boolean
  /**
   * The login state changed inside this panel (logout, or this device removed).
   *
   * The parent sets the hard gate from `/auth/status`, but logout happens inside this panel. Without telling
   * the parent, its `authGate` stays at the `passed` it saw at startup, so after logout the login window has
   * a ✕ and closes on a backdrop click: the gate would only exist at cold start.
   */
  onLoginStateChanged?: () => void
}

/**
 * input = enter account; code = verification code; complete = create account;
 * finishing = account creation (cannot be interrupted); done = logged in.
 */
type Stage = 'input' | 'code' | 'complete' | 'finishing' | 'done'

/**
 * Input and countdown per channel.
 *
 * Switching tabs must not clear what the other side has, and each channel keeps its own
 * countdown. One account + one cooldown cannot do that: switching to email would inherit the phone's
 * remaining seconds and show "resend (43s)" for an address that was never sent a code.
 */
type ChannelState = { account: string; cooldown: number }

const EMPTY_CHANNEL: ChannelState = { account: '', cooldown: 0 }

// public/ assets are served from the site root by Vite, not by the bundler
// Use BASE_URL: this SPA is mounted under `/spa-v2/`, so a hard-coded `/haitun-dolphin.png`
// would hit the site root and 404 into a broken icon.
const DOLPHIN = `${import.meta.env.BASE_URL}haitun-dolphin.png`

export default function HubLoginPanel({
  show,
  onClose,
  onToast,
  mandatory = false,
  onLoginStateChanged,
}: Props) {
  const { t } = useI18n();
  const [status, setStatus] = useState<AuthStatus | null>(null)
  const [channel, setChannel] = useState<Channel>('phone')
  // One copy per channel, so switching tabs clears neither
  const [phoneCh, setPhoneCh] = useState<ChannelState>(EMPTY_CHANNEL)
  const [emailCh, setEmailCh] = useState<ChannelState>(EMPTY_CHANNEL)
  const [code, setCode] = useState('')
  const [stage, setStage] = useState<Stage>('input')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('') // D1 inline error text
  const [fail, setFail] = useState<'' | 'D2' | 'D3'>('') // D2 rate-limited / D3 offline
  const [dailyCap, setDailyCap] = useState(false)
  const [displayName, setDisplayName] = useState('')
  const [me, setMe] = useState<{ user: AuthUser; identities: AuthIdentity[] } | null>(null)
  const [devices, setDevices] = useState<AuthDevice[]>([])
  const [manageDevices, setManageDevices] = useState(false)
  // Binding a second identity: when set, reuse the input and code screens and verify with bind
  const [bindMode, setBindMode] = useState<Channel | null>(null)

  // Input and countdown of the current channel. Write via patchChannel, read via these two derived values.
  const account = channel === 'phone' ? phoneCh.account : emailCh.account
  const cooldown = channel === 'phone' ? phoneCh.cooldown : emailCh.cooldown

  const patchChannel = useCallback(
    (which: Channel, patch: Partial<ChannelState>) => {
      const set = which === 'phone' ? setPhoneCh : setEmailCh
      set((s) => ({ ...s, ...patch }))
    },
    [],
  )

  const setAccount = useCallback(
    (v: string) => patchChannel(channel, { account: v }),
    [channel, patchChannel],
  )

  /* Countdown: both channels tick down together and each stops at 0. Seconds come from the server's
   * retryAfter. One interval instead of two timeouts, so switching tabs cannot stop the other one. */
  useEffect(() => {
    if (phoneCh.cooldown <= 0 && emailCh.cooldown <= 0) return
    const t = window.setInterval(() => {
      setPhoneCh((s) => (s.cooldown > 0 ? { ...s, cooldown: s.cooldown - 1 } : s))
      setEmailCh((s) => (s.cooldown > 0 ? { ...s, cooldown: s.cooldown - 1 } : s))
    }, 1000)
    return () => window.clearInterval(t)
  }, [phoneCh.cooldown, emailCh.cooldown])

  // The rate-limit banner goes away when the countdown reaches zero, leaving no expired warning
  useEffect(() => {
    if (cooldown === 0 && fail === 'D2') setFail('')
  }, [cooldown, fail])

  /**
   * Return whether the user is logged in now; the caller decides to stay on the account panel or close.
   *
   * With `enterAccount` false it only probes the login state: it does not switch to the account panel or
   * fetch me and the device list. Paths about to close must pass false: otherwise `setStage('done')`
   * renders C1 first and the window waits for two requests, flashing an empty account panel for over a
   * second, an extra screen the flow must not show. The skipped requests run the next time it opens.
   */
  const refresh = useCallback(async (enterAccount = true): Promise<boolean> => {
    try {
      const st = await getAuthStatus()
      setStatus(st)
      if (st.available && st.loggedIn) {
        // Broadcast first: the closing path relies on it to flip the sidebar account area to logged in,
        // and that path skips the me/devices fetches below.
        notifyAuthChanged()
        if (!enterAccount) return true
        setStage('done')
        const [info, devs] = await Promise.all([
          getAuthMe().catch(() => null),
          listAuthDevices().catch(() => ({ devices: [] as AuthDevice[] })),
        ])
        setMe(info)
        setDevices(Array.isArray(devs?.devices) ? devs.devices : [])
        if (info) {
          setDisplayName(
            resolveAccountDisplayName({
              loggedIn: true,
              cloudName: info.user?.displayName,
              identities: info.identities,
              localName: readStoredName(),
              fallback: '',
            }),
          )
        }
        return true
      }
      setStage('input')
      setMe(null)
      setDevices([])
      notifyAuthChanged()
      return false
    } catch (e) {
      // Deliberately leave status alone: it may hold the last successful probe, and clearing it would
      // lose known state after a network blip. D3 being checked before status === null is what lets
      // the error screen render (see the comment below).
      setFail('D3')
      setError(authErrorText(e))
      return false
    }
  }, [])

  // Probe again on every open: the user may have logged out elsewhere, or the cloud revoked this device
  useEffect(() => {
    if (show) void refresh()
  }, [show, refresh])

  const backToInput = () => {
    setCode('')
    setError('')
    setFail('')
    setStage('input')
  }

  /**
   * Finish a login or account creation: close back to the workbench with a toast.
   *
   * D4: after success the dialog closes and the sidebar account area updates in place, with no
   * "login succeeded" screen; staying on the account panel suggests there is another step. A logged-in user
   * opening the account from the sidebar does not come here; that path stays on C1.
   */
  const finishAndClose = (message: string) => {
    setCode('')
    setDisplayName('')
    onToast?.(message)
    onClose()
  }
  /**
   * Switch tabs. Both sides keep their input and countdown. Only the code and the error
   * state reset, because a code belongs to the channel it was sent on.
   */
  const switchChannel = (c: Channel) => {
    if (c === channel) return
    setChannel(c)
    backToInput()
  }

  const onSend = async () => {
    setError('')
    setFail('')
    const value = account.trim()
    const invalid = validateAccount(channel, value)
    if (invalid) {
      setError(t(invalid))
      return
    }
    setBusy(true)
    const sentOn = channel // the user may switch tabs mid-request; the countdown goes to the channel that sent
    try {
      const res = await sendAuthCode({ [sentOn]: value })
      setStage('code')
      setCode('')
      patchChannel(sentOn, { cooldown: cooldownFrom(res.retryAfter) })
    } catch (e) {
      const c = errorCodeOf(e)
      const screen = failScreenFor(c)
      if (screen === 'D2') {
        setFail('D2')
        setDailyCap(isDailyCap(c))
        // The server also gives retryAfter when rate-limited; fall back to 60s only when it is missing
        patchChannel(sentOn, { cooldown: cooldownFrom(retryAfterOf(e)) })
      } else if (screen === 'D3') {
        setFail('D3')
      } else {
        setError(authErrorText(e))
      }
    } finally {
      setBusy(false)
    }
  }

  const runVerify = useCallback(
    async (theCode: string) => {
      setError('')
      setBusy(true)
      try {
        const value = account.trim()
        if (bindMode) {
          // Binding a second identity: already logged in, verify with bind, no new session; back to the account panel
          await bindAuthIdentity({ code: theCode, [bindMode]: value })
          setBindMode(null)
          setAccount('')
          await refresh()
          return
        }
        const res = await verifyAuthCode({ code: theCode, [channel]: value })
        if (needsComplete(res)) {
          // A new user goes to A3 to create an account (only a nickname for now; empty means a server default).
          // The registration credential stays inside the api layer; the component never touches it.
          setStage('complete')
          setBusy(false)
          return
        }
        // An existing user logged in: close back to the workbench, not the account panel
        // Pass false: do not enter the account panel, or an empty C1 flashes before closing
        if (await refresh(false)) finishAndClose(t('auth.toastLoggedIn'))
      } catch (e) {
        const c = errorCodeOf(e)
        const screen = failScreenFor(c)
        if (screen === 'D3') {
          setFail('D3')
        } else if (screen === 'D2') {
          /* Verification is rate-limited too (too many checks for one number are refused). It needs its
           * own branch: falling into D1 would show "too many attempts" as "wrong code", and the user would
           * keep retrying and stay locked out longer. */
          setError(authErrorText(e))
          setCode('')
        } else {
          /* D1 inline error. Only a real wrong code says so and decrements the attempts: D1 is the fallback
           * screen, and 404/409/500 land here too. Showing "wrong code" for all of them blames a backend
           * failure on the user. Other
           * errors get their real text by code. */
          if (isCodeWrong(c)) {
            const remaining = remainingOf(e)
            setError(attemptsTextT(remaining))
            // Attempts used up: clear the digits; with the button disabled the user must request a new code
            if (attemptsExhausted(remaining)) setCode('')
          } else {
            setError(authErrorText(e))
          }
        }
      } finally {
        setBusy(false)
      }
    },
    [account, channel, bindMode, refresh, setAccount],
  )

  /* Auto-submit when all 6 digits are in, triggered by HubOtpInput's onComplete, which
   * remembers what it submitted so a re-render cannot send the same code twice. An effect on code would
   * re-run after an error (still 6 digits, busy changes) and send a duplicate request. */
  const onCodeChange = (next: string) => {
    if (error) setError('')
    setCode(next)
  }

  /** When `skipName` is true no nickname is sent ("set later") and the server gives a default. */
  const onComplete = async (skipName = false) => {
    setError('')
    // Enter D4: close button and backdrop clicks are disabled so creation cannot be left half-done
    setStage('finishing')
    // After 8s with no response go to D3 with a retry, instead of spinning forever
    const slow = window.setTimeout(() => {
      setFail('D3')
      setError(t('auth.error.completeTimeout'))
    }, 8000)
    try {
      // The registration credential stays inside the api layer; only the nickname is sent here.
      // "Start" with an empty input uses the placeholder (Haitun user), so an empty string does not
      // land in the cloud and default to the phone number shown in the sidebar.
      const placeholder = t('auth.nicknamePlaceholder').trim()
      const wanted = skipName ? '' : (displayName.trim() || placeholder)
      await completeAuth(wanted ? { displayName: wanted } : {})
      // Also write the local gw-user-name: if the cloud still returns the phone as displayName, the sidebar falls back to it.
      if (wanted && !isIdentityLikeDisplayName(wanted)) {
        writeStoredProfile(wanted, readStoredAvatar())
      }
      // Account created: close back to the workbench too, sidebar updates in place
      // Pass false as above: D4's spinner goes straight to closing, with no empty account panel in between
      if (await refresh(false)) finishAndClose(t('auth.toastAccountCreated'))
    } catch (e) {
      if (isTempTokenExpired(errorCodeOf(e))) {
        // tempToken expired (10 minutes): back to A1, saying a new code is needed
        setStage('input')
        setCode('')
        setError(t('auth.error.tempTokenExpired'))
      } else if (failScreenFor(errorCodeOf(e)) === 'D3') {
        setFail('D3')
        setError(authErrorText(e))
      } else {
        // Other errors go back to A3 with the nickname kept, so the user can adjust and retry
        setStage('complete')
        setError(authErrorText(e))
      }
    } finally {
      window.clearTimeout(slow)
    }
  }

  const onLogout = async () => {
    setBusy(true)
    setError('')
    try {
      await authLogout()
      setPhoneCh(EMPTY_CHANNEL)
      setEmailCh(EMPTY_CHANNEL)
      setManageDevices(false)
      setBindMode(null)
      setDisplayName('')
      backToInput()
      await refresh()
      /* Tell the parent to re-evaluate the gate: after logout the user must be stopped at the login window
         again. After refresh() so this panel is back on the input screen first; the parent then sets
         mandatory, and the user sees an input screen that cannot be closed, not a flash of the account panel. */
      onLoginStateChanged?.()
    } catch (e) {
      setError(authErrorText(e))
    } finally {
      setBusy(false)
    }
  }

  // "Bind a second identity" from the account panel: go to the input screen with the channel fixed to the one to bind
  const startBind = (which: Channel) => {
    setBindMode(which)
    setChannel(which)
    setAccount('')
    setCode('')
    setError('')
    setFail('')
    setStage('input')
  }

  const onRevoke = async (id: string) => {
    setBusy(true)
    setError('')
    try {
      await revokeAuthDevice(id)
      await refresh()
    } catch (e) {
      setError(authErrorText(e))
    } finally {
      setBusy(false)
    }
  }

  const onUnbind = async (provider: 'phone' | 'email') => {
    setBusy(true)
    setError('')
    try {
      await unbindAuthIdentity(provider)
      await refresh()
    } catch (e) {
      // The cloud refuses to unbind the last identity with 409; authErrorText gives readable text
      setError(authErrorText(e))
    } finally {
      setBusy(false)
    }
  }

  const phoneValid = useMemo(() => validateAccount('phone', account.trim()) === null, [account])
  const emailValid = useMemo(() => validateAccount('email', account.trim()) === null, [account])
  const canSend = channel === 'phone' ? phoneValid : emailValid

  const render = (m: AuthMessage): string => (m.key ? t(m.key, m.vars) : (m.raw ?? ''))
  const authErrorText = (err: unknown): string => render(authErrorMessage(err))
  const attemptsTextT = (remaining: unknown): string => render(attemptsMessage(remaining))

  // ---- Brand header (A1/B1; greyed in D3) ----
  const brand = (offline = false) => (
    <div className={`hub-login-brand${offline ? ' offline' : ''}`}>
      <div className="mark">{offline ? null : <img src={DOLPHIN} alt="HaiTun" />}</div>
      <h3>{offline ? t('auth.offlineTitle') : t('auth.welcome')}</h3>
      <p>
        {/* Under the hard gate, do not say "local features are unaffected": login is required, and offline
            the user really cannot get in. Such wording suggests the gate can be bypassed. */}
        {offline
          ? mandatory
            ? t('auth.offlineMandatory')
            : t('auth.offlineLocal')
          : channel === 'phone'
            ? t('auth.verifyPhone')
            : t('auth.verifyEmail')}
      </p>
    </div>
  )

  const tabs = (
    <div className="hub-login-tabs" role="tablist">
      <button role="tab" aria-selected={channel === 'phone'} onClick={() => switchChannel('phone')}>
        {t('auth.phoneTab')}
      </button>
      <button role="tab" aria-selected={channel === 'email'} onClick={() => switchChannel('email')}>
        {t('auth.emailTab')}
      </button>
    </div>
  )

  /* The login screen shows no agreement text (no required checkbox, no passive notice).
   * `public/terms.html` and `public/privacy.html` still ship, but the UI no longer links them; settings or an
   * about page would be a better home than the login path. */

  // ---- Screen A1/B1: enter account ----
  const renderInput = () => (
    <>
      {bindMode ? (
        <div className="hub-tip info">
          <span className="ico">ⓘ</span>
          <span>{bindMode === 'phone' ? t('auth.bindPhoneTip') : t('auth.bindEmailTip')}</span>
        </div>
      ) : (
        <>
          {brand()}
          {tabs}
        </>
      )}
      {fail === 'D2' ? (
        <div className="hub-tip warn">
          <span className="ico">⚠</span>
          <span>
            {dailyCap
              ? t('auth.dailyCap')
              : t('auth.cooldown', { seconds: cooldown })}
          </span>
        </div>
      ) : null}
      {channel === 'phone' ? (
        <div className="hub-field">
          <div className="hub-login-control">
            <span className="cc">+86</span>
            <input
              value={groupPhone(account)}
              onChange={(e) => setAccount(normalizePhoneDigits(e.target.value))}
              placeholder="138 0013 8000"
              inputMode="numeric"
              /* tel-national: tells the browser to fill a national number without +86 (the prefix is shown). */
              autoComplete="tel-national"
              disabled={busy}
              aria-label={t('auth.phoneAria')}
            />
            {account ? (
              <button type="button" className="clear" onClick={() => setAccount('')} aria-label={t('auth.clear')}>
                ✕
              </button>
            ) : null}
          </div>
        </div>
      ) : (
        <div className="hub-field">
          <div className="hub-login-control">
            <input
              value={account}
              onChange={(e) => setAccount(e.target.value)}
              placeholder="you@example.com"
              inputMode="email"
              autoComplete="email"
              disabled={busy}
              aria-label={t('auth.emailAria')}
            />
            {account ? (
              <button type="button" className="clear" onClick={() => setAccount('')} aria-label={t('auth.clear')}>
                ✕
              </button>
            ) : null}
          </div>
        </div>
      )}
      <button
        type="button"
        className="hub-btn primary block"
        onClick={() => void onSend()}
        disabled={busy || !canSend || cooldown > 0}
      >
        {busy ? <Loader2 size={15} className="hub-spin" /> : null}
        {cooldown > 0 ? t('auth.resendCooldown', { seconds: cooldown }) : busy ? t('auth.sending') : t('auth.getCode')}
      </button>
      {error ? <p className="hub-login-err"><span>⊘</span><span>{error}</span></p> : null}
      {/* No "skip" exit under the hard gate: login is required. */}
    </>
  )
  // ---- Screen A2/B2/D1: enter code ----
  const renderCode = () => (
    <>
      <p className="hub-login-sent-to">
        {t('auth.codeSentTo')} <b>{maskAccount(channel, account)}</b>
        <br />{t('auth.codeTtl', { minutes: codeTtlMinutes(channel) })}
      </p>
      <HubOtpInput
        value={code}
        onChange={onCodeChange}
        onComplete={(c) => void runVerify(c)}
        invalid={Boolean(error)}
        disabled={busy}
        autoFocus
      />
      {error ? (
        <p className="hub-login-err"><span>⊘</span><span>{error}</span></p>
      ) : null}
      {cooldown > 0 ? (
        <p className="hub-login-resend">{t('auth.resendCooldownShort', { seconds: cooldown })}</p>
      ) : (
        <button type="button" className="hub-login-resend" onClick={() => void onSend()} disabled={busy}>
          {t('auth.resendCode')}
        </button>
      )}
      <div style={{ marginTop: 16 }}>
        <button
          type="button"
          className="hub-btn primary block"
          onClick={() => void runVerify(code)}
          disabled={busy || !isOtpComplete(code)}
        >
          {busy ? <Loader2 size={15} className="hub-spin" /> : null} {t('auth.login')}
        </button>
      </div>
      <div className="hub-login-center">
        {channel === 'phone' ? (
          // A phone that receives no code needs a real way out: switch to the email channel
          <button type="button" className="hub-link" onClick={() => switchChannel('email')}>
            {t('auth.noCodeUseEmail')}
          </button>
        ) : (
          /* On the email side this is plain text, not a button: delivery is not monitored yet,
           * and a button would suggest clicking resends. */
          <p className="hub-login-resend">{t('auth.checkSpam')}</p>
        )}
      </div>
    </>
  )

  // ---- Screen A3: create account ----
  const renderComplete = () => (
    <>
      <div className="hub-tip ok">
        <span className="ico">✓</span>
        <span>{channel === 'phone' ? t('auth.verifiedPhoneCreate') : t('auth.verifiedEmailCreate')}</span>
      </div>
      <div className="hub-field">
        <span>{t('auth.nickname')}</span>
        <input
          value={displayName}
          onChange={(e) => setDisplayName(e.target.value)}
          placeholder={t('auth.nicknamePlaceholder')}
          disabled={busy}
          aria-label={t('auth.nickname')}
        />
      </div>
      <div className="hub-tip info">
        <span className="ico">ⓘ</span>
        <span>{t('auth.localDataNote')}</span>
      </div>
    </>
  )
  // ---- Screen C1: account panel ----
  const renderAccount = () => {
    if (!me) return null
    const ids = me.identities ?? []
    const name = resolveAccountDisplayName({
      loggedIn: true,
      cloudName: me.user?.displayName,
      identities: ids,
      localName: readStoredName(),
      fallback: t('auth.userFallback'),
    })
    const phone = ids.find((i) => i.provider === 'phone')
    const email = ids.find((i) => i.provider === 'email')
    // Keep at least one login method: unbinding is allowed only with two bound (the cloud refuses otherwise)
    const canUnbind = ids.length > 1
    const saveLocalNickname = () => {
      const next = displayName.trim()
      if (!next || isIdentityLikeDisplayName(next, ids)) {
        setError(t('auth.nicknameInvalid'))
        return
      }
      writeStoredProfile(next, readStoredAvatar())
      setError('')
      onToast?.(t('auth.nicknameSaved'))
    }
    return (
      <>
        <div className="hub-me">
          <div className="avatar">{name.slice(0, 1)}</div>
          <div>
            <h4>
              {name} <span className="hub-badge">{t('auth.loggedInBadge')}</span>
            </h4>
            <p>{phone ? maskAccount('phone', phone.identifier) : email?.identifier}</p>
          </div>
        </div>
        <div className="hub-field" style={{ marginTop: 12 }}>
          <span>{t('auth.nickname')}</span>
          <input
            value={displayName}
            onChange={(e) => setDisplayName(e.target.value)}
            placeholder={t('auth.nicknamePlaceholder')}
            disabled={busy}
            aria-label={t('auth.nickname')}
          />
        </div>
        <button
          type="button"
          className="hub-btn primary soft"
          style={{ marginTop: 8 }}
          onClick={saveLocalNickname}
          disabled={busy}
        >
          {t('auth.saveNickname')}
        </button>
        <div className="hub-sec-title">{t('auth.loginMethods')}</div>
        <div className="hub-rows">
          <div className="hub-row">
            <span className="ico2"><Smartphone size={15} /></span>
            <span className="txt">
              <b>{t('auth.phoneLabel')}</b>
              <span>{phone ? maskAccount('phone', phone.identifier) : t('auth.notBound')}</span>
            </span>
            {phone ? (
              canUnbind ? (
                <button type="button" className="hub-btn danger" onClick={() => void onUnbind('phone')} disabled={busy}>{t('auth.unbind')}</button>
              ) : (
                <span className="hub-badge">{t('auth.verified')}</span>
              )
            ) : (
              <button type="button" className="hub-btn primary soft" onClick={() => startBind('phone')}>{t('auth.bind')}</button>
            )}
          </div>
          <div className="hub-row">
            <span className="ico2"><Mail size={15} /></span>
            <span className="txt">
              <b>{t('auth.emailLabel')}</b>
              <span>{email ? email.identifier : t('auth.notBound')}</span>
            </span>
            {email ? (
              canUnbind ? (
                <button type="button" className="hub-btn danger" onClick={() => void onUnbind('email')} disabled={busy}>{t('auth.unbind')}</button>
              ) : (
                <span className="hub-badge">{t('auth.verified')}</span>
              )
            ) : (
              <button type="button" className="hub-btn primary soft" onClick={() => startBind('email')}>{t('auth.bind')}</button>
            )}
          </div>
        </div>
        <div className="hub-tip info" style={{ marginTop: 14 }}>
          <span className="ico">ⓘ</span>
          <span>{t('auth.localFilesNote')}</span>
        </div>
        {!status?.credentialEncrypted ? (
          <div className="hub-tip warn">
            <span className="ico">⚠</span>
            <span>{t('auth.keyringWarning')}</span>
          </div>
        ) : null}
        {error ? <p className="hub-login-err"><span>⊘</span><span>{error}</span></p> : null}
      </>
    )
  }

  // ---- Screen C2: logged-in devices ----
  const renderDevices = () => (
    <>
      <div className="hub-tip info">
        <span className="ico">ⓘ</span>
        <span>{t('auth.removeDeviceNote')}</span>
      </div>
      <div className="hub-rows">
        {devices.map((d) => (
          <div className={`hub-row${d.current ? ' cur' : ''}`} key={d.id}>
            <span className="ico2">
              {/* All three desktop platforms are computers, so no per-platform icon; the platform name is on the next line */}
              <Monitor size={15} />
            </span>
            <span className="txt">
              <b>
                {d.name || d.platform}
                {d.current ? <span className="hub-badge">{t('auth.thisDevice')}</span> : null}
              </b>
              <span>
                {t('auth.lastActive', { platform: d.platform, time: d.lastSeenAt || d.createdAt })}
              </span>
            </span>
            {d.current ? null : (
              <button
                type="button"
                className="hub-btn danger"
                onClick={() => void onRevoke(d.id)}
                disabled={busy}
                aria-label={t('auth.removeDeviceAria')}
              >
                <Trash2 size={14} /> {t('auth.remove')}
              </button>
            )}
          </div>
        ))}
      </div>
      {error ? <p className="hub-login-err"><span>⊘</span><span>{error}</span></p> : null}
    </>
  )

  // ---- Screen D3: offline / session invalid ----
  const renderOffline = () => (
    <>
      {brand(true)}
      <div className="hub-tip bad">
        <span className="ico">⊘</span>
        <span>
          {mandatory
            ? t('auth.offlineMandatoryBody')
            : t('auth.offlineBody')}
        </span>
      </div>
      <button type="button" className="hub-btn primary block" onClick={() => void refresh()} disabled={busy}>
        {busy ? <Loader2 size={15} className="hub-spin" /> : null} {t('auth.retry')}
      </button>
      {/* Offline does not pass the hard gate either: the default model's key comes from the cloud per login,
          and letting the user in would only fail the first chat with an unrelated upstream error. */}
      {mandatory ? null : (
        <div className="hub-login-center">
          <button type="button" className="hub-btn ghost" style={{ border: 0, background: 'none' }} onClick={onClose}>
            {t('auth.skipForNow')}
          </button>
        </div>
      )}
    </>
  )
  // ---- Title per screen ----
  let title = t('auth.titleLogin')
  if (bindMode) title = bindMode === 'phone' ? t('auth.titleBindPhone') : t('auth.titleBindEmail')
  else if (stage === 'complete') title = t('auth.titleComplete')
  else if (stage === 'code') title = t('auth.titleCode')
  else if (stage === 'finishing') title = t('auth.titleLogin')
  else if (stage === 'done') title = manageDevices ? t('auth.titleDevices') : t('auth.titleAccount')

  // ---- Footer actions per screen ----
  let actions: React.ReactNode = null
  if (stage === 'complete') {
    actions = (
      <>
        {/* "Set later" sends no nickname and the server picks a default; "Start" sends what was typed.
            If both sent the input, "set later" would store text the user typed and then declined. */}
        <button type="button" className="hub-btn ghost" onClick={() => void onComplete(true)} disabled={busy}>
          {t('auth.setupLater')}
        </button>
        <button type="button" className="hub-btn primary" onClick={() => void onComplete()} disabled={busy}>
          {t('auth.startUsing')}
        </button>
      </>
    )
  } else if (stage === 'done' && !manageDevices && me) {
    actions = (
      <>
        <button type="button" className="hub-btn ghost" style={{ border: 0, background: 'none' }} onClick={() => setManageDevices(true)}>
          {t('auth.manageDevices', { count: devices.length })}
        </button>
        <span style={{ flex: 1 }} />
        <button type="button" className="hub-btn danger" onClick={() => void onLogout()} disabled={busy}>
          {t('auth.logout')}
        </button>
      </>
    )
  } else if (stage === 'done' && manageDevices) {
    actions = (
      <button type="button" className="hub-btn ghost" onClick={() => setManageDevices(false)}>
        {t('auth.back')}
      </button>
    )
  }

  // ---- body selection ----
  //
  // D3 must come before status === null. When refresh() fails it only calls setFail('D3')
  // and leaves status null; checking null first would show "checking login state…" forever,
  // and renderOffline()'s "retry" and "continue without login" exits would never be reachable,
  // so the user would see neither the cause nor a way out.
  let body: React.ReactNode
  if (fail === 'D3') {
    body = renderOffline()
  } else if (status === null) {
    body = (
      <div className="hub-login-loading">
        <div className="ring" />
        <p>{t('auth.checkingStatus')}</p>
      </div>
    )
  } else if (!status.available) {
    // /auth/status unreachable: the auth address is explicitly off, or the gateway predates login.
    // Explain local mode instead of showing a login form that cannot work.
    body = (
      <>
        <p className="hub-login-body">
          {t('auth.localModePrefix')}<strong>{t('auth.localMode')}</strong>{t('auth.localModeSuffix')}
        </p>
        <p className="hub-login-hint">
          {t('auth.localModeHint')}
        </p>
      </>
    )
  } else if (stage === 'done') {
    body = manageDevices ? renderDevices() : renderAccount()
  } else if (stage === 'finishing') {
    // Screen D4: account creation finishing, cannot be interrupted
    body = (
      <div className="hub-login-loading">
        <div className="ring" />
        <p>{t('auth.preparingAccount')}</p>
      </div>
    )
  } else if (stage === 'complete') {
    body = renderComplete()
  } else if (stage === 'code') {
    body = renderCode()
  } else {
    body = renderInput()
  }

  // In bind mode, back cancels binding and returns to the account panel; otherwise code screen to input, devices to account
  const cancelBind = () => {
    setBindMode(null)
    setAccount('')
    setCode('')
    setError('')
    setStage('done')
  }
  /* The back arrow is in the dialog title bar (left of the title), not in the body.
   * No back during D4, for the same reason as the close button: creation cannot be abandoned midway. */
  const onBack =
    stage === 'finishing'
      ? undefined
      : bindMode
        ? cancelBind
        : stage === 'code'
          ? backToInput
          : manageDevices
            ? () => setManageDevices(false)
            : undefined

  return (
    <HubDialog
      show={show}
      title={title}
      width={400}
      onClose={onClose}
      actions={actions}
      onBack={onBack}
      /* Neither the hard gate nor D4 can be interrupted: hide ✕ and ignore backdrop clicks. */
      blocking={stage === 'finishing' || mandatory}
    >
      {body}
    </HubDialog>
  )
}


