import { test, expect, Page } from '@playwright/test'
import {
  TEST_USER,
  setupTestUser,
  cleanupTestUser,
  login,
  createTestPhotos,
  cleanupTestPhotos,
  runDjangoCommand,
} from './test-utils'

// Map providers are stubbed throughout, so these tests need no network.
const DEFAULT_STYLE_URL = 'https://tiles.openfreemap.org/styles/dark'
const BLANK_TILE = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==',
  'base64'
)
const STUB_STYLE = {
  version: 8,
  sources: {},
  layers: [
    { id: 'background', type: 'background', paint: { 'background-color': '#111' } },
  ],
}

// Headless Chromium has no WebGL on machines without a GPU unless its software
// renderer is allowed. Where that renderer doesn't work, use the GPU instead:
// E2E_WEBGL_ARGS="--use-gl=angle --use-angle=gl-egl --ignore-gpu-blocklist"
const webglArgs = process.env.E2E_WEBGL_ARGS ?? '--enable-unsafe-swiftshader'
test.use({ launchOptions: { args: webglArgs.split(' ') } })

let testPhotoIds: string[] = []

// Answers every request to the two tile hosts and records their URLs
async function stubTiles(page: Page, style: object = STUB_STYLE): Promise<string[]> {
  const requests: string[] = []
  await page.route(/^https:\/\/tiles\.(openfreemap\.org|example\.test)\//, (route) => {
    const url = route.request().url()
    requests.push(url)
    const headers = { 'access-control-allow-origin': '*' }
    return url.endsWith('.png')
      ? route.fulfill({ body: BLANK_TILE, contentType: 'image/png', headers })
      : route.fulfill({ json: style, headers })
  })
  return requests
}

// Stands in for MAP_TILES_URL and MAP_TILES_ATTRIBUTION on the server
async function overrideMapTiles(page: Page, url: string, attribution: string) {
  await page.route('**/graphql', async (route) => {
    const body = route.request().postData() ?? ''
    if (!body.includes('query Environment')) return route.fallback()
    const response = await route.fetch()
    const json = await response.json()
    json.data.environment.mapTilesUrl = url
    json.data.environment.mapTilesAttribution = attribution
    await route.fulfill({ response, json })
  })
}

async function openMap(page: Page) {
  await login(page)
  // Not page.goto: reloading right after signing in can sign the user out (#532)
  await page.getByRole('link', { name: 'Map', exact: true }).click()
  await expect(page.getByTestId('map-page')).toBeVisible({ timeout: 10000 })
}

const markers = (page: Page) =>
  page.locator('.leaflet-photo-icon, .leaflet-photo-cluster')

