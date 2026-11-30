import { useEffect, useRef, useState } from 'react'
import { Bot, LogIn, Settings2, UserCog } from 'lucide-react'
import type { AiInfo } from '../../services/api'
import { listAis } from '../../services/api'
import { useI18n } from '../../i18n'
import { readStoredAvatar, readStoredName, USER_PROFILE_EVENT } from '../../services/userProfile'
import { resolveAccountDisplayName } from '../../services/accountDisplayName'
import { dedupeAisForDisplay, readStoredAiId } from '../../services/bootstrapAi'
import { useAuthAccount } from '../../services/useAuthAccount'
import HubAdvancedPanel from './HubAdvancedPanel'
import HubAdvancedSettingsPanel from './HubAdvancedSettingsPanel'
import HubLoginPanel from './HubLoginPanel'
import HubModelsPanel from './HubModelsPanel'
import HubSettingsPanel from './HubSettingsPanel'
import './user-hub.css'

export type HubPanel = 'models' | 'login' | 'settings' | 'settingsAdvanced' | 'advanced' | null

type Props = {
  selectedAiId: string | null
  onSelectAi: (id: string | null) => void
  workspace?: string
  onChangeWorkspace?: () => void
  agent?: string
  onChangeAgent?: () => void
  /** Memory-area root (read-only in settings). */
  appdata?: string
  onToast?: (message: string) => void
  onAisChanged?: (ais: AiInfo[]) => void
  /** Open models panel on first mount (e.g. empty AI pool). */
  openModelsOnMount?: boolean
  /** Fired once after auto-opening models so the parent can clear the one-shot flag. */
  onModelsAutoOpened?: () => void
  /** External open-panel request (e.g. first-run guide jumps into model pool). */
  openPanelRequest?: { nonce: number; panel: HubPanel } | null
  /**
   * The login gate finished (only by a successful login: the hard gate has no "skip" exit). The parent then
   * lets the first-run guide through. Called only after the gate's own window; a login panel the user
   * opens later does not affect the first screen.
   */
  onLoginGateDone?: () => void
  /**
   * Hard gate in progress: the login panel is locked on top, cannot be closed or switched away, until login
   * succeeds. The parent sets it when auth is available and the user is logged out.
   */
  loginRequired?: boolean
  /**
   * The login state changed inside the login panel (currently only logout). The parent re-evaluates the gate:
   * after logout the user must be stopped again, or the login window gets a ✕ and closes on a backdrop click.
   */
  onLoginStateChanged?: () => void
}

/**
 * Sidebar account area: the avatar menu opens the account; model pool and settings have their own entries.
 * "My profile" is part of the account panel, deliberately not a separate entry.
 */
