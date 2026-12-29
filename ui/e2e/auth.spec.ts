import { test, expect, type Page, type BrowserContext } from '@playwright/test'
import {
  TEST_USER,
  runDjangoCommand,
  setupTestUser,
  cleanupTestUser,
  login,
} from './test-utils'

const isRefresh = (body: string | null) =>
  !!body?.includes('mutation RefreshToken')

function countRefreshes(context: BrowserContext) {
  const counter = { sent: 0 }
  context.on('request', (request) => {
    if (isRefresh(request.postData())) counter.sent++
  })
  return counter
}

// The server handles refreshes one at a time and accepted ones are answered
// late, so a second request with the same token is refused before the winner
// can store its replacement.
async function slowRefreshes(context: BrowserContext) {
  let previous: Promise<unknown> = Promise.resolve()
  await context.route('**/graphql', async (route) => {
    if (!isRefresh(route.request().postData())) return route.fallback()
    const fetched = previous.then(() => route.fetch())
    previous = fetched.catch(() => {})
    const response = await fetched
    const { errors } = await response.json()
    if (!errors) await new Promise((resolve) => setTimeout(resolve, 1000))
    await route.fulfill({ response })
  })
}

const OTHER_USER = { username: 'otherauthuser', password: 'testpassword123' }

// Holds the first refresh's response until release() is called
async function holdRefresh(target: Page) {
  let release = () => {}
  const released = new Promise<void>((resolve) => (release = resolve))
  const state = { held: false, release: () => release() }
  let first = true
  await target.route('**/graphql', async (route) => {
    if (!first || !isRefresh(route.request().postData())) return route.fallback()
    first = false
    const response = await route.fetch()
    state.held = true
    await released
    await route.fulfill({ response })
  })
  return state
}

// Signs in and waits out the refresh scheduled a few seconds later
async function loginAndRefresh(page: Page) {
  await login(page)
  const loginToken = await refreshCookie(page.context())
  await expect
    .poll(() => refreshCookie(page.context()), { timeout: 10000 })
    .not.toBe(loginToken)
}

async function expectSignedIn(page: Page, username = TEST_USER.username) {
  await page.waitForLoadState('networkidle')
  await expect(page).toHaveURL('/')
  await page.getByTestId('header-menu-button').click()
  await expect(page.getByTestId('logged-in-user')).toContainText(username)
  await page.keyboard.press('Escape')
}

async function refreshCookie(context: BrowserContext) {
  const cookies = await context.cookies()
  return cookies.find((cookie) => cookie.name === 'refreshToken')?.value
}

