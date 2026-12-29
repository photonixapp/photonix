import { test, expect, Page } from '@playwright/test'
import {
  setupTestUser,
  cleanupTestUser,
  cleanupTestPhotos,
  login,
  runDjangoCommand,
} from './test-utils'

const USER = 'trashspec'
const PASSWORD = 'testpassword123'
// Several pages of the grid (PHOTOS_PER_PAGE is 100)
const PHOTO_COUNT = 250

let photos: string[]
let face: string

// Newest first: photos[0] is top left and has an unconfirmed face
function seed() {
  const output = runDjangoCommand(`
import json, datetime
from django.utils import timezone
from photonix.accounts.models import User
from photonix.photos.models import Photo, PhotoFile, LibraryUser, Tag, PhotoTag

library = LibraryUser.objects.filter(user=User.objects.get(username='${USER}')).first().library
# A classification run would replace the hand-made face tag
library.classification_face_enabled = False
library.save()
now = timezone.now()
photos = []
for i in range(${PHOTO_COUNT}):
    photo = Photo.objects.create(
        library=library, taken_at=now - datetime.timedelta(minutes=i), flash=False,
        metering_mode='', drive_mode='', shooting_mode='', thumbnailed_version=1)
    PhotoFile.objects.create(
        photo=photo, path='/data/photos/test_red.jpg', mimetype='image/jpeg',
        bytes=33269, width=1920, height=1080, file_modified_at=now)
    photos.append(str(photo.id))
tag = Tag.objects.create(library=library, name='Ada', type='F', source='C')
face = PhotoTag.objects.create(
    photo_id=photos[0], tag=tag, source='F', confidence=0.9, significance=0.9,
    position_x=0.5, position_y=0.5, size_x=0.3, size_y=0.5)
print(json.dumps({'photos': photos, 'face': str(face.id)}))
`)
  return JSON.parse(output.trim())
}

const restoreAll = () =>
  runDjangoCommand(`
from photonix.photos.models import Photo, PhotoTag
Photo.objects.filter(library__users__user__username='${USER}').update(deleted=False)
PhotoTag.objects.filter(photo__library__users__user__username='${USER}').update(deleted=False, verified=False, confidence=0.9)
`)

const thumbnail = (page: Page, index: number) =>
  page.getByTestId(`thumbnail-${photos[index]}`)

const gridIds = (page: Page, grid: string) =>
  page
    .getByTestId(grid)
    .locator('li')
    .evaluateAll((items) => items.map((li) => li.getAttribute('data-id')))

// Scroll to the bottom until the given photo has been paged in
async function pageTo(page: Page, index: number) {
  await expect(async () => {
    await page.locator('main').evaluate((el) => {
      el.scrollTop = 1e6
    })
    await expect(thumbnail(page, index)).toBeAttached({ timeout: 1000 })
  }).toPass({ timeout: 20000 })
}

// Put photos in Trash, the first given being the latest deletion
const trash = (ids: string[]) =>
  runDjangoCommand(`
import datetime
from django.utils import timezone
from photonix.photos.models import Photo
now = timezone.now()
for i, id in enumerate('${ids.join(' ')}'.split()):
    Photo.objects.filter(id=id).update(deleted=True, updated_at=now - datetime.timedelta(seconds=i))
`)

// The first page of the timeline, newest first
const expectTimeline = (page: Page, without: number[] = []) =>
  expect
    .poll(async () => (await gridIds(page, 'thumbnails-grid')).slice(0, 20))
    .toEqual(photos.filter((_, i) => !without.includes(i)).slice(0, 20))

const undo = (page: Page) =>
  page.getByTestId('toast-action').filter({ hasText: 'Undo' })

async function openPhoto(page: Page, index: number) {
  await thumbnail(page, index).click()
  await expect(page.getByTestId('photo-carousel')).toBeVisible()
}

