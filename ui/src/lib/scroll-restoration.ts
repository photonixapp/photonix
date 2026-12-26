import { useEffect } from 'react'
import { useRouterState, type RouterHistory } from '@tanstack/react-router'

// The photo grids scroll inside <main>, not the window. Positions are kept per
// history entry, in sessionStorage so that they survive a refresh.
let history: RouterHistory
let pending: { key: string; top: number } | null = null

const currentKey = () => history.location.state.__TSR_key ?? ''
const storageKey = (key: string) => `scroll:${key}`

function pendingFor(key: string) {
  const top = Number(sessionStorage.getItem(storageKey(key)))
  return top > 0 ? { key, top } : null
}

const isRestoring = () => pending?.key === currentKey()

export function trackScrollPositions(routerHistory: RouterHistory) {
  history = routerHistory
  pending = pendingFor(currentKey())
  let last = { key: currentKey(), path: history.location.pathname }
  history.subscribe(({ action }) => {
    const entry = { key: currentKey(), path: history.location.pathname }
    if (action.type === 'PUSH') {
      pending = null
    } else if (action.type !== 'REPLACE') {
      pending = pendingFor(entry.key)
    } else {
      // A replaced entry gets a new key: its position moves with it
      const saved = sessionStorage.getItem(storageKey(last.key))
      if (saved && entry.path === last.path) {
        sessionStorage.setItem(storageKey(entry.key), saved)
      }
      if (pending) pending = { ...pending, key: entry.key }
    }
    last = entry
  })
}

interface GridState {
  // Photos currently rendered
  count: number
  // The query has its data and isn't fetching
  settled: boolean
  hasNextPage: boolean
}

/**
 * Remember how far the grid's scroller is, and return there on Back or
 * refresh. A position beyond the loaded photos is approached a page at a time:
 * scrolling to the bottom makes the infinite scroll fetch the next one.
 */
export function useScrollRestoration(
  grid: HTMLElement | null,
  { count, settled, hasNextPage }: GridState
) {
  const key = useRouterState({ select: (s) => s.location.state.__TSR_key })

  useEffect(() => {
    const scroller = grid?.closest('main')
    if (!scroller) return

    const save = () => {
      if (!isRestoring()) {
        sessionStorage.setItem(storageKey(currentKey()), String(scroller.scrollTop))
      }
    }
    // The user taking over ends the restore
    const cancel = () => {
      pending = null
    }
    const events = ['wheel', 'touchstart', 'pointerdown'] as const
    scroller.addEventListener('scroll', save)
    events.forEach((e) => scroller.addEventListener(e, cancel, { passive: true }))
    window.addEventListener('keydown', cancel)
    return () => {
      scroller.removeEventListener('scroll', save)
      events.forEach((e) => scroller.removeEventListener(e, cancel))
      window.removeEventListener('keydown', cancel)
    }
  }, [grid])

  useEffect(() => {
    const scroller = grid?.closest('main')
    if (!scroller || !pending || !isRestoring()) return
    scroller.scrollTop = pending.top
    const reached = Math.abs(scroller.scrollTop - pending.top) < 1
    if (reached || (settled && !hasNextPage)) pending = null
  }, [grid, key, count, settled, hasNextPage])
}
