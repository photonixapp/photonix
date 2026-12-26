import { createFileRoute, Outlet, redirect, useLocation } from '@tanstack/react-router'
import { OnboardingProgress } from '../components/onboarding'
import { apolloClient } from '../lib/apollo-client'
import {
  ENVIRONMENT,
  type EnvironmentResponse,
  ONBOARDING_STEPS,
} from '../lib/onboarding'

export const Route = createFileRoute('/onboarding')({
  beforeLoad: async ({ location }) => {
    // Setup has just finished here; the page signs in and then leaves itself
    if (location.pathname === '/onboarding/complete') return

    const environment = await apolloClient
      .query<EnvironmentResponse>({ query: ENVIRONMENT, fetchPolicy: 'no-cache' })
      .then((result) => result.data?.environment)
      .catch(() => undefined)
    // Demo instances stay open: every visitor goes through the wizard
    if (environment && !environment.demo && !environment.firstRun) {
      throw redirect({ to: '/' })
    }
  },
  component: OnboardingLayout,
})

function OnboardingLayout() {
  const location = useLocation()

  // Determine current step from pathname
  const currentStep = (() => {
    const match = location.pathname.match(/\/onboarding\/step(\d+)/)
    if (match) return parseInt(match[1], 10)
    if (location.pathname === '/onboarding/complete') return ONBOARDING_STEPS.length + 1
    return 1
  })()

  const showProgress = currentStep <= ONBOARDING_STEPS.length

  return (
    <div className="flex min-h-screen flex-col items-center justify-center p-4">
      <div className="mb-8 text-center">
        <h1 className="text-3xl font-bold text-white">Photonix</h1>
        <p className="mt-1 text-neutral-400">Photo Management Setup</p>
      </div>

      {showProgress && <OnboardingProgress currentStep={currentStep} />}

      <Outlet />
    </div>
  )
}