async function deleteOpenPhoto(page: Page) {
  await page.getByTestId('delete-photo').click()
  await expect(page.getByTestId('confirm-delete')).toContainText(
    'Delete this photo? It moves to Trash and the file stays on disk.'
  )
  await page.getByTestId('confirm-delete-button').click()
}

async function deleteFromGrid(page: Page, index: number) {
  await selectThumbnails(page, index)
  await page.getByTestId('fab-toggle').click()
  await page.getByTestId('fab-action-delete').click()
  await page.getByTestId('confirm-delete-button').click()
  await expect(thumbnail(page, index)).toHaveCount(0)
}

async function openTrash(page: Page) {
  await page.getByTestId('header-menu-button').click()
  await page.getByTestId('trash-menu-item').click()
  await expect(page).toHaveURL('/trash')
}

// Count the timeline's requests, and hold back or fail them on demand
async function timelineRequests(page: Page) {
  const net = {
    sent: 0,
    fail: false,
    holdNext: false,
    held: false,
    release: () => {},
  }
  await page.route('**/graphql', async (route) => {
    if (!route.request().postData()?.includes('query Photos(')) {
      return route.continue()
    }
    net.sent++
    if (net.fail) return route.abort()
    if (!net.holdNext) return route.continue()
    net.holdNext = false
    const response = await route.fetch()
    await new Promise<void>((resolve) => {
      net.release = resolve
      net.held = true
    })
    // The page may have given up on it
    await route.fulfill({ response }).catch(() => {})
  })
  return net
}

const scrollToEnd = (page: Page) =>
  page.locator('main').evaluate((el) => {
    el.scrollTop = 1e6
  })

// As a user trying again would, even from the very end of the grid
async function wheel(page: Page) {
  await page.getByTestId('thumbnails-grid').hover({ position: { x: 5, y: 5 } })
  await page.mouse.wheel(0, 100)
}

// Every photo, once each and in order, after paging to the end
async function expectWholeTimeline(page: Page) {
  await wheel(page)
  await pageTo(page, PHOTO_COUNT - 1)
  await expect.poll(() => gridIds(page, 'thumbnails-grid')).toEqual(photos)
}

async function selectThumbnails(page: Page, ...indexes: number[]) {
  for (const index of indexes) {
    await thumbnail(page, index).click({ modifiers: ['Control'] })
  }
}

async function batchDelete(page: Page) {
  await page.getByTestId('fab-toggle').click()
  await page.getByTestId('fab-action-delete').click()
}

