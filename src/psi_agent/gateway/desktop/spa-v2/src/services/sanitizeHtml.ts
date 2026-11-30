/**
 * Allowlist for HTML that `renderMd` and the SVG preview insert into the page.
 *
 * Markdown's own tags (and the table toolbar we build) stay. Raw tags from the
 * source are escaped before this pass; this is the second gate so a renderer
 * bug cannot leave a script, an event handler, or a `javascript:` URL behind.
 */

const MARKDOWN_TAGS = new Set([
  'a',
  'blockquote',
  'br',
  'button',
  'code',
  'del',
  'div',
  'em',
  'h1',
  'h2',
  'h3',
  'h4',
  'h5',
  'h6',
  'hr',
  'img',
  'input',
  'li',
  'ol',
  'p',
  'pre',
  'span',
  'strong',
  'table',
  'tbody',
  'td',
  'th',
  'thead',
  'tr',
  'ul',
  'svg',
  'rect',
  'path',
  'polyline',
  'line',
])

const SVG_PREVIEW_TAGS = new Set([
  'svg',
  'g',
  'path',
  'rect',
  'circle',
  'ellipse',
  'line',
  'polyline',
  'polygon',
  'text',
  'tspan',
  'defs',
  'title',
  'desc',
  'use',
])

const ALLOWED_ATTRS = new Set([
  'class',
  'title',
  'role',
  'aria-label',
  'aria-hidden',
  'type',
  'disabled',
  'checked',
  'href',
  'target',
  'rel',
  'src',
  'alt',
  'align',
  'data-md-table',
  'data-table-action',
  'xmlns',
  'width',
  'height',
  'viewbox',
  'fill',
  'stroke',
  'stroke-width',
  'stroke-linecap',
  'stroke-linejoin',
  'points',
  'x',
  'y',
  'x1',
  'y1',
  'x2',
  'y2',
  'rx',
  'ry',
  'd',
  // SVG geometry and presentation. Names are lowercase because stripAttrs
  // lowercases before the lookup. No `style` (inline CSS can carry url()), no
  // `id` (an inlined id can shadow an element id of the app), no xlink:*.
  'cx',
  'cy',
  'r',
  'transform',
  'opacity',
  'fill-opacity',
  'fill-rule',
  'clip-rule',
  'stroke-opacity',
  'stroke-dasharray',
  'stroke-dashoffset',
  'stroke-miterlimit',
  'font-family',
  'font-size',
  'font-style',
  'font-weight',
  'text-anchor',
  'dominant-baseline',
  'dx',
  'dy',
  'preserveaspectratio',
])

// Paint attributes may hold url(...). Only a same-document fragment is allowed.
const PAINT_ATTRS = new Set(['fill', 'stroke'])

/**
 * Allowlist check for fill/stroke. A backslash (CSS escape such as `u\72l(`) or
 * a comment opener (`u/**\/rl(`) can spell `url(` without the literal text, so
 * either one rejects the value: no real paint value needs them. After that the
 * function name can only be written literally, and every `url(` must point at
 * `#fragment`.
 */
