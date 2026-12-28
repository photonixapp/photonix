import { test, expect, type Locator, type Page } from '@playwright/test'
import {
  TEST_USER,
  setupTestUser,
  cleanupTestUser,
  login,
  runDjangoCommand,
} from './test-utils'

let checkerboardPhotoId: string

test.describe.serial('Tile Zoom with Checkerboard', () => {
  test.beforeAll(async () => {
    setupTestUser()

    // Create a photo record for the checkerboard image
    const result = runDjangoCommand(`
from photonix.photos.models import Photo, PhotoFile, LibraryUser
from photonix.accounts.models import User
from django.utils import timezone

user = User.objects.get(username='${TEST_USER.username}')
library = LibraryUser.objects.filter(user=user).first().library

# Create photo for checkerboard test image
photo = Photo.objects.create(
    library=library,
    flash=False,
    metering_mode='',
    drive_mode='',
    shooting_mode='',
)
PhotoFile.objects.create(
    photo=photo,
    path='/data/photos/checkerboard.jpg',
    mimetype='image/jpeg',
    bytes=7194,
    width=640,
    height=448,
    file_modified_at=timezone.now(),
)
photo.thumbnailed_version = 1
photo.save()

print(str(photo.id))
`)
    checkerboardPhotoId = result.trim()
  })

  test.afterAll(async () => {
    // Cleanup the checkerboard photo
    runDjangoCommand(`
from photonix.photos.models import Photo, PhotoFile
from photonix.accounts.models import User
from photonix.photos.models import LibraryUser

try:
    user = User.objects.get(username='${TEST_USER.username}')
    library = LibraryUser.objects.filter(user=user).first()
    if library:
        PhotoFile.objects.filter(photo__library=library.library).delete()
        Photo.objects.filter(library=library.library).delete()
except User.DoesNotExist:
    pass
`)
    cleanupTestUser()
  })

  test.beforeEach(async ({ context }) => {
    await context.clearCookies()
  })

  test('tiles align with reference ImageOverlay', async ({ page }) => {
    await login(page)

    console.log(`Navigating to photo: ${checkerboardPhotoId}`)

    // Navigate directly to the checkerboard photo
    await page.goto(`/photo/${checkerboardPhotoId}`)

    // Wait for the page to fully load
    await page.waitForLoadState('networkidle')
    console.log(`Current URL: ${page.url()}`)

    // Wait for the photo viewer to be visible (ImageViewer initially)
    const viewer = page.getByTestId('photo-viewer').first()
    await expect(viewer).toBeVisible({ timeout: 15000 })

    // Collect tile requests to verify tiles are being loaded
    const tileRequests: string[] = []
    page.on('request', (request) => {
      const url = request.url()
      if (url.includes('/thumbnailer/tile/')) {
        tileRequests.push(url)
      }
    })

    // Wait for initial image to load
    await page.waitForTimeout(1500)

    // Get the viewer's bounding box for zoom
    const box = await viewer.boundingBox()
    if (!box) {
      throw new Error('Could not get viewer bounding box')
    }

    const centerX = box.x + box.width / 2
    const centerY = box.y + box.height / 2

    // Zoom in with scroll wheel to trigger tile mode
    // The threshold is TILE_ZOOM_THRESHOLD = 2, so we need to zoom past 2x
    await page.mouse.move(centerX, centerY)
    for (let i = 0; i < 10; i++) {
      await page.mouse.wheel(0, -150)
      await page.waitForTimeout(100)
    }

    // Wait for tiles to load
    await page.waitForTimeout(5000)

    // Take a screenshot for analysis
    const screenshot = await page.screenshot({
      path: 'test-results/tile-zoom-checkerboard.png',
      fullPage: false,
    })

    // Screenshot should be captured successfully
    expect(screenshot).toBeTruthy()

    // Log tile requests for debugging
    console.log(`Tile requests made: ${tileRequests.length}`)
    for (const url of tileRequests) {
      console.log(`  ${url}`)
    }

    // Verify tiles were requested (means we zoomed past threshold into tile mode)
    expect(tileRequests.length).toBeGreaterThan(0)

    // The screenshot should show:
    // 1. The checkerboard with tiles loaded (from tile layer)
    // 2. A semi-transparent reference overlay (ImageOverlay at 50% opacity)
    // 3. If tiles align correctly, the two layers should perfectly overlap
    // 4. If misaligned, you'll see a "ghost" effect where the layers don't match
    // 5. Squares should be SQUARE, not stretched/distorted
  })

  test('scroll wheel zoom works and squares remain square', async ({ page }) => {
    await login(page)

    // Navigate directly to the checkerboard photo
    await page.goto(`/photo/${checkerboardPhotoId}`)

    // Wait for the photo viewer to be visible
    const viewer = page.getByTestId('photo-viewer').first()
    await expect(viewer).toBeVisible({ timeout: 10000 })

    // Wait for image to fully load
    await page.waitForTimeout(1500)

    // Take a screenshot before zoom
    await page.screenshot({
      path: 'test-results/tile-zoom-before.png',
      fullPage: false,
    })

    // Get the viewer's bounding box
    const box = await viewer.boundingBox()
    if (!box) {
      throw new Error('Could not get viewer bounding box')
    }

    const centerX = box.x + box.width / 2
    const centerY = box.y + box.height / 2

    // Move mouse to center
    await page.mouse.move(centerX, centerY)

    // Zoom in with scroll wheel (negative deltaY = zoom in)
    for (let i = 0; i < 5; i++) {
      await page.mouse.wheel(0, -150)
      await page.waitForTimeout(200)
    }

    // Wait for zoom animation to complete
    await page.waitForTimeout(1000)

    // Take screenshot after zoom
    await page.screenshot({
      path: 'test-results/tile-zoom-scroll-checkerboard.png',
      fullPage: false,
    })

    // Verify the zoom happened by checking that we can see less of the image
    // (the zoomed view should show fewer squares than the original)
    // This is a visual test - the screenshots will be compared manually
    // The key verification is that squares remain square after zoom

    // The test passes if:
    // 1. No errors during zoom
    // 2. Screenshots are captured for manual verification
    // 3. The checkerboard squares should still be square (not stretched)
  })

  test('smooth transition from ImageViewer to TileViewer', async ({ page }) => {
    await login(page)

    // Navigate directly to the checkerboard photo
    await page.goto(`/photo/${checkerboardPhotoId}`)

    // Wait for the photo viewer to be visible
    const viewer = page.getByTestId('photo-viewer').first()
    await expect(viewer).toBeVisible({ timeout: 15000 })

    // Wait for image to fully load
    await page.waitForTimeout(1500)

    // Get the viewer's bounding box
    const box = await viewer.boundingBox()
    if (!box) {
      throw new Error('Could not get viewer bounding box')
    }

    const centerX = box.x + box.width / 2
    const centerY = box.y + box.height / 2

    // Move mouse to center
    await page.mouse.move(centerX, centerY)

    // Take screenshot before any zoom (ImageViewer at scale 1)
    await page.screenshot({
      path: 'test-results/transition-1-initial.png',
      fullPage: false,
    })

    // Zoom in slowly with wheel, taking screenshots at each step
    // TILE_ZOOM_THRESHOLD is 2, so we need to zoom past that to trigger transition
    for (let i = 1; i <= 8; i++) {
      await page.mouse.wheel(0, -100) // Smaller increments for smoother test
      await page.waitForTimeout(300)
      await page.screenshot({
        path: `test-results/transition-2-zoom-step-${i}.png`,
        fullPage: false,
      })
    }

    // Wait for tiles to load
    await page.waitForTimeout(1000)

    // Take final screenshot after transition
    await page.screenshot({
      path: 'test-results/transition-3-after-tiles.png',
      fullPage: false,
    })

    // The test verifies visually that:
    // 1. The image doesn't suddenly shrink when switching from ImageViewer to TileViewer
    // 2. The transition appears smooth - image stays approximately the same size
    // 3. The zoom level continues seamlessly from where ImageViewer left off
  })
})

