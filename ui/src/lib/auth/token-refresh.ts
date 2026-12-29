import Cookies from 'js-cookie'
import { apolloClient } from '../apollo-client'
import { REFRESH_TOKEN } from './graphql'
import { setAccessToken, clearTokens, getTokenExpiry } from './auth-store'
import type { User } from './types'

const TOKEN_EXPIRY_PREEMPT = 2 * 60 * 1000  // Refresh 2 min before expiry
const DEFAULT_REFRESH_INTERVAL = 3 * 1000   // Initial refresh after login
const ERROR_REFRESH_INTERVAL = 15 * 1000    // Retry interval on error
const REFRESH_LOCK = 'photonix-token-refresh'
const LOCK_TIMEOUT = 10 * 1000              // Don't queue behind a hung tab for ever
const REPLACEMENT_WAIT = 3 * 1000           // For another tab to store its new token
const REPLACEMENT_POLL = 100
const RETRY_JITTER = 200                    // Spreads out tabs refused together
const MAX_ATTEMPTS = 10                     // One tab wins per round

let refreshTimeout: ReturnType<typeof setTimeout> | null = null
let onAuthFailure: (() => void) | null = null
let visibilityListenerActive = false
// Guards against a refresh that was in flight when the user logged out
// re-establishing the session with the rotated token.
let sessionActive = false
// While a password change is running, the stored refresh token is about to be
// revoked, so no refresh may start.
let refreshPaused = false
// Refresh tokens are single use, so callers share the refresh in progress.
let refreshInFlight: Promise<User | false> | null = null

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
  await Promise.allSettled([refreshInFlight])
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
  if (refreshPaused) return Promise.resolve(false)
  refreshInFlight ??= refreshWithRetries().finally(() => {
    refreshInFlight = null
  })
  return refreshInFlight
}

/** A refusal may only mean that another tab used the token first, so sign out
 * only if the cookie still holds the token that was sent. A token replaced
 * while the request was out is retried with its replacement. */
async function refreshWithRetries(): Promise<User | false> {
  for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt++) {
    const result = await withRefreshLock(requestTokenRefresh)
    if (result === false || 'username' in result) return result

    // Waited for outside the lock, so other tabs aren't held up
    await waitForReplacement(result.staleToken)

    const currentToken = Cookies.get('refreshToken')
    if (!currentToken || currentToken === result.staleToken) {
      clearTokens()
      Cookies.remove('refreshToken')
      onAuthFailure?.()
      return false
    }

    // Logged out, or a password change is about to replace the token
    if (!sessionActive || refreshPaused) return false

    await sleep(Math.random() * RETRY_JITTER)
  }

  scheduleTokenRefresh(ERROR_REFRESH_INTERVAL)
  return false
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

async function waitForReplacement(sentToken: string): Promise<void> {
  const deadline = Date.now() + REPLACEMENT_WAIT
  while (Cookies.get('refreshToken') === sentToken && Date.now() < deadline) {
    await sleep(REPLACEMENT_POLL)
  }
}

/** Run one tab at a time where the browser can. Web Locks are missing on plain
 * http (other than localhost), where the retries have to cope alone. */
async function withRefreshLock<T>(task: () => Promise<T>): Promise<T> {
  if (!navigator.locks) return task()

  const giveUp = new AbortController()
  const timeout = setTimeout(() => giveUp.abort(), LOCK_TIMEOUT)
  try {
    return await navigator.locks.request(
      REFRESH_LOCK,
      { signal: giveUp.signal },
      () => {
        clearTimeout(timeout)
        return task()
      }
    )
  } catch (error) {
    if (giveUp.signal.aborted) return task()
    throw error
  }
}

async function requestTokenRefresh(): Promise<
  User | false | { staleToken: string }
> {
  // May have been queued for the lock when a password change began
  if (refreshPaused) return false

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

      // Another sign-in or a password change replaced the token meanwhile, so
      // this response belongs to the old one. With no cookie, a refused tab just
      // stopped waiting for this response, so keep it.
      const storedToken = Cookies.get('refreshToken')
      if (storedToken && storedToken !== refreshTokenValue) {
        return { staleToken: refreshTokenValue }
      }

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
      return { staleToken: refreshTokenValue }
    }

    scheduleTokenRefresh(ERROR_REFRESH_INTERVAL)
  }

  return false
}
