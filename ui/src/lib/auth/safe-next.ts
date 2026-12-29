/**
 * The page to open after signing in. Only same-origin paths are honoured, as
 * the value comes from the address bar.
 */
export function safeNext(next: unknown): string {
  if (typeof next !== 'string' || next.length > 4000) return '/'
  // One leading slash only (`//host` and `/\host` leave the site) and no
  // control characters, which URL parsers silently drop
  // eslint-disable-next-line no-control-regex
  if (!/^\/(?![/\\])[^\x00-\x1f\x7f]*$/.test(next)) return '/'
  try {
    const path = decodeURIComponent(new URL(next, 'http://same.origin').pathname)
    // Would only bounce back here, or sign the user straight out again
    if (/^\/+(login|logout)(\/|$)/i.test(path)) return '/'
  } catch {
    return '/'
  }
  return next
}