test.describe('Trash', () => {
  test.beforeAll(async () => {
    setupTestUser(USER, PASSWORD)
    const seeded = seed()
    photos = seeded.photos
    face = seeded.face
  })

  test.afterAll(async () => {
    cleanupTestPhotos(USER)
    cleanupTestUser(USER)
  })

  test.beforeEach(async ({ page }) => {
    restoreAll()
    await login(page, USER, PASSWORD)
    await expect(thumbnail(page, 0)).toBeVisible()
  })

  test('an empty Trash says so', async ({ page }) => {
    await openTrash(page)
    await expect(page.getByTestId('trash-empty')).toContainText('Trash is empty')
    await expect(page.getByText('Their files stay on disk.')).toBeVisible()
  })

  test('Cancel and Escape keep the photo', async ({ page }) => {
    await openPhoto(page, 1)
    await page.getByTestId('delete-photo').click()
    await page.getByRole('button', { name: 'Cancel' }).click()
    await expect(page.getByTestId('confirm-delete')).toHaveCount(0)
    await expect(page.getByTestId('delete-photo')).toBeFocused()

    await page.getByTestId('delete-photo').click()
    await page.keyboard.press('Escape')
    await expect(page.getByTestId('confirm-delete')).toHaveCount(0)
    // Escape closed the dialog, not the photo
    await expect(page).toHaveURL(`/photo/${photos[1]}`)
  })

  test('Undo brings a deleted photo back', async ({ page }) => {
    await openPhoto(page, 1)
    await deleteOpenPhoto(page)
    await expect(page).toHaveURL('/')
    await expect(thumbnail(page, 2)).toBeVisible()
    await expect(thumbnail(page, 1)).toHaveCount(0)

    await undo(page).click()
    await expect(thumbnail(page, 1)).toBeVisible()
  })

  test('a deleted photo can be restored from Trash', async ({ page }) => {
    await openPhoto(page, 1)
    await deleteOpenPhoto(page)
    await openTrash(page)
    await thumbnail(page, 1).click()
    await page.getByTestId('trash-restore').click()
    await expect(page.getByTestId('trash-empty')).toBeVisible()

    await page.getByTestId('tab-timeline').click()
    await expect(thumbnail(page, 1)).toBeVisible()
  })

  test('several photos are deleted and restored together', async ({ page }) => {
    await selectThumbnails(page, 1, 2)
    await batchDelete(page)
    await expect(page.getByTestId('confirm-delete')).toContainText(
      'Delete 2 photos? They move to Trash and the files stay on disk.'
    )
    await page.getByTestId('confirm-delete-button').click()
    await expect(thumbnail(page, 1)).toHaveCount(0)
    await expect(thumbnail(page, 2)).toHaveCount(0)

    await openTrash(page)
    // Shift+click selects the range
    await thumbnail(page, 1).click()
    await thumbnail(page, 2).click({ modifiers: ['Shift'] })
    await expect(page.getByText('2 selected')).toBeVisible()
    await page.getByTestId('trash-restore').click()
    await expect(page.getByTestId('trash-empty')).toBeVisible()

    await page.getByTestId('tab-timeline').click()
    await expect(thumbnail(page, 1)).toBeVisible()
    await expect(thumbnail(page, 2)).toBeVisible()
  })

  test('the grid keeps its place past the first page', async ({ page }) => {
    const scroller = page.locator('main')
    await pageTo(page, 120)
    await thumbnail(page, 120).evaluate((el) =>
      el.scrollIntoView({ block: 'center' })
    )
    const top = await scroller.evaluate((el) => el.scrollTop)
    const moved = () =>
      scroller.evaluate((el, y) => Math.abs(el.scrollTop - y), top)

    await selectThumbnails(page, 120)
    await batchDelete(page)
    await page.getByTestId('confirm-delete-button').click()
    await expect(thumbnail(page, 120)).toHaveCount(0)
    expect(await moved()).toBeLessThan(2)

    await undo(page).click()
    await expect(thumbnail(page, 120)).toBeInViewport()
    expect(await moved()).toBeLessThan(2)
  })

  test('paging on after a delete misses and repeats nothing', async ({
    page,
  }) => {
    await pageTo(page, 150)
    const loaded = (await gridIds(page, 'thumbnails-grid')).length
    // Or nothing is left to page in
    expect(loaded).toBeLessThan(PHOTO_COUNT)
    const gone = [photos[120], photos[121]]

    await selectThumbnails(page, 120, 121)
    await batchDelete(page)
    await page.getByRole('button', { name: 'Cancel' }).click()
    await expect(page.getByTestId('fab-toggle')).toBeFocused()
    await batchDelete(page)
    await page.getByTestId('confirm-delete-button').click()
    await expect(thumbnail(page, 120)).toHaveCount(0)

    await undo(page).click()
    // The end of the grid is near enough that another page may have followed
    await expect(async () => {
      const ids = await gridIds(page, 'thumbnails-grid')
      expect(ids.length).toBeGreaterThanOrEqual(loaded)
      expect(ids).toEqual(photos.slice(0, ids.length))
    }).toPass()

    await selectThumbnails(page, 120, 121)
    await batchDelete(page)
    await page.getByTestId('confirm-delete-button').click()
    await expect(thumbnail(page, 120)).toHaveCount(0)
    await pageTo(page, PHOTO_COUNT - 1)
    await expect
      .poll(() => gridIds(page, 'thumbnails-grid'))
      .toEqual(photos.filter((id) => !gone.includes(id)))
  })

  test('paging on in Trash after a restore misses and repeats nothing', async ({
    page,
  }) => {
    // Listed in the order of the timeline
    trash(photos.slice(0, 130))
    await openTrash(page)
    await selectThumbnails(page, 1, 2)
    await page.getByTestId('trash-restore').click()
    await expect(thumbnail(page, 1)).toHaveCount(0)
    await pageTo(page, 129)
    await expect
      .poll(() => gridIds(page, 'trash-grid'))
      .toEqual(photos.slice(0, 130).filter((_, i) => i !== 1 && i !== 2))
  })

  test('restoring every loaded photo pages in the rest of Trash', async ({
    page,
  }) => {
    trash(photos.slice(0, 130))
    await openTrash(page)
    await expect(thumbnail(page, 0)).toBeVisible()
    await page.keyboard.press('Control+a')
    await expect(page.getByText('100 selected')).toBeVisible()
    await page.getByTestId('trash-restore').click()
    await expect
      .poll(() => gridIds(page, 'trash-grid'))
      .toEqual(photos.slice(100, 130))
    await expect(page.getByTestId('trash-empty')).toHaveCount(0)
  })

  test('a photo deleted earlier returns to the timeline with one deleted here', async ({
    page,
  }) => {
    trash([photos[2]])
    await page.reload()
    await expect(thumbnail(page, 1)).toBeVisible()
    await selectThumbnails(page, 1)
    await batchDelete(page)
    await page.getByTestId('confirm-delete-button').click()
    await expect(thumbnail(page, 1)).toHaveCount(0)

    await openTrash(page)
    await thumbnail(page, 1).click()
    await thumbnail(page, 2).click()
    await page.getByTestId('trash-restore').click()
    await expect(page.getByTestId('trash-empty')).toBeVisible()
    await page.getByTestId('tab-timeline').click()
    await expectTimeline(page)
  })

  for (const { deleted, order } of [
    { deleted: [3, 4], order: [0, 1] },
    { deleted: [3, 4, 5], order: [1, 2, 0] },
  ]) {
    test(`${deleted.length} deletions undone in the order ${order} keep the timeline in order`, async ({
      page,
    }) => {
      for (const index of deleted) await deleteFromGrid(page, index)
      // Each Undo removes its message, so later ones move up
      const left = deleted.map((_, i) => i)
      for (const i of order) {
        await undo(page).nth(left.indexOf(i)).click()
        left.splice(left.indexOf(i), 1)
        await expect(thumbnail(page, deleted[i])).toBeVisible()
      }
      await expectTimeline(page)
    })
  }

  test('a delete or Undo during the reload after an Undo is kept', async ({
    page,
  }) => {
    await deleteFromGrid(page, 3)
    await deleteFromGrid(page, 4)

    // Keep the next answer for the grid back, as it was when asked for
    let release = () => {}
    let held = false
    let hold = true
    await page.route('**/graphql', async (route) => {
      if (!hold || !route.request().postData()?.includes('query Photos(')) {
        return route.continue()
      }
      hold = false
      const response = await route.fetch()
      await new Promise<void>((resolve) => {
        release = resolve
        held = true
      })
      await route.fulfill({ response })
    })

    await undo(page).first().click()
    await expect.poll(() => held).toBe(true)
    await undo(page).first().click()
    await expect(page.getByTestId('toast-success').filter({ hasText: 'restored' })).toHaveCount(2)
    release()
    await expectTimeline(page)

    await deleteFromGrid(page, 5)
    hold = true
    held = false
    await undo(page).last().click()
    await expect.poll(() => held).toBe(true)
    await deleteFromGrid(page, 6)
    release()
    await expectTimeline(page, [6])
  })

  test('a page asked for during the reload after an Undo waits for it', async ({
    page,
  }) => {
    await deleteFromGrid(page, 3)
    const net = await timelineRequests(page)
    net.holdNext = true
    await undo(page).click()
    await expect.poll(() => net.held).toBe(true)

    await scrollToEnd(page)
    await page.waitForTimeout(1000)
    expect(net.sent).toBe(1)
    net.release()
    await expectWholeTimeline(page)
  })

  test('a reload asked for during a page waits for it, once', async ({
    page,
  }) => {
    await deleteFromGrid(page, 3)
    const net = await timelineRequests(page)
    net.holdNext = true
    await scrollToEnd(page)
    await expect.poll(() => net.held).toBe(true)

    await undo(page).click()
    await expect(page.getByTestId('toast-success').filter({ hasText: 'restored' })).toBeVisible()
    await page.waitForTimeout(2000)
    expect(net.sent).toBe(1)
    net.release()
    await expect(thumbnail(page, 3)).toBeAttached()
    await expectWholeTimeline(page)
  })

  for (const scrolled of [false, true]) {
    const what = scrolled ? 'the reload and a page fail' : 'the reload fails'
    test(`when ${what}, the grid stays and catches up later`, async ({
      page,
    }) => {
      const errors: string[] = []
      page.on('pageerror', (error) => errors.push(error.message))
      await deleteFromGrid(page, 3)
      const shown = await gridIds(page, 'thumbnails-grid')
      const net = await timelineRequests(page)
      net.fail = true

      await undo(page).click()
      const failed = page.getByTestId('toast-error')
      await expect(failed).toContainText("Couldn't refresh your photos")
      expect(await gridIds(page, 'thumbnails-grid')).toEqual(shown)
      if (scrolled) await scrollToEnd(page)

      // Left alone, it doesn't keep asking
      await page.waitForTimeout(4000)
      const sent = net.sent
      await page.waitForTimeout(3000)
      expect(net.sent).toBe(sent)
      await expect(failed).toHaveCount(0, { timeout: 10000 })
      expect(await gridIds(page, 'thumbnails-grid')).toEqual(shown)

      net.fail = false
      await expectWholeTimeline(page)
      expect(errors).toEqual([])
    })
  }

  test('a request that never answers is given up on', async ({ page }) => {
    await page.clock.install()
    await page.reload()
    await expect(thumbnail(page, 0)).toBeVisible()
    const net = await timelineRequests(page)
    net.holdNext = true
    await scrollToEnd(page)
    await expect.poll(() => net.held).toBe(true)

    await page.clock.fastForward(31000)
    await expect(page.getByTestId('toast-error')).toContainText(
      "Couldn't load more photos"
    )
    await expectWholeTimeline(page)
    net.release()
  })

  test('signing out during a page says nothing', async ({ page }) => {
    const net = await timelineRequests(page)
    net.holdNext = true
    await scrollToEnd(page)
    await expect.poll(() => net.held).toBe(true)

    await page.getByTestId('header-menu-button').click()
    await page.getByTestId('logout-link').click()
    await expect(page.getByTestId('username-input')).toBeVisible()
    await page.waitForTimeout(1000)
    // Read once: waiting for none would outlast a message that shouldn't be
    expect(await page.getByTestId('toast-error').count()).toBe(0)
    net.release()
  })

  test('a page that hangs does not stop another library paging', async ({
    page,
  }) => {
    const other = JSON.parse(
      runDjangoCommand(`
import json, datetime
from django.utils import timezone
from photonix.accounts.models import User
from photonix.photos.models import Library, LibraryUser, Photo

# Without files, so that no worker picks these up while they're being removed
library = Library.objects.create(name='Trash spec other', classification_face_enabled=False)
LibraryUser.objects.create(library=library, user=User.objects.get(username='${USER}'), owner=True)
now = timezone.now()
photos = []
for i in range(150):
    photo = Photo.objects.create(
        library=library, taken_at=now - datetime.timedelta(minutes=i), flash=False,
        metering_mode='', drive_mode='', shooting_mode='', thumbnailed_version=1)
    photos.append(str(photo.id))
print(json.dumps({'library': str(library.id), 'photos': photos}))
`).trim()
    ) as { library: string; photos: string[] }

    try {
      await page.reload()
      await expect(thumbnail(page, 0)).toBeVisible()
      const net = await timelineRequests(page)
      net.holdNext = true
      await scrollToEnd(page)
      await expect.poll(() => net.held).toBe(true)

      await page.getByTestId('header-menu-button').click()
      await page.getByTestId(`library-item-${other.library}`).click()
      await expect(
        page.getByTestId(`thumbnail-${other.photos[0]}`)
      ).toBeVisible()
      // Well before the request held for the first library is given up on
      await expect(async () => {
        await scrollToEnd(page)
        expect(await gridIds(page, 'thumbnails-grid')).toEqual(other.photos)
      }).toPass({ timeout: 10000 })
      net.release()
    } finally {
      runDjangoCommand(`
from photonix.photos.models import Library, Photo
Photo.objects.filter(library_id='${other.library}').delete()
Library.objects.filter(id='${other.library}').delete()
`)
    }
  })

  test('Undo from the Trash state of a photo leaves the arrows working', async ({
    page,
  }) => {
    await page.goto(`/photo/${photos[1]}`)
    await expect(page.getByTestId('photo-carousel')).toBeVisible()
    await deleteOpenPhoto(page)
    await expect(page).toHaveURL('/')
    await page.goBack()
    await expect(page.getByTestId('trashed-photo')).toBeVisible()

    await undo(page).click()
    // An arrow pressed before the carousel reaches this photo is lost
    await expect
      .poll(() =>
        page.getByTestId('photo-carousel').evaluate((el) => el.scrollLeft)
      )
      .toBeGreaterThan(0)
    await page.keyboard.press('ArrowRight')
    await expect(page).toHaveURL(`/photo/${photos[2]}`)
  })

  test('signing out drops the Undo message', async ({ page }) => {
    await openPhoto(page, 1)
    await deleteOpenPhoto(page)
    await expect(undo(page)).toBeVisible()

    await page.getByTestId('header-menu-button').click()
    await page.getByTestId('logout-link').click()
    await expect(page.getByTestId('username-input')).toBeVisible()
    await expect(page.getByTestId('toast-success')).toHaveCount(0)
  })

  test('Back to a deleted photo offers to restore it', async ({ page }) => {
    await page.goto(`/photo/${photos[1]}`)
    await expect(page.getByTestId('photo-carousel')).toBeVisible()
    await deleteOpenPhoto(page)
    await expect(page).toHaveURL('/')

    await page.goBack()
    await expect(page).toHaveURL(`/photo/${photos[1]}`)
    await expect(page.getByTestId('trashed-photo')).toContainText(
      'This photo is in Trash'
    )
    await expect(page.getByTestId('photo-carousel')).toHaveCount(0)

    await page.getByTestId('restore-photo').click()
    await expect(page.getByTestId('photo-carousel')).toBeVisible()
    await expect(page.getByTestId('trashed-photo')).toHaveCount(0)
  })

  test('the address of a deleted photo links home', async ({ page }) => {
    await openPhoto(page, 1)
    await deleteOpenPhoto(page)
    await expect(page).toHaveURL('/')

    await page.goto(`/photo/${photos[1]}`)
    await expect(page.getByTestId('trashed-photo')).toBeVisible()
    await page.getByRole('link', { name: 'Back to your photos' }).click()
    await expect(page).toHaveURL('/')
  })

  test('rejecting a face can be undone', async ({ page }) => {
    await openPhoto(page, 0)
    const name = page.getByText('Ada', { exact: true })
    const reject = page.getByTitle('Reject face tag')
    await expect(name.first()).toBeVisible()
    await reject.click()
    await expect(reject).toHaveCount(0)

    await undo(page).click()
    // Back as it was: the same name, still unconfirmed
    await expect(reject).toBeVisible()
    await expect(name.first()).toBeVisible()
    const stored = runDjangoCommand(`
from photonix.photos.models import PhotoTag
t = PhotoTag.objects.get(id='${face}')
print(t.tag.name, t.deleted, t.verified, t.confidence)
`)
    expect(stored.trim()).toBe('Ada False False 0.9')
  })
})
