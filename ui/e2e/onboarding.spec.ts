import { test, expect, type Page } from '@playwright/test'
import { runDjangoCommand } from './test-utils'

// Clean up any leftover test users from previous runs
function cleanupOnboardingTestUser() {
  runDjangoCommand(`
from photonix.accounts.models import User
from photonix.photos.models import Library, LibraryPath, LibraryUser

# Clean up any test user and their data
# The blank one is what the blank-username test creates if it ever gets through
for username in ['onboardingadmin', 'onboardingrenamed', 'onboardingenvadmin', 'admin', '   ']:
    try:
        user = User.objects.get(username=username)
        library_ids = list(LibraryUser.objects.filter(user=user).values_list('library_id', flat=True))
        LibraryUser.objects.filter(user=user).delete()
        LibraryPath.objects.filter(library_id__in=library_ids).delete()
        Library.objects.filter(id__in=library_ids).delete()
        user.delete()
    except User.DoesNotExist:
        pass
`)
}

// Demo instances keep the wizard open to every visitor
function isDemo() {
  return runDjangoCommand(
    "import os; print(os.environ.get('DEMO', '').lower() in ('1', 'true', 'yes'))"
  ).includes('True')
}

async function createAccount(page: Page, username: string, password: string) {
  await page.getByTestId('username-input').fill(username)
  await page.getByTestId('password-input').fill(password)
  await page.getByTestId('password-confirm-input').fill(password)
  await page.getByTestId('submit-button').click()
}

async function expectSignedInOnPhotos(page: Page, username: string) {
  await expect(page).toHaveURL('/', { timeout: 15000 })
  await page.getByTestId('header-menu-button').click()
  await expect(page.getByTestId('logged-in-user')).toContainText(username)
}