test.describe.serial('Authentication Flow', () => {
  test.beforeAll(async () => {
    // Create test user in the database
    setupTestUser()
    setupTestUser(OTHER_USER.username, OTHER_USER.password)
  })

  test.afterAll(async () => {
    // Clean up test user
    cleanupTestUser()
    cleanupTestUser(OTHER_USER.username)
  })

  test.beforeEach(async ({ context }) => {
    // Clear cookies before each test
    await context.clearCookies()
  })

  test('redirects unauthenticated user to login', async ({ page }) => {
    await page.goto('/')

    // Should redirect to login with next param
    await expect(page).toHaveURL(/\/login\?next=/)

    // Login form should be visible
    await expect(page.getByTestId('username-input')).toBeVisible()
    await expect(page.getByTestId('password-input')).toBeVisible()
    await expect(page.getByTestId('login-button')).toBeVisible()
  })

  test('shows error on invalid credentials', async ({ page }) => {
    await page.goto('/login')

    // Enter invalid credentials
    await page.getByTestId('username-input').fill('wronguser')
    await page.getByTestId('password-input').fill('wrongpassword')
    await page.getByTestId('login-button').click()

    // Should show error message
    await expect(page.getByTestId('login-error')).toBeVisible()
  })

  test('successful login redirects to home', async ({ page }) => {
    await page.goto('/login')

    // Wait for the page to be fully loaded
    await page.waitForLoadState('networkidle')

    // Enter test credentials
    await page.getByTestId('username-input').fill(TEST_USER.username)
    await page.getByTestId('password-input').fill(TEST_USER.password)
    await page.getByTestId('login-button').click()

    // Should redirect to home page
    await expect(page).toHaveURL('/', { timeout: 10000 })

    // Should show logged in user in the header menu
    await page.getByTestId('header-menu-button').click()
    await expect(page.getByTestId('logged-in-user')).toContainText(
      TEST_USER.username
    )
  })

  test('logout clears session and redirects to login', async ({ page }) => {
    // First login using shared helper
    await login(page)

    // Open header menu
    await page.getByTestId('header-menu-button').click()

    // Click logout
    await page.getByTestId('logout-link').click()

    // Should show logout message
    await expect(page.getByTestId('logout-message')).toBeVisible()

    // Should redirect to login
    await expect(page).toHaveURL(/\/login/, { timeout: 5000 })
  })

  test('session persists across page refresh', async ({ page }) => {
    // Login using shared helper
    await login(page)

    // Should show logged in user in the header menu
    await page.getByTestId('header-menu-button').click()
    await expect(page.getByTestId('logged-in-user')).toContainText(
      TEST_USER.username
    )

    // Refresh page
    await page.reload()

    // Should still be logged in
    await expect(page).toHaveURL('/')
    await page.getByTestId('header-menu-button').click()
    await expect(page.getByTestId('logged-in-user')).toContainText(
      TEST_USER.username
    )
  })

  test('reloading sends one refresh and keeps refreshing afterwards', async ({
    page,
    context,
  }) => {
    await page.clock.install()
    await login(page)
    const refreshes = countRefreshes(context)
    await slowRefreshes(context)

    await page.reload()
    await expectSignedIn(page)
    expect(refreshes.sent).toBe(1)

    // The visibility listener is still attached: come back near expiry
    await page.clock.setSystemTime(Date.now() + 14 * 60 * 1000)
    const stored = await refreshCookie(context)
    await page.evaluate(() =>
      document.dispatchEvent(new Event('visibilitychange'))
    )
    await expect.poll(() => refreshCookie(context)).not.toBe(stored)
    expect(refreshes.sent).toBe(2)

    // So is the scheduled refresh. Its answer is waited for too, or the test
    // could end with the request still under way
    const renewed = await refreshCookie(context)
    await page.clock.fastForward(10 * 1000)
    await expect.poll(() => refreshCookie(context)).not.toBe(renewed)
    expect(refreshes.sent).toBe(3)
  })

  for (const locks of [true, false]) {
    test(`two tabs reloading together stay signed in ${locks ? 'with' : 'without'} Web Locks`, async ({
      page,
      context,
    }) => {
      if (!locks) {
        // As on a plain http install
        await context.addInitScript(() => {
          Object.defineProperty(Navigator.prototype, 'locks', {
            configurable: true,
            get: () => undefined,
          })
        })
      }
      await loginAndRefresh(page)
      const otherPage = await context.newPage()
      await otherPage.goto('/')
      await expectSignedIn(otherPage)
      expect(await page.evaluate(() => !!navigator.locks)).toBe(locks)
      const refreshes = countRefreshes(context)
      await slowRefreshes(context)

      for (let i = 0; i < 3; i++) {
        const before = refreshes.sent
        await Promise.all([page.reload(), otherPage.reload()])
        await expectSignedIn(page)
        await expectSignedIn(otherPage)
        // With locks the second tab waits, so is never refused
        if (locks) expect(refreshes.sent - before).toBe(2)
      }
    })
  }

  test('a revoked refresh token leads to the login page', async ({
    page,
    context,
  }) => {
    await login(page)
    runDjangoCommand(`
from photonix.accounts.models import User
from photonix.accounts.sessions import revoke_refresh_tokens
revoke_refresh_tokens(User.objects.get(username='${TEST_USER.username}'))
`)
    const refreshes = countRefreshes(context)

    await page.reload()

    await expect(page).toHaveURL(/\/login/, { timeout: 10000 })
    await expect.poll(() => refreshCookie(context)).toBeUndefined()
    expect(refreshes.sent).toBe(1)
  })

  test('logging out during a slow refresh stays signed out', async ({
    page,
    context,
  }) => {
    let release = () => {}
    const released = new Promise<void>((resolve) => (release = resolve))
    let held = false
    await context.route('**/graphql', async (route) => {
      if (!isRefresh(route.request().postData())) return route.fallback()
      const response = await route.fetch()
      held = true
      await released
      await route.fulfill({ response })
    })
    await login(page)
    // The first refresh is scheduled a few seconds after logging in
    await expect.poll(() => held, { timeout: 10000 }).toBe(true)

    await page.getByTestId('header-menu-button').click()
    await page.getByTestId('logout-link').click()
    await expect(page).toHaveURL(/\/login/, { timeout: 5000 })

    const answered = page.waitForResponse((response) =>
      isRefresh(response.request().postData())
    )
    release()
    await (await answered).finished()
    await page.waitForTimeout(500)
    expect(await refreshCookie(context)).toBeUndefined()

    await page.goto('/')
    await expect(page).toHaveURL(/\/login/)
  })

  test('a refresh answered after another user signs in is discarded', async ({
    page,
    context,
  }) => {
    const refresh = await holdRefresh(page)
    await login(page)
    await expect.poll(() => refresh.held, { timeout: 10000 }).toBe(true)

    await page.getByTestId('header-menu-button').click()
    await page.getByTestId('logout-link').click()
    // No page.goto(): a page load would abort the held request
    await expect(page).toHaveURL(/\/login/, { timeout: 5000 })
    await page.getByTestId('username-input').fill(OTHER_USER.username)
    await page.getByTestId('password-input').fill(OTHER_USER.password)
    await page.getByTestId('login-button').click()
    await expect(page).toHaveURL('/', { timeout: 10000 })

    const refreshes = countRefreshes(context)
    const answered = page.waitForResponse((response) =>
      isRefresh(response.request().postData())
    )
    refresh.release()
    await (await answered).finished()
    await page.waitForLoadState('networkidle')

    await page.getByTestId('header-menu-button').click()
    await page.getByTestId('settings-menu-item').click()
    const request = page.waitForRequest((r) => r.url().endsWith('/graphql'))
    await page.getByTestId('settings-nav-libraries').click()
    const jwt = (await request).headers().authorization.split('.')[1]
    expect(JSON.parse(atob(jwt)).username).toBe(OTHER_USER.username)

    // The stale response was followed by a refresh with the new user's token
    await expect.poll(() => refreshes.sent).toBe(1)
    await page.waitForLoadState('networkidle')
    await page.goto('/')
    await expectSignedIn(page, OTHER_USER.username)
  })

  test('a password change survives a refresh in flight in another tab', async ({
    page,
    context,
  }) => {
    await loginAndRefresh(page)
    const otherPage = await context.newPage()
    await otherPage.goto('/')
    await expectSignedIn(otherPage)
    await page.getByTestId('header-menu-button').click()
    await page.getByTestId('settings-menu-item').click()

    const refresh = await holdRefresh(otherPage)
    await otherPage.reload()
    await expect.poll(() => refresh.held).toBe(true)

    try {
      const sentToken = await refreshCookie(context)
      await page.getByTestId('old-password-input').fill(TEST_USER.password)
      await page.getByTestId('new-password-input').fill('differentpassword1')
      await page
        .getByTestId('new-password-confirm-input')
        .fill('differentpassword1')
      await page.getByTestId('account-save').click()
      // Answer the other tab once the replacement token is stored
      await expect.poll(() => refreshCookie(context)).not.toBe(sentToken)
      refresh.release()

      await expect(page.getByTestId('account-success')).toBeVisible({
        timeout: 10000,
      })
      await expectSignedIn(otherPage)
      await page.goto('/')
      await expectSignedIn(page)
    } finally {
      setupTestUser()
    }
  })
})
