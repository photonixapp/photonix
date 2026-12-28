import { test, expect } from '@playwright/test'
import { TEST_USER, setupTestUser, cleanupTestUser, login } from './test-utils'

test.describe('Reloading during a token refresh', () => {
  test.beforeAll(() => setupTestUser())
  test.afterAll(() => cleanupTestUser())

  test('stays signed in when the new token never reaches the page', async ({
    page,
  }) => {
    await login(page)

    // The server swaps the first refresh token, but the page is reloaded
    // before it gets the answer
    let swapped = () => {}
    const serverSwappedToken = new Promise<void>((resolve) => (swapped = resolve))
    let first = true
    await page.route('**/graphql', async (route) => {
      const isRefresh = route.request().postData()?.includes('mutation RefreshToken')
      if (!first || !isRefresh) return route.fallback()
      first = false
      const { errors } = await (await route.fetch()).json()
      expect(errors).toBeUndefined()
      swapped()
    })
    // Interrupted by the second reload, so it may reject
    const interrupted = page.reload().catch(() => {})
    await serverSwappedToken
    await page.reload()
    await interrupted

    await page.waitForLoadState('networkidle')
    await expect(page).toHaveURL('/')
    await page.getByTestId('header-menu-button').click()
    await expect(page.getByTestId('logged-in-user')).toContainText(
      TEST_USER.username
    )
  })
})
