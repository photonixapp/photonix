import { test, expect, type Page } from '@playwright/test'
import {
  runDjangoCommand,
  setupTestUser,
  cleanupTestUser,
  cleanupTestPhotos,
  createTestPhotos,
  login,
} from './test-utils'

const USER = { username: 'polishuser', password: 'testpassword123' }

let photoIds: string[] = []
let albumId = ''

// Photo 0: two unnamed faces, an 8 second exposure and in the album.
// Photo 1: a 1/125 exposure, three stars and in the album.
function createFixtures() {
  cleanupTestPhotos(USER.username)
  photoIds = createTestPhotos(USER.username, 2)
  albumId = runDjangoCommand(`
from photonix.photos.models import Photo, Tag, PhotoTag
first = Photo.objects.get(id='${photoIds[0]}')
second = Photo.objects.get(id='${photoIds[1]}')
Photo.objects.filter(id=first.id).update(exposure='8', star_rating=0)
Photo.objects.filter(id=second.id).update(exposure='1/125', star_rating=3)
for name, x in (('Unknown person 603932', 0.3), ('Unknown person 000017', 0.7)):
    tag = Tag.objects.create(library=first.library, name=name, type='F', source='C')
    PhotoTag.objects.create(photo=first, tag=tag, source='C', confidence=0.9, significance=1.0, position_x=x, position_y=0.5, size_x=0.2, size_y=0.3)
album = Tag.objects.create(library=first.library, name='Polish Album', type='A', source='H')
for photo in (first, second):
    PhotoTag.objects.create(photo=photo, tag=album, source='H', confidence=1.0, significance=1.0, verified=True)
print(album.id)
`).trim()
}

// In-app navigation: page.goto() straight after login can race the JWT refresh
async function openSettings(page: Page, navTestId?: string) {
  await page.getByTestId('header-menu-button').click()
  await page.getByTestId('settings-menu-item').click()
  await expect(page).toHaveURL('/settings/account', { timeout: 10000 })
  if (navTestId) await page.getByTestId(navTestId).click()
}

async function openLibrarySettings(page: Page) {
  await openSettings(page, 'settings-nav-libraries')
  await page.locator('[data-testid^="library-settings-link-"]').first().click()
  await expect(page.getByTestId('library-members-card')).toBeVisible({
    timeout: 10000,
  })
}

async function openPhotoInfo(page: Page, photoId: string) {
  await page.getByTestId(`thumbnail-${photoId}`).click()
  await expect(page).toHaveURL(`/photo/${photoId}`, { timeout: 10000 })
  await expect(page.getByTestId('photo-carousel')).toBeVisible()
  await page.keyboard.press('i')
  const sidebar = page.getByTestId('photo-info-sidebar')
  await expect(sidebar).toBeVisible()
  return sidebar
}

async function expectFilledStars(page: Page, scope: string, count: number) {
  await expect(
    page.locator(`[data-testid="${scope}"] [data-testid="star-rating"] svg.fill-white`)
  ).toHaveCount(count)
}

