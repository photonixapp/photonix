import { createBrowserHistory, createRouter } from '@tanstack/react-router'
import { routeTree } from './routeTree.gen'
import { ErrorFallback } from './components/ErrorBoundary'
import type { AuthContextValue } from './lib/auth/types'
import { trackScrollPositions } from './lib/scroll-restoration'
import { syncSearchWithUrl } from './lib/search/url'
import { trackSettingsOrigin } from './lib/settings/origin'

declare module '@tanstack/history' {
  interface HistoryState {
    // Set when a photo is opened from a page to go back to on close
    fromBrowse?: boolean
  }
}

// One history for the app's lifetime: StrictMode creates the router twice
const history = createBrowserHistory()
syncSearchWithUrl(history)
trackScrollPositions(history)
trackSettingsOrigin(history)

export interface RouterContext {
  auth: AuthContextValue
}

export const createAppRouter = (auth: AuthContextValue) =>
  createRouter({
    routeTree,
    history,
    context: { auth },
    defaultPreload: 'intent',
    defaultErrorComponent: ({ error }) => <ErrorFallback error={error} />,
  })

declare module '@tanstack/react-router' {
  interface Register {
    router: ReturnType<typeof createAppRouter>
  }
}
