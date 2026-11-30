import { useCallback, useEffect, useState } from 'react'
import type { AuthIdentity, AuthStatus, AuthUser } from './api'
import { getAuthMe, getAuthStatus } from './api'

/**
 * Shared login state.
 *
 * The sidebar account area and the login panel must see the same state: with the panel holding its own
 * `useState` and the sidebar reading the local nickname from localStorage, the sidebar did not change
 * after login, while clicking it opened the account panel.
 *
 * Deliberately no module-level mutable global and no context provider: with two or three subscribers,
 * each holding a copy plus an event broadcast is enough, and App's component tree stays untouched.
 */

export type AuthAccount = {
  status: AuthStatus | null
  user: AuthUser | null
  identities: AuthIdentity[]
  loading: boolean
}

const EVENT = 'psi-auth-changed'

/** Broadcast after login, logout or binding, so every subscriber probes again. */
export function notifyAuthChanged(): void {
  window.dispatchEvent(new Event(EVENT))
}

export function useAuthAccount(): AuthAccount & { refresh: () => Promise<void> } {
  const [state, setState] = useState<AuthAccount>({
    status: null,
    user: null,
    identities: [],
    loading: true,
  })

  const refresh = useCallback(async () => {
    try {
      const status = await getAuthStatus()
      if (!status.available || !status.loggedIn) {
        setState({ status, user: null, identities: [], loading: false })
        return
      }
      const me = await getAuthMe().catch(() => null)
      setState({
        status,
        user: me?.user ?? null,
        identities: me?.identities ?? [],
        loading: false,
      })
    } catch {
      // A failed probe keeps status: a network blip must not drop a known identity.
      setState((s) => ({ ...s, loading: false }))
    }
  }, [])

  useEffect(() => {
    void refresh()
    const onChanged = () => void refresh()
    window.addEventListener(EVENT, onChanged)
    return () => window.removeEventListener(EVENT, onChanged)
  }, [refresh])

  return { ...state, refresh }
}