function paintValueAllowed(value: string): boolean {
  if (value.includes('\\') || value.includes('/*')) return false
  for (const m of value.matchAll(/url\s*\(\s*['"]?\s*(.?)/gi)) {
    if (m[1] !== '#') return false
  }
  return true
}

const URL_ATTRS = new Set(['href', 'src', 'xlink:href'])

export function safeUrl(value: string): boolean {
  const compact = value.trim().replace(/[\u0000-\u001F\s]+/g, '')
  const lower = compact.toLowerCase()
  return !lower.startsWith('javascript:') && !lower.startsWith('vbscript:') && !lower.startsWith('data:')
}

// Control characters, and format characters that render as nothing (soft
// hyphen, zero-width, bidi controls, word joiner, BOM). A real fragment id needs
// none of them.
const HIDDEN_CHARS = /[\u0000-\u001F\u007F-\u009F\u00AD\u200B-\u200F\u202A-\u202E\u2060-\u206F\uFEFF]/
// The leading/trailing whitespace a URL parser strips (ASCII only, as in the
// URL spec); anything else at the ends stays and fails the checks below.
const ASCII_WS = /^[\t\n\f\r ]+|[\t\n\f\r ]+$/g

/**
 * `<use>` fetches and renders whatever its href points at, so only a reference
 * into this document is kept: `#id`. ASCII whitespace at both ends is trimmed
 * and the trimmed value is what stays on the element. Returns null to drop the
 * attribute: any other URL (absolute, protocol-relative, path, relative file),
 * any control or invisible character or inner whitespace (dropped, not cleaned
 * up), and a bare `#`, which names no element.
 */
function useHrefFragment(value: string): string | null {
  const trimmed = value.replace(ASCII_WS, '')
  if (HIDDEN_CHARS.test(trimmed) || /\s/.test(trimmed)) return null
  if (!trimmed.startsWith('#') || trimmed.length < 2) return null
  return trimmed
}

function stripAttrs(el: Element): void {
  // Lowercased on purpose: the XML parser keeps `<USE>` as a separate element,
  // but the HTML reparse after innerHTML turns it back into a live <use>.
  const isUse = el.tagName.toLowerCase() === 'use'
  for (const attr of [...el.attributes]) {
    const name = attr.name.toLowerCase()
    if (name.startsWith('on') || !ALLOWED_ATTRS.has(name)) {
      el.removeAttribute(attr.name)
      continue
    }
    // xlink:href is not in ALLOWED_ATTRS and is already gone by here. It is named
    // so that adding it to the allowlist later cannot skip this check.
    if (isUse && (name === 'href' || name === 'xlink:href')) {
      const fragment = useHrefFragment(attr.value)
      if (fragment === null) el.removeAttribute(attr.name)
      else if (fragment !== attr.value) el.setAttribute(attr.name, fragment)
      continue
    }
    if (URL_ATTRS.has(name) && !safeUrl(attr.value)) {
      el.removeAttribute(attr.name)
      continue
    }
    if (PAINT_ATTRS.has(name) && !paintValueAllowed(attr.value)) {
      el.removeAttribute(attr.name)
    }
  }
  if (el.tagName.toLowerCase() === 'input' && el.getAttribute('type')?.toLowerCase() !== 'checkbox') {
    el.remove()
  }
}

function dropDangerous(root: ParentNode): void {
  // querySelector reaches SVG-namespace <script>, which a .children walk misses.
  root.querySelectorAll(
    'script, style, iframe, object, embed, link, meta, base, form, foreignObject, noscript, template',
  ).forEach((el) => el.remove())
}

function scrub(parent: Node, allowed: Set<string>): void {
  for (const child of [...parent.childNodes]) {
    if (child.nodeType !== Node.ELEMENT_NODE) {
      // The XML tree can hold processing instructions, comments and CDATA. They
      // serialize as `<?x>` / `<![CDATA[x>`, which the HTML parser closes at the
      // first `>`, so the rest becomes live markup after innerHTML. Keep text only.
      if (allowed === SVG_PREVIEW_TAGS && child.nodeType !== Node.TEXT_NODE) child.remove()
      continue
    }
    const el = child as Element
    const tag = el.tagName.toLowerCase()
    if (!allowed.has(tag)) {
      scrub(el, allowed)
      el.replaceWith(...el.childNodes)
      continue
    }
    stripAttrs(el)
    // The fragment is not in the document, so isConnected is false and would
    // skip every nested handler. Depth 1 still looks clean because stripAttrs
    // runs on the element itself.
    scrub(el, allowed)
  }
}

function parseInactive(html: string, allowed: Set<string>): ParentNode {
  // DOMParser does not run scripts while parsing. ``template.innerHTML`` plus
  // adopting ``template.content`` can activate inert markup before the scrub.
  if (allowed === SVG_PREVIEW_TAGS) {
    const doc = new DOMParser().parseFromString(html, 'image/svg+xml')
    if (doc.querySelector('parsererror')) return doc.createElement('svg')
    return doc.documentElement
  }
  return new DOMParser().parseFromString(html, 'text/html').body
}

function sanitizeFragment(html: string, allowed: Set<string>): string {
  const root = parseInactive(html, allowed)
  dropDangerous(root)
  scrub(root, allowed)
  if (root instanceof Element && allowed === SVG_PREVIEW_TAGS) {
    // scrub() only visits children, so the root gets the same rules here. A root
    // outside the allowlist is dropped and only its scrubbed children are kept.
    if (!allowed.has(root.tagName.toLowerCase())) return root.innerHTML
    stripAttrs(root)
    return root.outerHTML
  }
  return (root as Element).innerHTML
}

/** Allowlist for one Markdown render. Math placeholders must already be split out. */
export function sanitizeMdHtml(html: string): string {
  return sanitizeFragment(html, MARKDOWN_TAGS)
}

/** SVG file preview. Drawing tags stay; script and event handlers do not. */
export function sanitizePreviewSvg(svg: string): string {
  return sanitizeFragment(svg, SVG_PREVIEW_TAGS)
}
