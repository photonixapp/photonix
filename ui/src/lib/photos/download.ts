const DOWNLOAD_POLL_MS = 2000
// About ten minutes: an original in object storage can be gigabytes
const DOWNLOAD_MAX_POLLS = 300

/**
 * Download an original once the server has it.
 *
 * The original of a photo in object storage may first have to be fetched and
 * decrypted: until then the server answers 202 with a "preparing" page, which a
 * plain download link would save as the file. So ask with HEAD until it is ready.
 *
 * Resolves without downloading if `isCancelled` turns true; throws if the
 * original can't be had.
 */
export async function downloadOriginal(url: string, isCancelled: () => boolean): Promise<void> {
  for (let attempt = 0; attempt < DOWNLOAD_MAX_POLLS; attempt++) {
    const response = await fetch(url, { method: 'HEAD', cache: 'no-store' })
    if (isCancelled()) return
    if (!response.ok) throw new Error(`download failed: ${response.status}`)
    if (response.status !== 202) {
      const link = document.createElement('a')
      link.href = url
      link.download = ''
      document.body.appendChild(link)
      link.click()
      link.remove()
      return
    }
    await new Promise((resolve) => setTimeout(resolve, DOWNLOAD_POLL_MS))
    if (isCancelled()) return
  }
  throw new Error('download timed out')
}
