import { test, expect, Page } from '@playwright/test'
import {
  setupTestUser,
  cleanupTestUser,
  cleanupTestPhotos,
  login,
  runDjangoCommand,
} from './test-utils'

const USER = 'browsestate'
const PASSWORD = 'testpassword123'
// More than one page of the grid (PHOTOS_PER_PAGE is 100)
const PHOTO_COUNT = 250

let ids: { beach: string; sunset: string; album: string; photos: string[] }

// Newest first: photos[0] is top left. Every photo is a Beach, half are also a
// Sunset, the first 30 are in an album and the first one is on the map.
function seed(): typeof ids {
  const output = runDjangoCommand(`
import json, datetime
from django.utils import timezone
from photonix.accounts.models import User
from photonix.photos.models import Photo, PhotoFile, LibraryUser, Tag, PhotoTag

library = LibraryUser.objects.filter(user=User.objects.get(username='${USER}')).first().library
library.classification_clip_enabled = True
library.save()
tag = lambda name, type: Tag.objects.get_or_create(library=library, name=name, type=type, defaults={'source': 'H'})[0]
beach, sunset, album = tag('Beach', 'L'), tag('Sunset', 'S'), tag('Holiday', 'A')
now = timezone.now()
photos = []
for i in range(${PHOTO_COUNT}):
    photo = Photo.objects.create(
        library=library, taken_at=now - datetime.timedelta(minutes=i), flash=False,
        metering_mode='', drive_mode='', shooting_mode='', thumbnailed_version=1,
        exposure=f'1/{100 + i}' if i < 200 else None,
        latitude=51.5 if i == 0 else None, longitude=-0.1 if i == 0 else None)
    PhotoFile.objects.create(
        photo=photo, path='/data/photos/test_red.jpg', mimetype='image/jpeg',
        bytes=33269, width=1920, height=1080, file_modified_at=now)
    tags = [beach] + ([sunset] if i % 2 == 0 else []) + ([album] if i < 30 else [])
    for t in tags:
        PhotoTag.objects.create(photo=photo, tag=t, source='H', confidence=1.0, significance=1.0, verified=True)
    photos.append(str(photo.id))
print(json.dumps({'beach': str(beach.id), 'sunset': str(sunset.id), 'album': str(album.id), 'photos': photos}))
`)
  return JSON.parse(output.trim())
}

const signIn = (page: Page) => login(page, USER, PASSWORD)

const pill = (page: Page, name: string) =>
  page.locator('[data-testid^="filter-pill-tag:"]', { hasText: name })

const pills = (page: Page) => page.locator('[data-testid^="filter-pill-tag:"]')

const thumbnail = (page: Page, index: number) =>
  page.getByTestId(`thumbnail-${ids.photos[index]}`)

async function addFilter(page: Page, name: string) {
  await page.getByTestId('search-input').fill(name)
  await page
    .locator('[data-testid^="autocomplete-option-"]', { hasText: name })
    .click()
  await expect(pill(page, name)).toBeVisible()
}

const filterUrl = (...filters: [string, string, string][]) =>
  `/?f=${encodeURIComponent(
    JSON.stringify(filters.map(([id, name, group]) => [`tag:${id}`, name, group]))
  )}`

const search = (page: Page) => new URL(page.url()).searchParams

const scrollTop = (page: Page) =>
  page.locator('main').evaluate((el) => el.scrollTop)

const scrollTo = (page: Page, top: number) =>
  page.locator('main').evaluate((el, y) => {
    el.scrollTop = y
  }, top)

// Scroll down until the given photo has been loaded, then centre on it
async function scrollToPhoto(page: Page, index: number) {
  await expect(async () => {
    if ((await thumbnail(page, index).count()) === 0) {
      await scrollTo(page, 1e6)
    }
    await expect(thumbnail(page, index)).toBeAttached({ timeout: 1000 })
  }).toPass({ timeout: 20000 })
  await thumbnail(page, index).evaluate((el) =>
    el.scrollIntoView({ block: 'center' })
  )
  return scrollTop(page)
}

