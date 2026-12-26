import type { RouterHistory } from '@tanstack/react-router'

// Which history entry Settings was opened from, so that its back arrow can
// return there however many settings pages were visited. Kept in
// sessionStorage to survive a refresh.
const KEY = 'settingsOrigin'
// Pages there is no point going back to
const NOT_A_PLACE = /^\/(login|logout|onboarding|invite)(\/|$)/

export function trackSettingsOrigin(history: RouterHistory) {
  const update = () => {
    const { pathname, state } = history.location
    if (pathname.startsWith('/settings')) {
      // The origin's entry was replaced, or the address was typed
      if (Number(sessionStorage.getItem(KEY)) >= state.__TSR_index) {
        sessionStorage.removeItem(KEY)
      }
    } else if (NOT_A_PLACE.test(pathname)) {
      sessionStorage.removeItem(KEY)
    } else {
      sessionStorage.setItem(KEY, String(state.__TSR_index))
    }
  }
  update()
  history.subscribe(update)
}

/** Go back to where Settings was opened from; false if there is nowhere. */
export function leaveSettings(history: RouterHistory): boolean {
  const origin = sessionStorage.getItem(KEY)
  if (origin === null) return false
  history.go(Number(origin) - history.location.state.__TSR_index)
  return true
}