// A photo kept in object storage can only be zoomed to the resolution of its
// 3840 px working copy until "Load original" fetches the original. These tests
// need no bucket: the remote photo is a database row marked verified ('V') with
// its working copy already in the derivative cache, and "fetching" the original
// is done by dropping the file into the originals cache the way the storage
// processor would.
const REMOTE_WIDTH = 8000
const REMOTE_HEIGHT = 6000
const WORKING_COPY_PX = 3840

const SEED_REMOTE_PHOTOS = `
import os
from PIL import Image
from django.conf import settings
from django.utils import timezone
from photonix.accounts.models import User
from photonix.photos.models import Photo, PhotoFile, LibraryUser
from photonix.photos.utils.thumbnails import get_thumbnail_path
from photonix.storage.library import original_cache_path

user = User.objects.get(username='${TEST_USER.username}')
library = LibraryUser.objects.filter(user=user).first().library

def checkerboard(width, height, square):
    im = Image.new('RGB', (width, height), (255, 255, 255))
    black = Image.new('RGB', (square, square), (0, 0, 0))
    for y in range(0, height, square * 2):
        for x in range(0, width, square * 2):
            im.paste(black, (x, y))
            im.paste(black, (x + square, y + square))
    return im

def make_photo(path, width, height, state):
    photo = Photo.objects.create(library=library, flash=False, metering_mode='', drive_mode='', shooting_mode='')
    pf = PhotoFile.objects.create(photo=photo, path=path, mimetype='image/jpeg', bytes=1, width=width, height=height,
                                  file_modified_at=timezone.now(), storage_state=state)
    photo.thumbnailed_version = 1
    photo.save()
    return photo, pf

# Remote: 8000x6000 original that is not on this machine, working copy cached
photo, pf = make_photo('/data/photos/e2e-remote-large.jpg', ${REMOTE_WIDTH}, ${REMOTE_HEIGHT}, 'V')
for size, square in ((${WORKING_COPY_PX}, 160), (1920, 80), (256, 12)):
    side = (size, size * ${REMOTE_HEIGHT} // ${REMOTE_WIDTH})
    checkerboard(side[0], side[1], square).save(
        get_thumbnail_path(pf.id, size, size, 'cover' if size == 256 else 'contain', 50 if size == 256 else 75), 'JPEG', quality=80)
staged = '/tmp/e2e-remote-original-' + str(pf.id) + '.jpg'
checkerboard(${REMOTE_WIDTH}, ${REMOTE_HEIGHT}, 400).save(staged, 'JPEG', quality=80)
PhotoFile.objects.filter(pk=pf.pk).update(bytes=os.path.getsize(staged))

# Local: nothing to load, however large (the file is small, its recorded size
# is larger than the 3840 working copy so a wrongly applied cap would show)
local_photo, _ = make_photo('/data/photos/checkerboard.jpg', ${REMOTE_WIDTH}, ${REMOTE_HEIGHT}, 'L')
print(str(photo.id) + ' ' + str(local_photo.id))
`