async function expectScroll(page: Page, top: number) {
  await expect
    .poll(async () => Math.abs((await scrollTop(page)) - top), {
      timeout: 15000,
    })
    .toBeLessThan(2)
}

const openPhoto = async (page: Page, index: number) => {
  await thumbnail(page, index).click()
  await expect(page).toHaveURL(`/photo/${ids.photos[index]}`)
  await expect(page.getByTestId('photo-carousel')).toBeVisible()
}

test.describe('Browse state', () => {
  test.beforeAll(async () => {
    setupTestUser(USER, PASSWORD)
    ids = seed()
  })

  test.afterAll(async () => {
    cleanupTestPhotos(USER)
    cleanupTestUser(USER)
  })

  test.beforeEach(async ({ context }) => {
    await context.clearCookies()
  })

  test('a filter survives a reload', async ({ page }) => {
    await signIn(page)
    await addFilter(page, 'Sunset')
    await expect.poll(() => search(page).get('f')).toContain(ids.sunset)
    expect(page.url()).not.toContain('library')

    await page.reload()
    await expect(pill(page, 'Sunset')).toBeVisible()
    await expect(thumbnail(page, 0)).toBeVisible()
    await expect(thumbnail(page, 1)).toHaveCount(0)
  })

  test('Back undoes a filter', async ({ page }) => {
    await signIn(page)
    await addFilter(page, 'Sunset')
    await expect(thumbnail(page, 1)).toHaveCount(0)

    await page.goBack()
    await expect(pills(page)).toHaveCount(0)
    await expect(page.getByTestId('search-input')).toHaveValue('')
    await expect(thumbnail(page, 1)).toBeVisible()

    await page.goForward()
    await expect(pill(page, 'Sunset')).toBeVisible()
  })

  test('Back once removes only the last of two filters', async ({ page }) => {
    await signIn(page)
    await addFilter(page, 'Beach')
    await addFilter(page, 'Sunset')

    await page.goBack()
    await expect(pill(page, 'Sunset')).toHaveCount(0)
    await expect(pill(page, 'Beach')).toBeVisible()
    await expect(page.getByTestId('search-input')).toHaveValue('')
  })

  test('typing replaces the history entry', async ({ page }) => {
    await signIn(page)
    const length = () => page.evaluate(() => window.history.length)
    const before = await length()
    await page.getByTestId('search-input').pressSequentially('Sun')
    await expect.poll(() => search(page).get('q')).toBe('Sun')
    expect(await length()).toBe(before)
  })

  test('a shared link opens in a new context', async ({ page, browser }) => {
    await signIn(page)
    await addFilter(page, 'Sunset')
    await expect.poll(() => search(page).get('f')).toBeTruthy()
    const link = page.url()

    const context = await browser.newContext()
    const other = await context.newPage()
    await other.goto(link)
    await other.getByTestId('username-input').fill(USER)
    await other.getByTestId('password-input').fill(PASSWORD)
    await other.getByTestId('login-button').click()
    await expect(other).toHaveURL(link)
    await expect(pill(other, 'Sunset')).toBeVisible()
    await context.close()
  })

  test('a tag the library lacks gives an empty grid', async ({ page }) => {
    await signIn(page)
    await page.goto(
      filterUrl(['00000000-0000-0000-0000-000000000000', '<b>Gone</b>', 'Objects'])
    )
    // Shown as text, not markup
    await expect(pill(page, '<b>Gone</b>')).toBeVisible()
    await expect(page.getByTestId('thumbnails-grid')).toBeVisible()
    await expect(page.locator('[data-testid^="thumbnail-"]')).toHaveCount(0)
  })

  test('a semantic query survives a reload', async ({ page }) => {
    await signIn(page)
    await page.getByTestId('search-mode-semantic').click()
    await page.getByTestId('search-input').fill('a red square')
    await page.getByTestId('search-input').press('Enter')
    await expect.poll(() => search(page).get('s')).toBe('a red square')

    const query = page.waitForRequest((r) =>
      (r.postData() ?? '').includes('SemanticSearchPhotos')
    )
    await page.reload()
    expect((await query).postData()).toContain('a red square')
    // The first semantic search loads the text model, which holds up the rest
    await expect(page.getByTestId('search-mode-semantic')).toBeVisible({
      timeout: 30000,
    })
    await expect(page.getByTestId('search-input')).toHaveValue('a red square')
    await expect(page.getByTestId('search-mode-semantic')).toHaveAttribute(
      'aria-pressed',
      'true'
    )
    expect(search(page).get('mode')).toBe('semantic')
  })

  test('malformed parameters are ignored', async ({ page }) => {
    await signIn(page)
    const errors: string[] = []
    page.on('pageerror', (e) => errors.push(e.message))
    const bad = [
      'f=nonsense',
      'f=%7B%22a%22%3A1%7D',
      `f=${encodeURIComponent('[null,1,"x",[1,2,3],["tag:nope","A","Objects"]]')}`,
      `f=${encodeURIComponent(`[["tag:${ids.beach}","A","Nope"],["__proto__:1","A","Rating"],["rating:a:b","A","Rating"]]`)}`,
      `q=${encodeURIComponent('library_id:zzz tag:a:b')}`,
      `f=${'x'.repeat(5000)}&mode=weird&s=1`,
    ]
    for (const params of bad) {
      // In-app: a run of page loads can interrupt a token refresh
      await page.evaluate(
        (url) => window.history.pushState(null, '', url),
        `/?${params}`
      )
      await expect.poll(() => page.url()).toContain(params.slice(0, 8))
      await expect(thumbnail(page, 0)).toBeVisible()
      await expect(pills(page)).toHaveCount(0)
    }
    expect(errors).toEqual([])
  })

  test('scroll is restored within the first page', async ({ page }) => {
    await signIn(page)
    const top = await scrollToPhoto(page, 60)
    expect(top).toBeGreaterThan(100)
    await openPhoto(page, 60)
    await page.keyboard.press('Escape')
    await expect(page).toHaveURL('/')
    await expectScroll(page, top)
  })

  test('scroll is restored past the first page', async ({ page }) => {
    await signIn(page)
    const top = await scrollToPhoto(page, 230)
    await openPhoto(page, 230)
    await page.keyboard.press('Escape')
    await expectScroll(page, top)

    // A refresh starts with an empty cache, so the pages are fetched again
    await page.reload()
    await expectScroll(page, top)
  })

  test('closing returns to the filtered timeline, by key and button', async ({
    page,
  }) => {
    await signIn(page)
    await addFilter(page, 'Sunset')
    await expect.poll(() => search(page).get('f')).toBeTruthy()
    const url = page.url()
    const top = await scrollToPhoto(page, 60)

    await openPhoto(page, 60)
    await page.keyboard.press('Escape')
    await expect(page).toHaveURL(url)
    await expect(pill(page, 'Sunset')).toBeVisible()
    await expectScroll(page, top)

    await openPhoto(page, 60)
    await page.getByTitle('Press [Esc] to go back').click()
    await expect(page).toHaveURL(url)
    await expectScroll(page, top)
  })

  test('closing returns to the album', async ({ page }) => {
    await signIn(page)
    await page.getByTestId('tab-albums').click()
    await page.getByTestId(`album-card-${ids.album}`).click()
    await expect(page.getByTestId('album-title')).toHaveText('Holiday')
    const url = page.url()
    await page.setViewportSize({ width: 800, height: 500 })
    const top = await scrollToPhoto(page, 25)

    await openPhoto(page, 25)
    await page.keyboard.press('Escape')
    await expect(page).toHaveURL(url)
    await expectScroll(page, top)
  })

  test('closing returns to the map', async ({ page }) => {
    await signIn(page)
    await page.goto(
      filterUrl([ids.beach, 'Beach', 'Locations']).replace('/', '/map')
    )
    await expect(pill(page, 'Beach')).toBeVisible()
    const url = page.url()
    await page.locator('.leaflet-photo-icon').click()
    await expect(page).toHaveURL(`/photo/${ids.photos[0]}`)
    await expect(page.getByTestId('photo-carousel')).toBeVisible()

    await page.keyboard.press('Escape')
    await expect(page).toHaveURL(url)
    await expect(pill(page, 'Beach')).toBeVisible()
  })

  test('swiping, closing and Back behave', async ({ page }) => {
    await signIn(page)
    await addFilter(page, 'Beach')
    await expect.poll(() => search(page).get('f')).toBeTruthy()
    const url = page.url()

    await openPhoto(page, 0)
    await page.keyboard.press('ArrowRight')
    await expect(page).toHaveURL(`/photo/${ids.photos[1]}`)
    await page.keyboard.press('Escape')
    await expect(page).toHaveURL(url)
    await expect(pill(page, 'Beach')).toBeVisible()

    await page.goBack()
    await expect(page).toHaveURL('/')
    await expect(pills(page)).toHaveCount(0)
  })

  test('a photo address opened directly closes to the timeline', async ({
    page,
  }) => {
    await signIn(page)
    await page.goto(`/photo/${ids.photos[3]}`)
    await expect(page.getByTestId('photo-carousel')).toBeVisible()
    await page.keyboard.press('Escape')
    await expect(page).toHaveURL('/')
  })

  test('switching tabs clears filters, and Back restores them', async ({
    page,
  }) => {
    await signIn(page)
    await addFilter(page, 'Sunset')
    await expect.poll(() => search(page).get('f')).toBeTruthy()

    await page.getByTestId('tab-map').click()
    await expect(page).toHaveURL('/map')
    await expect(pills(page)).toHaveCount(0)

    await page.goBack()
    await expect(pill(page, 'Sunset')).toBeVisible()
  })

  test('deleting a photo returns to where it was opened', async ({ page }) => {
    await signIn(page)
    await addFilter(page, 'Beach')
    await expect.poll(() => search(page).get('f')).toBeTruthy()
    const url = page.url()
    const top = await scrollToPhoto(page, 150)
    await openPhoto(page, 150)
    try {
      await page.getByTestId('delete-photo').click()
      await page.getByTestId('confirm-delete-button').click()
      await expect(page).toHaveURL(url)
      await expect(thumbnail(page, 151)).toBeAttached()
      await expect(thumbnail(page, 150)).toHaveCount(0)
      await expectScroll(page, top)
    } finally {
      runDjangoCommand(`
from photonix.photos.models import Photo
Photo.objects.filter(id='${ids.photos[150]}').update(deleted=False)
`)
    }
  })

  test('the Settings arrow returns to the filtered timeline', async ({
    page,
  }) => {
    await signIn(page)
    await addFilter(page, 'Beach')
    await expect.poll(() => search(page).get('f')).toBeTruthy()
    const url = page.url()
    const top = await scrollToPhoto(page, 60)

    await page.getByTestId('header-menu-button').click()
    await page.getByTestId('settings-menu-item').click()
    await expect(page).toHaveURL('/settings/account')
    await page.getByTestId('settings-nav-libraries').click()
    await expect(page).toHaveURL('/settings/libraries')
    await page.getByTestId('settings-back-button').click()

    await expect(page).toHaveURL(url)
    await expect(pill(page, 'Beach')).toBeVisible()
    await expectScroll(page, top)
  })

  test('a timeline search does not follow Forward into an album', async ({
    page,
  }) => {
    await signIn(page)
    await addFilter(page, 'Sunset')
    await page.getByTestId('tab-albums').click()
    await page.getByTestId(`album-card-${ids.album}`).click()
    await expect(thumbnail(page, 1)).toBeVisible()

    await page.goBack()
    await page.goBack()
    await expect(pill(page, 'Sunset')).toBeVisible()
    await page.goForward()
    await expect(page.getByTestId('albums-grid')).toBeVisible()
    await page.goForward()
    // Not a Sunset, so only there when unfiltered
    await expect(thumbnail(page, 1)).toBeVisible()
  })

  test('a long exposure range stays selected', async ({ page }) => {
    await signIn(page)
    await page.getByTestId('filters-toggle').click()
    const max = page
      .getByTestId('facet-exposure')
      .getByRole('slider', { name: 'Maximum' })
    await max.press('ArrowLeft')

    const exposurePill = page.locator('[data-testid^="filter-pill-exposure:"]')
    await expect(exposurePill).toBeVisible()
    await expect.poll(() => search(page).get('f')?.length).toBeGreaterThan(1000)
    await page.reload()
    await expect(exposurePill).toBeVisible()
    await expect(thumbnail(page, 1)).toBeVisible()
  })

  test('toggling Natural language keeps the scroll position, and tabs keep it on', async ({
    page,
  }) => {
    await signIn(page)
    const top = await scrollToPhoto(page, 60)
    // Without pointer events on the grid, which would end the restore
    await page.getByTestId('search-mode-semantic').click()
    await expect.poll(() => search(page).get('mode')).toBe('semantic')
    await openPhoto(page, 60)
    await page.keyboard.press('Escape')
    await expectScroll(page, top)

    await page.getByTestId('tab-map').click()
    await expect(page).toHaveURL('/map?mode=semantic')
    await expect(page.getByTestId('search-mode-semantic')).toHaveAttribute(
      'aria-pressed',
      'true'
    )
  })

  test('typed filter ids still filter', async ({ page }) => {
    await signIn(page)
    await expect(thumbnail(page, 1)).toBeVisible()
    await page.getByTestId('search-input').fill(`tag:${ids.sunset}`)
    await expect(thumbnail(page, 1)).toHaveCount(0)
    await expect(thumbnail(page, 0)).toBeVisible()
  })

  test('Back after logging out and in stays signed in', async ({ page }) => {
    await signIn(page)
    await addFilter(page, 'Sunset')
    await page.getByTestId('header-menu-button').click()
    await page.getByTestId('logout-link').click()
    await expect(page.getByTestId('username-input')).toBeVisible()
    await page.getByTestId('username-input').fill(USER)
    await page.getByTestId('password-input').fill(PASSWORD)
    await page.getByTestId('login-button').click()
    await expect(page).toHaveURL('/')
    await expect(pills(page)).toHaveCount(0)

    await page.goBack()
    await expect(pill(page, 'Sunset')).toBeVisible()
    expect(new URL(page.url()).pathname).toBe('/')
  })

  const signInTo = async (page: Page, next: string) => {
    await page.goto(`/login?next=${encodeURIComponent(next)}`)
    await page.getByTestId('username-input').fill(USER)
    await page.getByTestId('password-input').fill(PASSWORD)
    await page.getByTestId('login-button').click()
  }

  test('next is honoured after sign-in', async ({ page }) => {
    await signInTo(page, '/albums')
    await expect(page).toHaveURL('/albums')
  })

  test('next keeps its search parameters', async ({ page }) => {
    const next = filterUrl([ids.sunset, 'Sunset', 'Styles'])
    await signInTo(page, next)
    await expect(pill(page, 'Sunset')).toBeVisible()
    expect(new URL(page.url()).pathname).toBe('/')
    expect(search(page).get('f')).toContain(ids.sunset)
  })

  for (const next of [
    '//evil.example',
    '/\\evil.example',
    '/\\\\evil.example',
    'https://evil.example',
    '/\t/evil.example',
    '/logout',
    '/login?next=/albums',
  ]) {
    test(`next=${JSON.stringify(next)} goes to the timeline`, async ({
      page,
      baseURL,
    }) => {
      await signInTo(page, next)
      await expect(thumbnail(page, 0)).toBeVisible()
      await expect(page).toHaveURL(`${baseURL}/`)
    })
  }
})
