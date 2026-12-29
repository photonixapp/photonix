import { StrictMode, useEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { ApolloProvider } from '@apollo/client/react'
import { RouterProvider } from '@tanstack/react-router'

import { apolloClient } from './lib/apollo-client'
import { AuthProvider, useAuth } from './lib/auth/auth-context'
import { ErrorBoundary } from './components/ErrorBoundary'
import { ToastStack } from './components/ui/Toast'
import { createAppRouter } from './router'
import { installHostAppHooks } from './lib/mobile-app'
import { resetSearch } from './lib/search/url'
import { useUIStore } from './lib/ui/store'
import { resetLists } from './lib/photos/list-queue'

import './index.css'

// window.photonix / window.showSettings for the native mobile/desktop wrappers.
installHostAppHooks()

function AppWithRouter() {
  const auth = useAuth()
  const [router] = useState(() => createAppRouter(auth))

  // Signing out (or the session ending) drops the search and any messages, so
  // that they don't carry over to whoever signs in next
  const wasSignedIn = useRef(false)
  useEffect(() => {
    if (wasSignedIn.current && !auth.isAuthenticated) {
      resetSearch()
      resetLists()
      useUIStore.setState({ toasts: [] })
    }
    wasSignedIn.current = auth.isAuthenticated
  }, [auth.isAuthenticated])

  // Re-run route beforeLoad guards whenever auth state changes (e.g. initial
  // token check finishing or logout clearing the session).
  useEffect(() => {
    router.update({ context: { auth } })
    router.invalidate()
  }, [router, auth])

  // Upgrade the native wrappers' `window.showSettings()` from the full-page
  // fallback (installHostAppHooks) to an in-app navigation.
  useEffect(() => {
    window.showSettings = () => {
      router.navigate({ to: '/settings' })
    }
  }, [router])

  return <RouterProvider router={router} context={{ auth }} />
}

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ErrorBoundary>
      <ApolloProvider client={apolloClient}>
        <AuthProvider>
          <AppWithRouter />
          <ToastStack />
        </AuthProvider>
      </ApolloProvider>
    </ErrorBoundary>
  </StrictMode>
)