test.describe.serial('Onboarding Flow', () => {

  test.afterAll(async () => {
    // Clean up test data
    cleanupOnboardingTestUser()
  })

  test.beforeEach(async ({ context }) => {
    // Each test starts from an instance that has not been set up
    cleanupOnboardingTestUser()
    // Clear all storage before each test
    await context.clearCookies()
  })

  test('completes full onboarding flow with local storage', async ({ page, context }) => {
    // Navigate to onboarding step 1
    await page.goto('/onboarding/step1')

    // Step 1: Create Admin Account
    await expect(page.getByText('Create Admin Account')).toBeVisible()
    await expect(page.getByText('Step 1 of 5')).toBeVisible()

    await page.getByTestId('username-input').fill('onboardingadmin')
    await page.getByTestId('password-input').fill('testpassword123')
    await page.getByTestId('password-confirm-input').fill('testpassword123')
    await page.getByTestId('submit-button').click()

    // Step 2: Admin Created Confirmation (wait for API call)
    await expect(page).toHaveURL('/onboarding/step2', { timeout: 10000 })
    await expect(page.getByText('Admin Account Created')).toBeVisible()
    await expect(page.getByText('Step 2 of 5')).toBeVisible()
    await expect(page.getByText('onboardingadmin')).toBeVisible()

    await page.getByTestId('continue-button').click()

    // Step 3: Create Library
    await expect(page).toHaveURL('/onboarding/step3')
    await expect(page.getByText('Create Photo Library')).toBeVisible()
    await expect(page.getByText('Step 3 of 5')).toBeVisible()

    await page.getByTestId('library-name-input').fill('My Photos')
    // Local storage is default, base path is pre-filled
    await expect(page.getByTestId('base-path-input')).toHaveValue('/data/photos')

    // A folder outside the allowed roots is refused with the server's message
    await page.getByTestId('base-path-input').fill('/etc')
    await page.getByTestId('submit-button').click()
    await expect(
      page.getByText('Folder must be an absolute path inside')
    ).toBeVisible()
    await expect(page).toHaveURL('/onboarding/step3')

    await page.getByTestId('base-path-input').fill('/data/photos')
    await page.getByTestId('submit-button').click()

    // Step 4: Photo Importing
    await expect(page).toHaveURL('/onboarding/step4')
    await expect(page.getByRole('heading', { name: 'Photo Importing' })).toBeVisible()
    await expect(page.getByText('Step 4 of 5')).toBeVisible()

    // Watch for changes is enabled by default
    await expect(page.getByTestId('watch-for-changes-switch')).toBeChecked()

    // Keep defaults and continue
    await page.getByTestId('submit-button').click()

    // Step 5: Image Analysis
    await expect(page).toHaveURL('/onboarding/step5')
    await expect(page.getByRole('heading', { name: 'Image Analysis' })).toBeVisible()
    await expect(page.getByText('Step 5 of 5')).toBeVisible()

    // All classifiers are enabled by default
    await expect(page.getByTestId('classificationColorEnabled-switch')).toBeChecked()
    await expect(page.getByTestId('classificationStyleEnabled-switch')).toBeChecked()
    await expect(page.getByTestId('classificationObjectEnabled-switch')).toBeChecked()
    await expect(page.getByTestId('classificationLocationEnabled-switch')).toBeChecked()
    await expect(page.getByTestId('classificationFaceEnabled-switch')).toBeChecked()
    await expect(page.getByTestId('classificationEventEnabled-switch')).toBeChecked()
    await expect(page.getByTestId('classificationClipEnabled-switch')).toBeChecked()

    // One failed token refresh must not cost the new admin their sign-in
    let refreshAborted = false
    await page.route('**/graphql', (route) => {
      if (!refreshAborted && route.request().postData()?.includes('mutation RefreshToken')) {
        refreshAborted = true
        return route.abort()
      }
      return route.fallback()
    })

    // Complete setup
    await page.getByTestId('submit-button').click()

    // Completion page
    await expect(page).toHaveURL('/onboarding/complete')
    await expect(page.getByText('Setup Complete!')).toBeVisible()

    // Wait for the "Redirecting..." indicator to appear
    await expect(page.getByText('Redirecting...')).toBeVisible({ timeout: 5000 })

    // The new admin lands in the app signed in, and stays so
    await expect.poll(() => refreshAborted, { timeout: 10000 }).toBe(true)
    await expectSignedInOnPhotos(page, 'onboardingadmin')
    // The stored refresh token has not been used up, so the sign-in lasts
    const cookie = (await context.cookies()).find((c) => c.name === 'refreshToken')
    expect(
      runDjangoCommand(`
from graphql_jwt.refresh_token.models import RefreshToken
print(RefreshToken.objects.filter(token='${cookie?.value}', revoked__isnull=True).exists())
`)
    ).toContain('True')

    // The setup pages are closed from now on
    if (!isDemo()) {
      await context.clearCookies()
      for (const step of ['', '/step1', '/step3', '/step5']) {
        await page.goto(`/onboarding${step}`)
        await expect(page).toHaveURL(/\/login/)
      }
    }
  })

  test('an ADMIN_PASSWORD admin signs in and creates a library', async ({ page }) => {
    // What system/run.sh does at startup when ADMIN_PASSWORD is set
    runDjangoCommand(`
import os
from django.core.management import call_command
os.environ.update(ADMIN_USERNAME='onboardingenvadmin', ADMIN_PASSWORD='testpassword123')
call_command('create_admin_from_env')
`)

    await page.goto('/')
    await expect(page).toHaveURL(/\/login/)
    await page.getByTestId('username-input').fill('onboardingenvadmin')
    await page.getByTestId('password-input').fill('testpassword123')
    await page.getByTestId('login-button').click()

    const noLibraries = page.getByTestId('no-libraries')
    await expect(noLibraries).toContainText('No libraries yet.')
    await noLibraries.getByRole('link', { name: 'Settings > Libraries' }).click()
    await page.getByTestId('new-library-button').click()
    await page.getByTestId('new-library-name-input').fill('Env Photos')
    await page.getByTestId('new-library-save').click()
    await expect(page).toHaveURL(/\/settings\/libraries\/.+/)

    await page.getByTestId('settings-back-button').click()
    await expect(page.getByTestId('thumbnails-grid')).toBeVisible()
    await expect(noLibraries).not.toBeVisible()
  })

  test('refuses a blank username on its field', async ({ page }) => {
    await page.goto('/onboarding/step1')
    await createAccount(page, '   ', 'testpassword123')

    await expect(page.getByText('Username is required')).toBeVisible()
    await expect(page).toHaveURL('/onboarding/step1')
  })

  test('going back edits the account and library instead of adding more', async ({ page }) => {
    const counts = () =>
      runDjangoCommand(`
from photonix.accounts.models import User
from photonix.photos.models import Library
users = User.objects.filter(username__startswith='onboarding')
print(sorted(users.values_list('username', flat=True)), sorted(Library.objects.filter(users__user__in=users).values_list('name', 'paths__path')))
`).trim()

    await page.goto('/onboarding/step1')
    await createAccount(page, ' onboardingadmin ', 'testpassword123')
    await expect(page).toHaveURL('/onboarding/step2', { timeout: 10000 })

    await page.getByTestId('back-button').click()
    await expect(page.getByTestId('username-input')).toHaveValue('onboardingadmin')
    await expect(page.getByTestId('password-input')).toHaveValue('')
    expect(
      await page.evaluate(() => localStorage.getItem('photonix-onboarding'))
    ).not.toContain('testpassword123')
    await createAccount(page, 'onboardingrenamed', 'another-password-456')
    await expect(page).toHaveURL('/onboarding/step2', { timeout: 10000 })
    await expect(page.getByText('onboardingrenamed')).toBeVisible()

    await page.getByTestId('continue-button').click()
    await page.getByTestId('library-name-input').fill('My Photos')
    await page.getByTestId('submit-button').click()
    await expect(page).toHaveURL('/onboarding/step4')

    await page.getByTestId('back-button').click()
    await expect(page.getByTestId('library-name-input')).toHaveValue('My Photos')
    await expect(page.getByTestId('base-path-input')).toHaveValue('/data/photos')
    await page.getByTestId('library-name-input').fill('Family Photos')
    await page.getByTestId('submit-button').click()
    await expect(page).toHaveURL('/onboarding/step4')

    expect(counts()).toBe(
      "['onboardingrenamed'] [('Family Photos', '/data/photos')]"
    )

    await page.getByTestId('submit-button').click()
    await expect(page).toHaveURL('/onboarding/step5')
    await page.getByTestId('submit-button').click()
    await expectSignedInOnPhotos(page, 'onboardingrenamed')
  })

  test('refuses a library name that is too long', async ({ page }) => {
    await page.goto('/onboarding/step3')

    await page.getByTestId('library-name-input').fill('x'.repeat(129))
    await page.getByTestId('submit-button').click()

    await expect(
      page.getByText('Library name is too long (maximum 128 characters)')
    ).toBeVisible()
  })

  test('validates required fields on step 1', async ({ page }) => {
    await page.goto('/onboarding/step1')

    // Try to submit empty form
    await page.getByTestId('submit-button').click()

    // Should show validation errors
    await expect(page.getByText('Username is required')).toBeVisible()
  })

  test('validates password minimum length', async ({ page }) => {
    await page.goto('/onboarding/step1')

    await page.getByTestId('username-input').fill('admin')
    await page.getByTestId('password-input').fill('short')
    await page.getByTestId('password-confirm-input').fill('short')
    await page.getByTestId('submit-button').click()

    await expect(page.getByText('Password must be at least 12 characters')).toBeVisible()
  })

  test('validates password confirmation matches', async ({ page }) => {
    await page.goto('/onboarding/step1')

    await page.getByTestId('username-input').fill('admin')
    await page.getByTestId('password-input').fill('testpassword123')
    await page.getByTestId('password-confirm-input').fill('differentpassword')
    await page.getByTestId('submit-button').click()

    await expect(page.getByText('Passwords do not match')).toBeVisible()
  })

  test('validates library name minimum length', async ({ page }) => {
    // Skip to step 3 by navigating directly (in real app, store would have data)
    await page.goto('/onboarding/step3')

    await page.getByTestId('library-name-input').fill('ab')
    await page.getByTestId('submit-button').click()

    await expect(page.getByText('Library name must be at least 3 characters')).toBeVisible()
  })

  test('can navigate back through steps', async ({ page }) => {
    await page.goto('/onboarding/step3')

    // Go back to step 2
    await page.getByTestId('back-button').click()
    await expect(page).toHaveURL('/onboarding/step2')

    // Go back to step 1
    await page.getByTestId('back-button').click()
    await expect(page).toHaveURL('/onboarding/step1')
  })

  test('shows import path fields when import from another path is enabled', async ({ page }) => {
    await page.goto('/onboarding/step4')

    // Import path fields should not be visible initially
    await expect(page.getByTestId('import-path-input')).not.toBeVisible()
    await expect(page.getByTestId('delete-after-import-switch')).not.toBeVisible()

    // Enable import from another path (click label to avoid hidden input interception)
    await page.getByTestId('import-from-another-path-switch-label').click()

    // Import path fields should now be visible
    await expect(page.getByTestId('import-path-input')).toBeVisible()
    await expect(page.getByTestId('delete-after-import-switch')).toBeVisible()
  })

  test('progress indicator shows correct step', async ({ page }) => {
    await page.goto('/onboarding/step1')
    await expect(page.getByText('Step 1 of 5: Create Admin')).toBeVisible()

    await page.goto('/onboarding/step2')
    await expect(page.getByText('Step 2 of 5: Admin Created')).toBeVisible()

    await page.goto('/onboarding/step3')
    await expect(page.getByText('Step 3 of 5: Create Library')).toBeVisible()

    await page.goto('/onboarding/step4')
    await expect(page.getByText('Step 4 of 5: Photo Importing')).toBeVisible()

    await page.goto('/onboarding/step5')
    await expect(page.getByText('Step 5 of 5: Image Analysis')).toBeVisible()
  })

  test('can toggle classifier switches on step 5', async ({ page }) => {
    await page.goto('/onboarding/step5')

    // All should be checked by default
    const colorSwitch = page.getByTestId('classificationColorEnabled-switch')
    const colorSwitchLabel = page.getByTestId('classificationColorEnabled-switch-label')
    await expect(colorSwitch).toBeChecked()

    // Toggle off (click label to avoid hidden input interception)
    await colorSwitchLabel.click()
    await expect(colorSwitch).not.toBeChecked()

    // Toggle back on
    await colorSwitchLabel.click()
    await expect(colorSwitch).toBeChecked()
  })
})