test.describe('Interface polish', () => {
  test.beforeAll(() => {
    cleanupTestUser(USER.username)
    setupTestUser(USER.username, USER.password)
  })

  test.afterAll(() => {
    cleanupTestUser(USER.username)
  })

  test.beforeEach(async ({ context }) => {
    createFixtures()
    await context.clearCookies()
  })

  test('unnamed faces have no number, and stay separate', async ({ page }) => {
    await login(page, USER.username, USER.password)

    await page.getByTestId('search-input').fill('unnamed')
    const options = page
      .getByTestId('autocomplete-dropdown')
      .getByRole('option')
      .filter({ hasText: 'Unnamed person' })
    await expect(options).toHaveCount(2)
    await options.first().click()
    await expect(page.locator('[data-testid^="filter-pill-tag:"]')).toHaveText(
      'Unnamed person'
    )
    await expect(page.getByTestId(`thumbnail-${photoIds[0]}`)).toBeVisible()
    await expect(page.getByTestId(`thumbnail-${photoIds[1]}`)).toHaveCount(0)

    const sidebar = await openPhotoInfo(page, photoIds[0])
    await expect(
      sidebar.getByRole('listitem').filter({ hasText: 'Unnamed person' })
    ).toHaveCount(2)
    await expect(page.getByText(/Unknown person/)).toHaveCount(0)

    // Naming starts from a blank field rather than the placeholder label
    await page.getByTitle('Edit name').first().click()
    const input = page.getByPlaceholder('Unnamed person')
    await expect(input).toHaveValue('')
    await input.fill('Sam')
    await input.press('Enter')
    await expect(
      sidebar.getByRole('listitem').filter({ hasText: 'Sam' })
    ).toHaveCount(1)
    await expect(
      sidebar.getByRole('listitem').filter({ hasText: 'Unnamed person' })
    ).toHaveCount(1)
  })

  test('exposure times are shown in seconds', async ({ page }) => {
    await login(page, USER.username, USER.password)
    const sidebar = await openPhotoInfo(page, photoIds[0])
    await expect(sidebar.getByText('Exposure: 8s')).toBeVisible()

    await page.keyboard.press('Escape')
    await expect(page).toHaveURL('/', { timeout: 10000 })
    const second = await openPhotoInfo(page, photoIds[1])
    await expect(second.getByText('Exposure: 1/125s')).toBeVisible()
  })

  test('clearing a rating with the keyboard empties the stars', async ({
    page,
  }) => {
    await login(page, USER.username, USER.password)
    const sidebar = await openPhotoInfo(page, photoIds[1])
    await expectFilledStars(page, 'photo-info-sidebar', 3)

    const third = sidebar.getByRole('button', { name: 'Rate 3 stars' })
    await third.focus()
    await page.keyboard.press('Enter')
    await expectFilledStars(page, 'photo-info-sidebar', 0)
    await page.keyboard.press('Space')
    await expectFilledStars(page, 'photo-info-sidebar', 3)
  })

  test('clearing a rating with the mouse empties the stars at once', async ({
    page,
  }) => {
    await login(page, USER.username, USER.password)
    const sidebar = await openPhotoInfo(page, photoIds[1])
    // The pointer stays on the star after clicking
    await sidebar.getByRole('button', { name: 'Rate 3 stars' }).click()
    await expectFilledStars(page, 'photo-info-sidebar', 0)
  })

  test('clicking the star area while selecting toggles the photo', async ({
    page,
  }) => {
    await login(page, USER.username, USER.password)
    await page
      .getByTestId(`thumbnail-${photoIds[0]}`)
      .click({ modifiers: ['Control'] })
    await expect(
      page.getByTestId(`thumbnail-selected-${photoIds[0]}`)
    ).toBeVisible()

    const stars = page
      .getByTestId(`thumbnail-${photoIds[1]}`)
      .getByTestId('star-rating')
    const selected = page.getByTestId(`thumbnail-selected-${photoIds[1]}`)
    await stars.click()
    await expect(selected).toBeVisible()
    await stars.click()
    await expect(selected).toHaveCount(0)
    await expect(page).toHaveURL('/')
  })

  test('the empty albums page names the real button', async ({ page }) => {
    runDjangoCommand(`
from photonix.photos.models import Tag
Tag.objects.filter(id='${albumId}').delete()
`)
    await login(page, USER.username, USER.password)
    await page.getByTestId('tab-albums').click()
    await expect(page.getByTestId('albums-empty')).toContainText(
      'use “Add to album”'
    )
  })

  test('removing photos updates the album count, then explains', async ({
    page,
  }) => {
    await login(page, USER.username, USER.password)
    await page.getByTestId('tab-albums').click()
    const card = page.getByTestId(`album-card-${albumId}`)
    await expect(card).toContainText('2')

    const removeFromAlbum = async (photoId: string) => {
      await page
        .getByTestId(`thumbnail-${photoId}`)
        .click({ modifiers: ['Control'] })
      await page.getByTestId('fab-toggle').click()
      await page.getByTestId('fab-action-remove-album').click()
    }

    await card.click()
    await removeFromAlbum(photoIds[0])
    await expect(page.getByTestId(`thumbnail-${photoIds[0]}`)).toHaveCount(0)
    await page.getByTestId('album-back').click()
    await expect(card).toContainText('1')

    await card.click()
    await removeFromAlbum(photoIds[1])
    await expect(page.getByTestId('toast-info')).toContainText(
      'This album is now empty'
    )
    await expect(page).toHaveURL('/albums')
    await expect(page.getByTestId('albums-empty')).toBeVisible()
  })

  test('adding an existing member says so instead of reporting success', async ({
    page,
  }) => {
    await login(page, USER.username, USER.password)
    await openLibrarySettings(page)

    await page.getByTestId('add-member-input').fill(USER.username)
    await page.getByTestId('add-member-button').click()
    await expect(page.getByTestId('toast-error')).toContainText(
      `${USER.username} is already a member of this library`
    )
    await expect(page.getByTestId('toast-success')).toHaveCount(0)
  })

  test('a pending invitation can be copied again and asks before revoking', async ({
    page,
    context,
  }) => {
    await context.grantPermissions(['clipboard-read', 'clipboard-write'])
    await login(page, USER.username, USER.password)
    await openLibrarySettings(page)

    await page.getByTestId('create-invite-button').click()
    const url = (await page.getByTestId('invite-link-url').textContent())!.trim()

    // Leave and come back: the one-off link box is gone, the invite is not
    await page.getByTestId('settings-nav-account').click()
    await page.getByTestId('settings-nav-libraries').click()
    await page.locator('[data-testid^="library-settings-link-"]').first().click()
    await expect(page.getByTestId('invite-link-box')).toHaveCount(0)
    await page.locator('[data-testid^="copy-invite-"]').click()
    await expect
      .poll(() => page.evaluate(() => navigator.clipboard.readText()))
      .toBe(url)

    const revoke = page.locator('[data-testid^="revoke-invite-"]')
    page.once('dialog', (dialog) => dialog.dismiss())
    await revoke.click()
    await expect(revoke).toHaveCount(1)

    page.once('dialog', (dialog) => dialog.accept())
    await revoke.click()
    await expect(revoke).toHaveCount(0)
  })

  test('unsaved profile changes are not dropped without asking', async ({
    page,
  }) => {
    await login(page, USER.username, USER.password)
    await openSettings(page)
    const firstName = page.getByTestId('profile-first-name-input')
    await firstName.fill('Polly')

    // Cancel keeps the page and what was typed
    page.once('dialog', (dialog) => dialog.dismiss())
    await page.getByTestId('settings-nav-libraries').click()
    await expect(page).toHaveURL('/settings/account')
    await expect(firstName).toHaveValue('Polly')

    // Closing the tab warns too
    const unload = page.waitForEvent('dialog')
    await page.close({ runBeforeUnload: true })
    const dialog = await unload
    expect(dialog.type()).toBe('beforeunload')
    await dialog.dismiss()

    // Once saved there is nothing to warn about
    await page.getByTestId('profile-save').click()
    await expect(page.getByTestId('profile-success')).toBeVisible()
    let asked = false
    page.on('dialog', (d) => {
      asked = true
      d.dismiss()
    })
    await page.getByTestId('settings-nav-libraries').click()
    await expect(page).toHaveURL('/settings/libraries')
    expect(asked).toBe(false)
  })

  test('settings shows the version and a help link', async ({ page }) => {
    await login(page, USER.username, USER.password)
    await openSettings(page)
    // The dev stack is not built with a version
    await expect(page.getByTestId('app-version')).toHaveText(
      'Photonix development'
    )
    await expect(page.getByTestId('help-link')).toHaveAttribute(
      'href',
      'https://photonix.org/docs/'
    )
  })

  test('search by description is explained without jargon', async ({ page }) => {
    await login(page, USER.username, USER.password)
    await openLibrarySettings(page)
    const card = page.getByTestId('library-analysis-card')
    await expect(card).toContainText('Find photos by describing them')
    await expect(card).not.toContainText('CLIP')

    await page.goto('/onboarding/step5')
    await expect(page.getByText('Search by description')).toBeVisible()
    await expect(page.getByText('CLIP')).toHaveCount(0)
  })
})

