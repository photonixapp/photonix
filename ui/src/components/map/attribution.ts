function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

function clean(node: Node): string {
  if (node.nodeType === Node.TEXT_NODE) return escapeHtml(node.textContent ?? '')
  if (!(node instanceof Element)) return ''
  if (node.tagName === 'SCRIPT' || node.tagName === 'STYLE') return ''

  const inner = Array.from(node.childNodes, clean).join('')
  const href = node.tagName === 'A' ? node.getAttribute('href') : null
  if (!href || !/^https?:\/\//i.test(href)) return inner
  return `<a href="${escapeHtml(href)}" target="_blank" rel="noopener">${inner}</a>`
}

// Leaflet renders attribution as HTML: keep the text and web links, drop all
// other markup.
export function sanitizeAttribution(html: string): string {
  // A DOMParser document is inert: nothing in it runs or loads.
  return clean(new DOMParser().parseFromString(html, 'text/html').body)
}