test.describe.serial('Map', () => {
  test.beforeAll(async () => {
    setupTestUser()
    testPhotoIds = createTestPhotos(TEST_USER.username, 3)
    const ids = testPhotoIds.map((id) => `'${id}'`).join(',')
    runDjangoCommand(`
from photonix.photos.models import Photo
Photo.objects.filter(id__in=[${ids}]).update(latitude=51.5, longitude=-0.12)
`)
  })

  test.afterAll(async () => {
    cleanupTestPhotos()
    cleanupTestUser()
  })

  test.beforeEach(async ({ context }) => {
    await context.clearCookies()
  })

  test('draws the default OpenFreeMap style with markers and attribution', async ({ page }) => {
    const requests = await stubTiles(page)
    await openMap(page)

    await expect(page.locator('.maplibregl-canvas')).toBeVisible({ timeout: 15000 })
    await expect(markers(page).first()).toBeVisible()
    expect(requests).toContain(DEFAULT_STYLE_URL)

    const credit = page.locator('.leaflet-control-attribution')
    await expect(credit).toContainText('OpenFreeMap © OpenMapTiles Data from OpenStreetMap')
  })

  test('shows a compact credit on the photo info mini map', async ({ page }) => {
    await stubTiles(page)
    await login(page)
    await page.getByTestId(`thumbnail-${testPhotoIds[0]}`).click()
    await expect(page).toHaveURL(`/photo/${testPhotoIds[0]}`)
    // The shortcut only works once the photo page is ready
    await expect(page.getByTestId('photo-carousel')).toBeVisible({ timeout: 10000 })
    await page.keyboard.press('i')

    const sidebar = page.getByTestId('photo-info-sidebar')
    await expect(sidebar.locator('.leaflet-pin-icon')).toBeVisible({ timeout: 10000 })
    await expect(sidebar.locator('.maplibregl-canvas')).toBeVisible({ timeout: 15000 })
    const credit = sidebar.locator('.leaflet-control-attribution')
    await expect(credit).toContainText('OpenStreetMap')
    await expect(credit).not.toContainText('Leaflet')

    // Closing the sidebar tears the map down
    const errors: Error[] = []
    page.on('pageerror', (error) => errors.push(error))
    await page.keyboard.press('i')
    await expect(page.locator('.maplibregl-canvas')).toHaveCount(0)
    expect(errors).toEqual([])
  })

  test('uses a raster tile override and strips markup from its attribution', async ({ page }) => {
    const requests = await stubTiles(page)
    await overrideMapTiles(
      page,
      'https://tiles.example.test/{z}/{x}/{y}.png',
      'Tiles by <a href="https://example.test">Example</a> <img src="x" class="injected">'
    )
    await openMap(page)

    await expect(page.locator('img.leaflet-tile').first()).toBeAttached({ timeout: 10000 })
    await expect(markers(page).first()).toBeVisible()
    expect(requests.some((url) => url.endsWith('.png'))).toBe(true)
    expect(requests).not.toContain(DEFAULT_STYLE_URL)

    const credit = page.locator('.leaflet-control-attribution')
    await expect(credit.getByRole('link', { name: 'Example' })).toHaveAttribute(
      'href',
      'https://example.test'
    )
    await expect(credit.locator('.injected')).toHaveCount(0)
  })

  test('keeps the page working when the raster override is unusable', async ({ page }) => {
    const requests = await stubTiles(page)
    await overrideMapTiles(page, 'https://tiles.example.test/{z}/{x}/{y}.{ext}', '')
    await openMap(page)

    await expect(markers(page).first()).toBeVisible({ timeout: 10000 })
    expect(requests).toEqual([])
  })

  test("uses a style override and the style's own attribution", async ({ page }) => {
    const styleUrl = 'https://tiles.example.test/style.json'
    const requests = await stubTiles(page, {
      ...STUB_STYLE,
      sources: {
        stub: {
          type: 'geojson',
          data: { type: 'FeatureCollection', features: [] },
          attribution: 'Stub style credit',
        },
      },
    })
    await overrideMapTiles(page, styleUrl, '')
    await openMap(page)

    await expect(page.locator('.leaflet-control-attribution')).toContainText(
      'Stub style credit',
      { timeout: 15000 }
    )
    expect(requests).toContain(styleUrl)
    expect(requests).not.toContain(DEFAULT_STYLE_URL)
  })

  test('keeps the markers usable without WebGL', async ({ page }) => {
    await page.addInitScript(() => {
      const getContext = HTMLCanvasElement.prototype.getContext
      HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, ...args: unknown[]) {
        if (String(args[0]).startsWith('webgl')) return null
        return Reflect.apply(getContext, this, args)
      } as typeof getContext
    })
    const errors: Error[] = []
    page.on('pageerror', (error) => errors.push(error))
    await stubTiles(page)
    await openMap(page)

    await expect(markers(page).first()).toBeVisible({ timeout: 10000 })
    await page.locator('.leaflet-control-zoom-in').click()
    await expect(page.locator('.maplibregl-canvas')).toHaveCount(0)

    await markers(page).first().click()
    expect(errors).toEqual([])
  })
})