const DROP_REMOTE_ORIGINAL = (photoId: string) => `
import os, shutil
from photonix.photos.models import Photo
from photonix.storage.library import original_cache_path

pf = Photo.objects.get(id='${photoId}').base_file
dest = original_cache_path(pf)
dest.parent.mkdir(parents=True, exist_ok=True)
shutil.copy('/tmp/e2e-remote-original-' + str(pf.id) + '.jpg', str(dest) + '.part')
os.replace(str(dest) + '.part', str(dest))
print('dropped')
`

const CLEAN_REMOTE_PHOTOS = `
import glob, os, shutil
from django.conf import settings
from photonix.accounts.models import User
from photonix.photos.models import Photo, PhotoFile, LibraryUser, Task
from photonix.storage.library import original_cache_path

try:
    user = User.objects.get(username='${TEST_USER.username}')
    library = LibraryUser.objects.filter(user=user).first().library
    for pf in PhotoFile.objects.filter(photo__library=library, storage_state='V'):
        for path in glob.glob(str(settings.THUMBNAIL_ROOT) + '/photofile/*/' + str(pf.id) + '.jpg'):
            os.remove(path)
        for path in glob.glob(str(original_cache_path(pf)) + '*') + glob.glob('/tmp/e2e-remote-original-' + str(pf.id) + '*'):
            os.remove(path)
    Task.objects.filter(library=library, type__in=['load_original', 'fetch_original']).delete()
    PhotoFile.objects.filter(photo__library=library).delete()
    Photo.objects.filter(library=library).delete()
except User.DoesNotExist:
    pass
`