export default function UserHub({
  selectedAiId,
  onSelectAi,
  workspace,
  onChangeWorkspace,
  agent,
  onChangeAgent,
  appdata,
  onToast,
  onAisChanged,
  openModelsOnMount = false,
  onModelsAutoOpened,
  openPanelRequest,
  onLoginGateDone,
  loginRequired = false,
  onLoginStateChanged,
}: Props) {
  const { t } = useI18n()
  // rootRef tells whether a click landed outside the avatar menu (account).
  const rootRef = useRef<HTMLDivElement | null>(null)
  const [menuOpen, setMenuOpen] = useState(false)
  const [panel, setPanel] = useState<HubPanel>(null)
  const [userName, setUserName] = useState(readStoredName)
  const [userAvatar, setUserAvatar] = useState(readStoredAvatar)
  const [aiCount, setAiCount] = useState(0)
  const [freeModelNoticeOpen, setFreeModelNoticeOpen] = useState(false)
  const auth = useAuthAccount()

  useEffect(() => {
    const sync = () => {
      setUserName(readStoredName())
      setUserAvatar(readStoredAvatar())
    }
    window.addEventListener(USER_PROFILE_EVENT, sync)
    window.addEventListener('storage', sync)
    return () => {
      window.removeEventListener(USER_PROFILE_EVENT, sync)
      window.removeEventListener('storage', sync)
    }
  }, [])

  useEffect(() => {
    if (!openModelsOnMount) return
    setPanel('models')
    onModelsAutoOpened?.()
  }, [openModelsOnMount, onModelsAutoOpened])

  /* Whether this login window was opened by the gate. The parent's onLoginGateDone fires once, when that
   * window closes; a login panel the user opens and closes later must not replay the first-run decision. */
  const loginFromGateRef = useRef(false)
  useEffect(() => {
    if (!openPanelRequest) return
    if (openPanelRequest.panel === 'login') loginFromGateRef.current = true
    setPanel(openPanelRequest.panel)
  }, [openPanelRequest])

  /**
   * Close the login panel and, if the gate opened it, tell the parent to let the user through.
   *
   * Under the hard gate only the successful-login path reaches this (✕ and backdrop are removed by blocking),
   * so loginRequired needs no check here; the parent rechecks the login state after the callback.
   */
  const closeLoginPanel = () => {
    setPanel(null)
    if (loginFromGateRef.current) {
      loginFromGateRef.current = false
      onLoginGateDone?.()
    }
  }

  useEffect(() => {
    void listAis()
      .then((list) => {
        const shown = dedupeAisForDisplay(list, selectedAiId ?? readStoredAiId())
        setAiCount(shown.length)
      })
      .catch(() => {})
  }, [selectedAiId])

  useEffect(() => {
    const onDoc = (event: MouseEvent) => {
      if (!menuOpen) return
      const el = rootRef.current
      if (el && !el.contains(event.target as Node)) setMenuOpen(false)
    }
    document.addEventListener('mousedown', onDoc)
    return () => document.removeEventListener('mousedown', onDoc)
  }, [menuOpen])

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      if (freeModelNoticeOpen) return
      // Hard gate: Esc is not an exit, or one keypress would close the login window and the gate would be useless.
      if (loginRequired) return
      if (panel === 'settingsAdvanced') {
        setPanel('settings')
        return
      }
      if (panel === 'advanced') {
        setPanel('models')
        return
      }
      if (panel) {
        setPanel(null)
        return
      }
      if (menuOpen) setMenuOpen(false)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [freeModelNoticeOpen, panel, menuOpen, loginRequired])

  /* The cloud nickname wins; when the cloud puts the phone or email into displayName (a common default),
   * treat it as unset and fall back to the local gw-user-name, so the sidebar does not show the number. */
  const loggedIn = Boolean(auth.status?.available && auth.status?.loggedIn)
  const shownName = resolveAccountDisplayName({
    loggedIn,
    cloudName: auth.user?.displayName,
    identities: auth.identities,
    localName: userName,
    fallback: t('app.defaultUser'),
  })
  const initial = shownName.charAt(0).toUpperCase()
  const displayName = shownName || t('app.defaultUser')

  const openPanel = (next: HubPanel) => {
    setPanel(next)
    setMenuOpen(false)
  }

  return (
    <div className="user-hub" ref={rootRef}>
      <div className="user-hub-row">
        <button
          type="button"
          className="user-hub-trigger"
          aria-haspopup="menu"
          aria-expanded={menuOpen}
          title={`${displayName} — ${t('app.account')}`}
          onClick={() => setMenuOpen((v) => !v)}
        >
          <span className="account-avatar user-hub-avatar">
            {userAvatar ? <img src={userAvatar} alt="" /> : initial || 'U'}
          </span>
          <span className="user-hub-meta">
            <strong>{displayName}</strong>
            <span><i /> {t('app.agentOnline')}</span>
          </span>
        </button>

        <div className="user-hub-shortcuts" role="toolbar" aria-label={t('app.ariaModelsAndSettings')}>
          <button
            type="button"
            className={`user-hub-shortcut${panel === 'models' || panel === 'advanced' ? ' active' : ''}`}
            title={t('app.models')}
            aria-label={`${t('app.models')}${aiCount > 0 ? ` · ${aiCount}` : ''}`}
            onClick={() => openPanel('models')}
          >
            <Bot size={16} />
          </button>
          <button
            type="button"
            className={`user-hub-shortcut${panel === 'settings' || panel === 'settingsAdvanced' ? ' active' : ''}`}
            title={t('app.settings')}
            aria-label={t('app.settings')}
            onClick={() => openPanel('settings')}
          >
            <Settings2 size={16} />
          </button>
        </div>
      </div>

      {menuOpen && (
        <div className="user-hub-menu" role="menu">
          {/* Logged in, this item becomes "account": still saying "log in" suggests the login failed, while
              clicking it opens the account panel, so the entry and its destination disagree. */}
          <button type="button" role="menuitem" onClick={() => openPanel('login')}>
            {loggedIn ? <UserCog size={15} /> : <LogIn size={15} />}
            {loggedIn ? ` ${t('app.accountDevices')}` : ` ${t('app.login')}`}
          </button>
        </div>
      )}

      <HubModelsPanel
        show={panel === 'models'}
        onClose={() => setPanel(null)}
        selectedAiId={selectedAiId}
        onSelectAi={onSelectAi}
        onOpenAdvanced={() => setPanel('advanced')}
        onToast={onToast}
        onFreeModelNotice={() => setFreeModelNoticeOpen(true)}
        onAisChanged={(ais) => {
          setAiCount(dedupeAisForDisplay(ais, selectedAiId).length)
          onAisChanged?.(ais)
        }}
      />
      <HubLoginPanel
        /* Forced visible during the hard gate, regardless of panel: otherwise another sidebar entry (model pool,
           settings) would replace the login window and the gate would only stop the first click. */
        show={loginRequired || panel === 'login'}
        onClose={closeLoginPanel}
        onToast={onToast}
        mandatory={loginRequired}
        /* Logout happens inside the panel and the parent does not know; without passing it up the gate would exist only at cold start. */
        onLoginStateChanged={onLoginStateChanged}
      />
      <HubSettingsPanel
        show={panel === 'settings'}
        onClose={() => setPanel(null)}
        workspace={workspace}
        onChangeWorkspace={onChangeWorkspace}
        appdata={appdata}
        onOpenAdvancedSettings={() => setPanel('settingsAdvanced')}
      />
      <HubAdvancedSettingsPanel
        show={panel === 'settingsAdvanced'}
        onClose={() => setPanel(null)}
        onBackToSettings={() => setPanel('settings')}
        agent={agent}
        onChangeAgent={() => {
          setPanel(null)
          onChangeAgent?.()
        }}
      />
      <HubAdvancedPanel
        show={panel === 'advanced'}
        onClose={() => setPanel(null)}
        onBackToModels={() => setPanel('models')}
        onSelectAi={onSelectAi}
        onToast={onToast}
        onAisChanged={(ais) => {
          setAiCount(dedupeAisForDisplay(ais, selectedAiId).length)
          onAisChanged?.(ais)
        }}
      />

      {freeModelNoticeOpen && (
        <div className="hub-dialog-layer" role="dialog" aria-modal="true" aria-label={t('app.ariaFreeModelNotice')}>
          <div className="hub-dialog-backdrop hub-free-notice-backdrop" aria-hidden="true" />
          <div className="hub-dialog hub-free-notice-dialog">
            <div className="hub-dialog-body">
              <p className="hub-free-notice-title">{t('models.freeTitle')}</p>
              <p className="hub-free-notice-text">{t('models.freeBody')}</p>
            </div>
            <footer className="hub-dialog-actions">
              <button
                type="button"
                className="hub-btn primary"
                onClick={() => setFreeModelNoticeOpen(false)}
              >
                {t('app.freeModelGotIt')}
              </button>
            </footer>
          </div>
        </div>
      )}
    </div>
  )
}