test.describe('Interface polish on a phone', () => {
  test.use({ viewport: { width: 375, height: 740 }, hasTouch: true })

  test.beforeAll(() => {
    cleanupTestUser(USER.username)
    setupTestUser(USER.username, USER.password)
    createFixtures()
  })

  test.afterAll(() => {
    cleanupTestUser(USER.username)
  })

  test('tapping a rating off empties the stars at once', async ({ page }) => {
    await login(page, USER.username, USER.password)
    const sidebar = await openPhotoInfo(page, photoIds[1])
    await sidebar.getByRole('button', { name: 'Rate 3 stars' }).tap()
    await expectFilledStars(page, 'photo-info-sidebar', 0)
  })

  test('setup step 3 does not scroll sideways', async ({ page }) => {
    await page.goto('/onboarding/step3')
    await expect(page.getByTestId('library-name-input')).toBeVisible()
    const overflow = await page.evaluate(
      () =>
        document.documentElement.scrollWidth -
        document.documentElement.clientWidth
    )
    expect(overflow).toBeLessThanOrEqual(0)
    const steps = await page
      .getByRole('navigation', { name: 'Onboarding progress' })
      .locator('ol')
      .boundingBox()
    expect(steps!.x).toBeGreaterThanOrEqual(0)
    expect(steps!.x + steps!.width).toBeLessThanOrEqual(375)
  })
})

test.describe('Interface polish on a touch device', () => {
  // isMobile makes the browser report that it cannot hover
  test.use({
    viewport: { width: 375, height: 740 },
    hasTouch: true,
    isMobile: true,
  })

  test.beforeAll(() => {
    cleanupTestUser(USER.username)
    setupTestUser(USER.username, USER.password)
    createFixtures()
  })

  test.afterAll(() => {
    cleanupTestUser(USER.username)
  })

  test('tapping the star area on a thumbnail opens the photo', async ({
    page,
  }) => {
    await login(page, USER.username, USER.password)
    const stars = page
      .getByTestId(`thumbnail-${photoIds[1]}`)
      .getByTestId('star-rating')
    await stars.tap()
    await expect(page).toHaveURL(`/photo/${photoIds[1]}`, { timeout: 10000 })
  })
})