// What the tiles on screen say about the zoom limit: the side of the whole
// tile grid, in screen pixels, and the deepest tile level requested so far
async function tileGridSize(page: Page): Promise<number> {
  return page.evaluate(() => {
    const tiles = Array.from(
      document.querySelectorAll<HTMLImageElement>('img[src*="/thumbnailer/tile/"]')
    )
    let grid = 0
    for (const tile of tiles) {
      const level = Number(tile.getAttribute('src')!.match(/\/tile\/[^/]+\/(\d+)\//)![1])
      grid = Math.max(grid, tile.getBoundingClientRect().width * Math.pow(2, level))
    }
    return grid
  })
}

async function zoomFully(page: Page, viewport: Locator) {
  const box = (await viewport.boundingBox())!
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
  for (let i = 0; i < 40; i++) {
    await page.mouse.wheel(0, -150)
    await page.waitForTimeout(40)
  }
  // Tiles load after the zoom has been still for a moment
  await page.waitForTimeout(1500)
}

test.describe.serial('Zoom cap and Load original', () => {
  let remotePhotoId: string
  let localPhotoId: string

  test.beforeAll(async () => {
    setupTestUser()
    ;[remotePhotoId, localPhotoId] = runDjangoCommand(SEED_REMOTE_PHOTOS).trim().split(' ')
  })

  test.afterAll(async () => {
    runDjangoCommand(CLEAN_REMOTE_PHOTOS)
    cleanupTestUser()
  })

  test.beforeEach(async ({ context }) => {
    await context.clearCookies()
  })

  test('a remote photo stops zooming at its working copy and loading the original lifts the limit', async ({ page }) => {
    const tileRequests: string[] = []
    page.on('request', (request) => {
      if (request.url().includes('/thumbnailer/tile/')) tileRequests.push(request.url())
    })

    await login(page)
    await page.goto(`/photo/${remotePhotoId}`)
    const viewer = page.getByTestId('photo-viewer').first()
    await expect(viewer).toBeVisible({ timeout: 15000 })
    await page.waitForTimeout(1500)

    const button = page.getByTestId('load-original')
    await expect(button).toBeVisible()
    await expect(button).toContainText('Load original')
    await expect(button).toHaveAttribute('aria-label', 'Load original')
    await expect(button).toHaveAttribute('title', 'Fetch the full-resolution file for deeper zoom')

    // Zoom as far as it goes: the tile grid is no bigger than the working copy
    await zoomFully(page, viewer)
    expect(tileRequests.length).toBeGreaterThan(0)
    const cappedGrid = await tileGridSize(page)
    expect(cappedGrid).toBeGreaterThan(WORKING_COPY_PX * 0.95)
    expect(cappedGrid).toBeLessThanOrEqual(WORKING_COPY_PX * 1.02)
    const cappedLevels = tileRequests.map((url) => Number(url.match(/\/tile\/[^/]+\/(\d+)\//)![1]))
    expect(Math.max(...cappedLevels)).toBe(Math.ceil(Math.log2(WORKING_COPY_PX / 256)))
    expect(tileRequests.every((url) => !url.includes('&v='))).toBe(true)

    // Load original: the first answer is "still working" (the storage
    // processor is not involved: nothing is queued that could fail in a seeded
    // library with no bucket), then the file lands in the cache and the next
    // ask is answered from it
    let intercepted = false
    await page.route(/\/graphql/, async (route) => {
      const body = route.request().postData() ?? ''
      if (body.includes('LoadOriginal') && !intercepted) {
        intercepted = true
        await route.fulfill({
          contentType: 'application/json',
          body: JSON.stringify({ data: { loadOriginal: { ok: true, pending: true, tileMaxDimension: WORKING_COPY_PX } } }),
        })
      } else {
        await route.continue()
      }
    })
    await button.click()
    await expect(button).toHaveText('Loading original…')
    await expect(button).toBeDisabled()
    // Determinism: execSync blocks the Node process, so the route handler
    // holding the second poll cannot run until the original is in the cache
    runDjangoCommand(DROP_REMOTE_ORIGINAL(remotePhotoId))
    await expect(button).toBeHidden({ timeout: 20000 })
    await expect(page.getByText("Couldn't load the original. Try again.")).toHaveCount(0)

    // Deeper zoom now works, from tiles carrying the cache-busting parameter
    tileRequests.length = 0
    await zoomFully(page, viewer)
    const deepGrid = await tileGridSize(page)
    expect(deepGrid).toBeGreaterThan(WORKING_COPY_PX * 2)
    expect(tileRequests.some((url) => url.includes('&v=1'))).toBe(true)
    const deepLevels = tileRequests.map((url) => Number(url.match(/\/tile\/[^/]+\/(\d+)\//)![1]))
    expect(Math.max(...deepLevels)).toBeGreaterThan(Math.ceil(Math.log2(WORKING_COPY_PX / 256)))
  })

  test('a failed load shows the toast and the button comes back', async ({ page }) => {
    // The original is gone from the cache again, and the server answers that
    // loading it failed (what it says when the storage processor's fetch fails)
    runDjangoCommand(`
from photonix.photos.models import Photo, Task
from photonix.storage.library import original_cache_path
pf = Photo.objects.get(id='${remotePhotoId}').base_file
p = original_cache_path(pf)
if p.exists():
    p.unlink()
Task.objects.filter(type='load_original', subject_id=pf.id).delete()
`)
    await login(page)
    await page.route(/\/graphql/, async (route) => {
      const body = route.request().postData() ?? ''
      if (body.includes('LoadOriginal')) {
        await route.fulfill({
          contentType: 'application/json',
          body: JSON.stringify({ data: { loadOriginal: { ok: false, pending: false, tileMaxDimension: WORKING_COPY_PX } } }),
        })
      } else {
        await route.continue()
      }
    })
    await page.goto(`/photo/${remotePhotoId}`)
    const button = page.getByTestId('load-original')
    await expect(button).toBeVisible({ timeout: 15000 })
    await button.click()
    await expect(page.getByText("Couldn't load the original. Try again.")).toBeVisible()
    await expect(button).toBeVisible()
    await expect(button).toHaveText('Load original')
    await expect(button).toBeEnabled()
  })

  test('downloading waits for the original instead of saving the preparing page', async ({ page }) => {
    // The original is on the server; only the first ask is answered "preparing".
    // (page.route doesn't see the download itself, so that part is real.)
    runDjangoCommand(DROP_REMOTE_ORIGINAL(remotePhotoId))
    let heads = 0
    await page.route(`**/download/${remotePhotoId}/`, async (route) => {
      heads += 1
      if (heads === 1) {
        await route.fulfill({ status: 202, contentType: 'text/html', body: '<p>Preparing your download</p>' })
      } else {
        await route.continue()
      }
    })
    await login(page)
    await page.goto(`/photo/${remotePhotoId}`)
    const button = page.getByTestId('download-original')
    await expect(button).toBeVisible({ timeout: 15000 })
    const downloading = page.waitForEvent('download')
    await button.click()
    await expect(button).toBeDisabled()
    const download = await downloading
    expect(heads).toBeGreaterThanOrEqual(2)
    expect(download.suggestedFilename()).toBe('e2e-remote-large.jpg')
    await expect(button).toBeEnabled()
  })

  test('a download that is not available shows a toast', async ({ page }) => {
    await page.route(`**/download/${remotePhotoId}/`, (route) => route.fulfill({ status: 503, body: 'no' }))
    await login(page)
    await page.goto(`/photo/${remotePhotoId}`)
    await page.getByTestId('download-original').click()
    await expect(page.getByText("Couldn't download the original. Try again in a few minutes.")).toBeVisible()
    await expect(page.getByTestId('download-original')).toBeEnabled()
  })

  test('a local photo never shows the button, however large', async ({ page }) => {
    await login(page)
    const dimension = page.waitForResponse(
      async (response) =>
        response.url().includes('/graphql') &&
        (response.request().postData() ?? '').includes('tileMaxDimension') &&
        (await response.text()).includes(`"tileMaxDimension":${REMOTE_WIDTH}`)
    )
    await page.goto(`/photo/${localPhotoId}`)
    await expect(page.getByTestId('photo-viewer').first()).toBeVisible({ timeout: 15000 })
    await dimension
    await page.waitForTimeout(1000)
    await expect(page.getByTestId('load-original')).toHaveCount(0)
  })

  test('the toolbar fits a phone with the Load original button showing', async ({ page }) => {
    runDjangoCommand(`
from photonix.photos.models import Photo
from photonix.storage.library import original_cache_path
p = original_cache_path(Photo.objects.get(id='${remotePhotoId}').base_file)
if p.exists():
    p.unlink()
`)
    await page.setViewportSize({ width: 375, height: 812 })
    await login(page)
    await page.goto(`/photo/${remotePhotoId}`)
    const button = page.getByTestId('load-original')
    await expect(button).toBeVisible({ timeout: 15000 })
    await expect(button).toHaveAttribute('aria-label', 'Load original')
    const toolbar = page.getByTestId('photo-toolbar')
    const buttons = toolbar.locator('button, a')
    const count = await buttons.count()
    expect(count).toBeGreaterThan(4)
    for (let i = 0; i < count; i++) {
      const box = (await buttons.nth(i).boundingBox())!
      expect(box.x).toBeGreaterThanOrEqual(0)
      expect(box.x + box.width).toBeLessThanOrEqual(375)
    }
    const labelBox = (await button.boundingBox())!
    expect(labelBox.width).toBeLessThan(60)
  })

  test('swiping away while the original loads leaves the new photo alone', async ({ page }) => {
    runDjangoCommand(`
from photonix.photos.models import Photo
from photonix.storage.library import original_cache_path
p = original_cache_path(Photo.objects.get(id='${remotePhotoId}').base_file)
if p.exists():
    p.unlink()
`)
    await login(page)
    // Still working until the original is dropped into the cache below
    let landed = false
    await page.route(/\/graphql/, async (route) => {
      const body = route.request().postData() ?? ''
      if (body.includes('LoadOriginal') && !landed) {
        await route.fulfill({
          contentType: 'application/json',
          body: JSON.stringify({ data: { loadOriginal: { ok: true, pending: true, tileMaxDimension: WORKING_COPY_PX } } }),
        })
      } else {
        await route.continue()
      }
    })
    await page.goto('/')
    const thumbnail = page.getByTestId(`thumbnail-${remotePhotoId}`)
    await expect(thumbnail).toBeVisible({ timeout: 15000 })
    await thumbnail.click()
    await expect(page).toHaveURL(`/photo/${remotePhotoId}`, { timeout: 10000 })
    const button = page.getByTestId('load-original')
    await expect(button).toBeVisible({ timeout: 15000 })
    await button.click()
    await expect(button).toBeDisabled()

    // From here on, record what the page asks the server for
    const sent: { loadOriginal: string[]; getPhoto: string[]; deleted: string[] } = {
      loadOriginal: [], getPhoto: [], deleted: [],
    }
    let recording = false
    page.on('request', (request) => {
      if (!recording || !request.url().includes('/graphql')) return
      const body = request.postData() ?? ''
      let parsed: { operationName?: string; variables?: Record<string, string> } = {}
      try { parsed = JSON.parse(body) } catch { /* not JSON */ }
      const op = parsed.operationName ?? ''
      if (body.includes('LoadOriginal')) sent.loadOriginal.push(parsed.variables?.photoId ?? '')
      if (op === 'GetPhoto' || /query\s+GetPhoto/.test(body)) sent.getPhoto.push(parsed.variables?.id ?? '')
    })
    // Delete is answered "not ok" so nothing is removed; only its target matters
    await page.route(/\/graphql/, async (route) => {
      const body = route.request().postData() ?? ''
      if (body.includes('SetPhotosDeleted')) {
        sent.deleted.push(String(JSON.parse(body).variables?.photoIds ?? ''))
        await route.fulfill({
          contentType: 'application/json',
          body: JSON.stringify({ data: { setPhotosDeleted: { ok: false } } }),
        })
      } else {
        await route.fallback()
      }
    })
    await page.keyboard.press('ArrowRight')
    await page.waitForTimeout(800)
    if (page.url().includes(remotePhotoId)) await page.keyboard.press('ArrowLeft')
    await expect(page).toHaveURL(`/photo/${localPhotoId}`, { timeout: 5000 })
    recording = true

    // The remote photo's load now finishes (its original lands in the cache)
    runDjangoCommand(DROP_REMOTE_ORIGINAL(remotePhotoId))
    landed = true
    await page.waitForTimeout(4000)
    await expect(page).toHaveURL(`/photo/${localPhotoId}`)
    await expect(page.getByTestId('load-original')).toHaveCount(0)
    await expect(page.getByText("Couldn't load the original. Try again.")).toHaveCount(0)

    // The abandoned load sent no more asks, and the remote photo was not
    // refetched (which would leave it as the current photo's data)
    expect(sent.loadOriginal.filter((id) => id === remotePhotoId)).toHaveLength(0)
    expect(sent.getPhoto.filter((id) => id === remotePhotoId)).toHaveLength(0)
    // The photo the actions target is the swiped-to one
    page.once('dialog', (dialog) => void dialog.accept())
    await page.getByTestId('delete-photo').click()
    await expect.poll(() => sent.deleted).toEqual([localPhotoId])
  })
})
