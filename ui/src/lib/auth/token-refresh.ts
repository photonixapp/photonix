import Cookies from 'js-cookie'
import { apolloClient } from '../apollo-client'
import { REFRESH_TOKEN } from './graphql'
import { setAccessToken, clearTokens, getTokenExpiry } from './auth-store'
import type { User } from './types'

const TOKEN_EXPIRY_PREEMPT = 2 * 60 * 1000  // Refresh 2 min before expiry
const DEFAULT_REFRESH_INTERVAL = 3 * 1000   // Initial refresh after login
const ERROR_REFRESH_INTERVAL = 15 * 1000    // Retry interval on error

let refreshTimeout: ReturnType<typeof setTimeout> | null = null
let onAuthFailure: (() => void) | null = null
let visibilityListenerActive = false
// Guards against a refresh that was in flight when the user logged out
// re-establishing the session with the rotated token.
let sessionActive = false
// While a password change is running, the stored refresh token is about to be
// revoked, so no refresh may start.
let refreshPaused = false
const refreshesInFlight = new Set<Promise<User | false>>()

export function setSessionActive(active: boolean): void {
  sessionActive = active
}

export function setAuthFailureCallback(callback: () => void): void {
  onAuthFailure = callback
}

export function setRefreshTokenCookie(token: string): void {
  Cookies.set('refreshToken', token, {
    expires: 365,
    sameSite: 'strict',
    secure: window.location.protocol === 'https:',
  })
}

export function scheduleTokenRefresh(delayMs?: number): void {
  if (refreshPaused) return
  if (refreshTimeout) clearTimeout(refreshTimeout)
  const delay = delayMs ?? DEFAULT_REFRESH_INTERVAL
  refreshTimeout = setTimeout(performTokenRefresh, delay)
}

export function cancelTokenRefresh(): void {
  if (refreshTimeout) {
    clearTimeout(refreshTimeout)
    refreshTimeout = null
  }
}

/** Hold off refreshes for a password change. Waits for any already in flight,
 * whose response would otherwise overwrite or remove the replacement token.
 * Always follow with resumeTokenRefresh(). */
export async function pauseTokenRefresh(): Promise<void> {
  refreshPaused = true
  cancelTokenRefresh()
  await Promise.allSettled(refreshesInFlight)
}

/** Resume after pauseTokenRefresh(). Pass the replacement token if the server
 * issued one; otherwise the stored token stays in use. */
export async function resumeTokenRefresh(
  replacementToken?: string | null
): Promise<void> {
  refreshPaused = false
  // The user logged out in the meantime; don't re-create that session.
  if (!sessionActive) return

  if (replacementToken) {
    setRefreshTokenCookie(replacementToken)
    await performTokenRefresh()
  } else {
    scheduleTokenRefresh()
  }
}

function handleVisibilityChange(): void {
  if (refreshPaused) return
  if (document.visibilityState !== 'visible') return

  const refreshToken = Cookies.get('refreshToken')
  if (!refreshToken) return

  const expiry = getTokenExpiry()
  const now = Date.now() / 1000

  // If token is expired or will expire within the preempt window, refresh immediately
  if (!expiry || expiry - now < TOKEN_EXPIRY_PREEMPT / 1000) {
    performTokenRefresh()
  }
}

export function enableVisibilityRefresh(): void {
  if (visibilityListenerActive) return
  document.addEventListener('visibilitychange', handleVisibilityChange)
  visibilityListenerActive = true
}

export function disableVisibilityRefresh(): void {
  if (!visibilityListenerActive) return
  document.removeEventListener('visibilitychange', handleVisibilityChange)
  visibilityListenerActive = false
}

export function performTokenRefresh(): Promise<User | false> {
  const refresh = requestTokenRefresh().finally(() =>
    refreshesInFlight.delete(refresh)
  )
  refreshesInFlight.add(refresh)
  return refresh
}

async function requestTokenRefresh(): Promise<User | false> {
  const refreshTokenValue = Cookies.get('refreshToken')

  if (!refreshTokenValue) {
    onAuthFailure?.()
    return false
  }

  try {
    const result = await apolloClient.mutate({
      mutation: REFRESH_TOKEN,
      variables: { refreshToken: refreshTokenValue },
    })

    if (result.error) throw result.error

    if (result.data?.refreshToken) {
      // The user logged out while this refresh was in flight — don't store the
      // rotated token and re-create the session they just ended.
      if (!sessionActive) return false

      const { token, refreshToken: newRefreshToken, payload } = result.data.refreshToken

      setAccessToken(token, payload.exp)

      setRefreshTokenCookie(newRefreshToken)

      const nextRefreshDelay = payload.exp * 1000 - Date.now() - TOKEN_EXPIRY_PREEMPT
      scheduleTokenRefresh(Math.max(nextRefreshDelay, DEFAULT_REFRESH_INTERVAL))

      return { username: payload.username }
    }
  } catch (error) {
    const message = error instanceof Error ? error.message : ''

    if (
      message.includes('Refresh token is expired') ||
      message.includes('Invalid refresh token')
    ) {
      clearTokens()
      Cookies.remove('refreshToken')
      onAuthFailure?.()
      return false
    }

    scheduleTokenRefresh(ERROR_REFRESH_INTERVAL)
  }

  return false
}
