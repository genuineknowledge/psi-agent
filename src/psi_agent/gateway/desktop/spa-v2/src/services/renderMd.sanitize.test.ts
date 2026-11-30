/**
 * @vitest-environment jsdom
 *
 * Pasted markup must not survive as an element, an event handler, or a
 * javascript: URL. Ordinary Markdown, the table toolbar, and KaTeX stay.
 */
import { describe, expect, it } from 'vitest'
import { renderMd } from './renderMd'
import { sanitizePreviewSvg } from './sanitizeHtml'

function elements(html: string): ParentNode {
  const root = document.createElement('div')
  root.innerHTML = html
  return root
}

describe('renderMd allowlist', () => {
  it('keeps ordinary markdown and drops a script element', () => {
    const html = renderMd('hello **there**\n\n<script>alert(1)</script>')
    const root = elements(html)
    expect(root.querySelector('script')).toBeNull()
    expect(root.querySelector('strong')?.textContent).toBe('there')
    expect(root.textContent).toContain('hello')
    expect(html).not.toContain('<script')
  })

  it('does not leave an element with an event-handler attribute', () => {
    const html = renderMd('<img src="x" onerror="alert(1)">')
    const root = elements(html)
    expect(root.querySelector('img')).toBeNull()
    for (const el of root.querySelectorAll('*')) {
      for (const attr of el.attributes) {
        expect(attr.name.toLowerCase().startsWith('on')).toBe(false)
      }
    }
  })

  it('does not keep a javascript: link', () => {
    const html = renderMd('[click](javascript:alert(1))')
    const root = elements(html)
    expect(root.querySelector('a')).toBeNull()
    expect(html.toLowerCase()).not.toContain('javascript:')
    expect(root.textContent).toContain('click')
  })

  it('keeps an ordinary link and the table toolbar', () => {
    const html = renderMd('[docs](https://example.com)\n\n| a | b |\n| --- | --- |\n| 1 | 2 |')
    const root = elements(html)
    const link = root.querySelector('a')
    expect(link?.getAttribute('href')).toBe('https://example.com')
    expect(link?.getAttribute('target')).toBe('_blank')
    expect(root.querySelector('.md-table-card button[data-table-action="copy"]')).not.toBeNull()
  })

  it('still renders KaTeX after the allowlist', () => {
    const html = renderMd('before $a$ after')
    expect(html).toContain('katex')
    expect(html).toContain('before')
    expect(html).toContain('after')
  })
})

describe('sanitizePreviewSvg', () => {
  it('keeps a drawing element and drops a script', () => {
    const html = sanitizePreviewSvg('<svg><script>alert(1)</script><rect width="4" height="4" /></svg>')
    const root = elements(html)
    expect(root.querySelector('script')).toBeNull()
    expect(root.querySelector('rect')).not.toBeNull()
    expect(html).not.toContain('<script')
  })

  it('drops event handlers nested two levels under an allowed tag', () => {
    const html = sanitizePreviewSvg(
      '<svg><g onclick="alert(1)"><rect onmouseover="alert(2)" width="4" height="4" /></g></svg>',
    )
    expect(html).not.toMatch(/on\w+=/i)
    expect(elements(html).querySelector('rect')).not.toBeNull()
  })

  it('does not create a template or run a script while parsing an svg', () => {
    const created: string[] = []
    const original = document.createElement.bind(document)
    document.createElement = ((tag: string, options?: ElementCreationOptions) => {
      created.push(String(tag).toLowerCase())
      return original(tag, options)
    }) as typeof document.createElement
    const canary = { fired: false }
    ;(window as unknown as { __f1Canary: () => void }).__f1Canary = () => {
      canary.fired = true
    }
    try {
      const html = sanitizePreviewSvg(
        '<svg><script>window.__f1Canary()</script><rect width="4" height="4" /></svg>',
      )
      expect(created).not.toContain('template')
      expect(canary.fired).toBe(false)
      expect(html.toLowerCase()).not.toContain('<script')
      expect(elements(html).querySelector('rect')).not.toBeNull()
    } finally {
      document.createElement = original
    }
  })
})

// ---------------------------------------------------------------------------
// The allowlist must still render ordinary content.
//
// Each positive check lives in a helper, and a "control" test feeds the helper
// the output an over-eager sanitizer would produce. If the helper cannot fail,
// the positive test proves nothing.
// ---------------------------------------------------------------------------

function expectOrdinaryTable(html: string): void {
  const root = elements(html)
  const table = root.querySelector('table')
  expect(table).not.toBeNull()
  const heads = [...root.querySelectorAll('thead th')].map((c) => c.textContent)
  const cells = [...root.querySelectorAll('tbody td')].map((c) => c.textContent)
  expect(heads).toEqual(['name', 'qty'])
  expect(cells).toEqual(['apple', '3'])
  expect(root.querySelector('tbody td strong')?.textContent).toBe('apple')
}

function expectToolbarAttributes(html: string): void {
  const root = elements(html)
  expect(root.querySelector('div.md-table-card')?.hasAttribute('data-md-table')).toBe(true)
  const actions = [...root.querySelectorAll('button[data-table-action]')].map((b) =>
    b.getAttribute('data-table-action'),
  )
  expect(actions).toEqual(['copy', 'download'])
}

function expectOrdinaryLink(html: string): void {
  const link = elements(html).querySelector('a')
  expect(link?.getAttribute('href')).toBe('https://example.com/report.pdf?v=1')
  expect(link?.getAttribute('target')).toBe('_blank')
  expect(link?.getAttribute('rel')).toBe('noopener noreferrer')
  expect(link?.textContent).toBe('report')
}

const TABLE_MD = '| name | qty |\n| --- | --- |\n| **apple** | 3 |'

describe('ordinary Markdown content survives the allowlist', () => {
  it('renders a GFM table with the right cell text', () => {
    expectOrdinaryTable(renderMd(TABLE_MD))
  })

  it('keeps the data- attributes the table toolbar click handler reads', () => {
    expectToolbarAttributes(renderMd(TABLE_MD))
  })

  it('keeps href, target and rel on an https link', () => {
    expectOrdinaryLink(renderMd('[report](https://example.com/report.pdf?v=1)'))
  })

  it('keeps src and alt on an https image', () => {
    const img = elements(renderMd('![logo](https://example.com/logo.png)')).querySelector('img')
    expect(img?.getAttribute('src')).toBe('https://example.com/logo.png')
    expect(img?.getAttribute('alt')).toBe('logo')
  })

  it('control: the table helper rejects what a strip-everything sanitizer would return', () => {
    expect(() => expectOrdinaryTable('<p>name qty apple 3</p>')).toThrow()
    expect(() => expectOrdinaryTable('<table><tr><td>apple</td></tr></table>')).toThrow()
  })

  it('control: the toolbar helper rejects buttons with their data- attributes removed', () => {
    expect(() =>
      expectToolbarAttributes('<div class="md-table-card"><button>copy</button></div>'),
    ).toThrow()
  })

  it('control: the link helper rejects a link with target and rel removed', () => {
    expect(() =>
      expectOrdinaryLink('<a href="https://example.com/report.pdf?v=1">report</a>'),
    ).toThrow()
  })
})

describe('sanitizePreviewSvg keeps ordinary drawings', () => {
  const ORDINARY =
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="24" height="24">'
    + '<path d="M0 0L4 4" fill="none" stroke="#000" stroke-width="2"/>'
    + '<rect x="1" y="1" width="4" height="4" fill="red"/></svg>'

  function expectOrdinaryDrawing(html: string): void {
    const root = elements(html)
    const path = root.querySelector('path')
    const rect = root.querySelector('rect')
    expect(root.querySelector('svg')?.getAttribute('viewBox')).toBe('0 0 24 24')
    expect(path?.getAttribute('d')).toBe('M0 0L4 4')
    expect(path?.getAttribute('stroke')).toBe('#000')
    expect(rect?.getAttribute('width')).toBe('4')
    expect(rect?.getAttribute('fill')).toBe('red')
  }

  it('keeps an ordinary path and rect with their geometry attributes', () => {
    expectOrdinaryDrawing(sanitizePreviewSvg(ORDINARY))
  })

  it('drops foreignObject together with the onerror inside it, and keeps the sibling rect', () => {
    const html = sanitizePreviewSvg(
      '<svg xmlns="http://www.w3.org/2000/svg">'
      + '<foreignObject width="10" height="10">'
      + '<img xmlns="http://www.w3.org/1999/xhtml" src="x" onerror="alert(1)"/>'
      + '<div xmlns="http://www.w3.org/1999/xhtml">inside-foreign-object</div>'
      + '</foreignObject><rect width="4" height="4"/></svg>',
    )
    expect(html.toLowerCase()).not.toContain('foreignobject')
    expect(html).not.toContain('onerror')
    // scrub() alone would unwrap foreignObject and keep this text; only the
    // dropDangerous pass removes it, so this line pins that second gate.
    expect(html).not.toContain('inside-foreign-object')
    expect(elements(html).querySelector('img')).toBeNull()
    expect(elements(html).querySelector('rect')?.getAttribute('width')).toBe('4')
  })

  it('control: the drawing helper rejects geometry stripped of its attributes', () => {
    expect(() =>
      expectOrdinaryDrawing('<svg xmlns="http://www.w3.org/2000/svg"><path/><rect/></svg>'),
    ).toThrow()
  })

  it('control: a handler on a child element is removed (the check can see handlers)', () => {
    const html = sanitizePreviewSvg(
      '<svg xmlns="http://www.w3.org/2000/svg"><rect onload="alert(1)" width="4" height="4"/></svg>',
    )
    expect(elements(html).querySelector('rect')?.hasAttribute('onload')).toBe(false)
  })
})

// ---------------------------------------------------------------------------
// Attribute scrubbing on the root element. jsdom does not run inline handlers, so these tests pin that the
// attribute does not survive into the markup that is inserted.
// ---------------------------------------------------------------------------

describe('sanitizePreviewSvg scrubs the root <svg> attributes', () => {
  // scrub() visits children only, so sanitizeFragment() runs stripAttrs() on the
  // root itself. renderBlobPreview assigns the result to frame.innerHTML.
  it('removes an onload handler from the root svg element', () => {
    const host = document.createElement('div')
    host.innerHTML = sanitizePreviewSvg(
      '<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)" width="4"><rect width="4" height="4"/></svg>',
    )
    expect(host.querySelector('svg')?.hasAttribute('onload')).toBe(false)
  })

  it('removes an onclick handler from the root svg element', () => {
    const host = document.createElement('div')
    host.innerHTML = sanitizePreviewSvg(
      '<svg xmlns="http://www.w3.org/2000/svg" onclick="alert(1)"><rect width="4" height="4"/></svg>',
    )
    expect(host.querySelector('svg')?.hasAttribute('onclick')).toBe(false)
  })

  it('control: the same handler on a nested <g> is removed', () => {
    const host = document.createElement('div')
    host.innerHTML = sanitizePreviewSvg(
      '<svg xmlns="http://www.w3.org/2000/svg"><g onload="alert(1)"><rect width="4" height="4"/></g></svg>',
    )
    expect(host.querySelector('g')?.hasAttribute('onload')).toBe(false)
  })
})

describe('the SVG preview allowlist keeps the attributes that give shapes their size', () => {
  // SVG_PREVIEW_TAGS keeps <circle>, <ellipse> and <g>, so ALLOWED_ATTRS must
  // keep cx, cy, r and transform or an ordinary circle renders with no radius.
  it('keeps cx, cy and r on a circle', () => {
    const html = sanitizePreviewSvg(
      '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><circle cx="5" cy="5" r="4" fill="blue"/></svg>',
    )
    const circle = elements(html).querySelector('circle')
    expect(circle?.getAttribute('r')).toBe('4')
    expect(circle?.getAttribute('cx')).toBe('5')
    expect(circle?.getAttribute('cy')).toBe('5')
  })

  it('keeps transform on a group', () => {
    const html = sanitizePreviewSvg(
      '<svg xmlns="http://www.w3.org/2000/svg"><g transform="translate(1 1)"><rect width="2" height="2"/></g></svg>',
    )
    expect(elements(html).querySelector('g')?.getAttribute('transform')).toBe('translate(1 1)')
  })

  it('control: the circle keeps fill and the ellipse keeps rx (the check reads real output)', () => {
    const html = sanitizePreviewSvg(
      '<svg xmlns="http://www.w3.org/2000/svg"><circle cx="5" cy="5" r="4" fill="blue"/><ellipse rx="3" ry="2"/></svg>',
    )
    const root = elements(html)
    expect(root.querySelector('circle')?.getAttribute('fill')).toBe('blue')
    expect(root.querySelector('ellipse')?.getAttribute('rx')).toBe('3')
  })
})

describe('sanitizePreviewSvg: geometry attributes stay, injection vectors do not', () => {
  it('drops style, id and an external url() paint, keeps a same-document gradient reference', () => {
    const html = sanitizePreviewSvg(
      '<svg xmlns="http://www.w3.org/2000/svg" style="background:url(http://x/y)" id="app-root">' +
        '<rect width="4" height="4" fill="url(http://evil/x)" stroke="url(#g)" style="fill:url(http://evil/x)"/></svg>',
    )
    const root = elements(html)
    expect(root.querySelector('svg')?.hasAttribute('style')).toBe(false)
    expect(root.querySelector('svg')?.hasAttribute('id')).toBe(false)
    const rect = root.querySelector('rect')
    expect(rect?.hasAttribute('style')).toBe(false)
    expect(rect?.hasAttribute('fill')).toBe(false)
    expect(rect?.getAttribute('stroke')).toBe('url(#g)')
  })

  it('keeps ordinary presentation attributes and still drops xlink:href with a javascript: URL', () => {
    const html = sanitizePreviewSvg(
      '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">' +
        '<use xlink:href="javascript:alert(1)" opacity="0.5"/><text font-size="12" text-anchor="middle">a</text></svg>',
    )
    const root = elements(html)
    expect(root.querySelector('use')?.getAttribute('opacity')).toBe('0.5')
    expect(root.querySelector('use')?.getAttribute('xlink:href')).toBeNull()
    expect(root.querySelector('text')?.getAttribute('text-anchor')).toBe('middle')
  })
})

describe('sanitizePreviewSvg: non-element nodes do not survive the reparse', () => {
  // The XML tree can hold processing instructions, comments and CDATA. Their
  // serialization (`<?t a>`, `<![CDATA[x>`) is a bogus comment that the HTML
  // parser closes at the first `>`, so markup after it becomes a live element
  // once the output is assigned to innerHTML.
  const NS = 'xmlns="http://www.w3.org/2000/svg"'

  it('drops a processing instruction whose data carries an <img>', () => {
    const html = sanitizePreviewSvg(`<svg ${NS}><?t a><img src=x onerror=alert(1)> ?><rect width="4" height="4"/></svg>`)
    const root = elements(html)
    expect(root.querySelector('img')).toBeNull()
    expect(html).not.toContain('<?')
    expect(html).not.toContain('onerror')
    expect(root.querySelector('rect')).not.toBeNull()
  })

  it('drops a CDATA section whose text carries an <img>', () => {
    const html = sanitizePreviewSvg(
      `<svg ${NS}><text><![CDATA[x><img src=x onerror=alert(1)]]></text><rect width="4" height="4"/></svg>`,
    )
    const root = elements(html)
    expect(root.querySelector('img')).toBeNull()
    expect(html).not.toContain('CDATA')
    expect(html).not.toContain('onerror')
    expect(root.querySelector('rect')).not.toBeNull()
  })

  it('drops comments', () => {
    const html = sanitizePreviewSvg(`<svg ${NS}><!--x><img src=x onerror=alert(1)>--><rect width="4" height="4"/></svg>`)
    expect(html).not.toContain('<!--')
    expect(html).not.toContain('onerror')
    expect(elements(html).querySelector('img')).toBeNull()
  })

  it('drops a processing instruction and a comment outside the root element', () => {
    const html = sanitizePreviewSvg(`<?t a><img src=x onerror=alert(1)> ?><!--c--><svg ${NS}><rect width="4" height="4"/></svg>`)
    expect(html.startsWith('<svg')).toBe(true)
    expect(elements(html).querySelector('img')).toBeNull()
  })

  it('control: text content and elements next to the removed nodes are kept', () => {
    const html = sanitizePreviewSvg(`<svg ${NS}><text>hello<!--c--> world</text></svg>`)
    expect(elements(html).querySelector('text')?.textContent).toBe('hello world')
  })
})

describe('sanitizePreviewSvg: paint url() accepts only a same-document fragment', () => {
  const NS = 'xmlns="http://www.w3.org/2000/svg"'
  const fillAfter = (value: string): string | null => {
    const attr = value.replace(/"/g, '&quot;')
    const html = sanitizePreviewSvg(`<svg ${NS}><rect width="4" height="4" fill="${attr}"/></svg>`)
    return elements(html).querySelector('rect')?.getAttribute('fill') ?? null
  }

  it.each([
    ['plain external', 'url(http://evil/x)'],
    ['mixed case', 'URL(http://evil/x)'],
    ['css-escaped r', 'u\\72l(http://evil/x)'],
    ['css-escaped u with terminator space', '\\75 rl(http://evil/x)'],
    ['css-escaped u, six digits', '\\000075rl(http://evil/x)'],
    ['comment inside the name', 'u/**/rl(http://evil/x)'],
    ['comment after the name', 'url/**/(http://evil/x)'],
    ['escaped paren', 'url\\28 http://evil/x)'],
    ['backslash anywhere', 'red\\'],
    ['comment alone', 'red/*x*/'],
    ['fragment plus external fallback', 'url(#g) url(http://evil/x)'],
    ['quoted external', 'url("http://evil/x")'],
    ['empty url', 'url()'],
    ['data url', 'url(data:image/svg+xml;base64,AAAA)'],
  ])('removes %s', (_label, value) => {
    expect(fillAfter(value)).toBeNull()
  })

  it.each([
    ['fragment', 'url(#g)'],
    ['fragment with spaces', 'url( #g )'],
    ['quoted fragment', "url('#g')"],
    ['fragment with fallback colour', 'url(#g) red'],
    ['plain colour', 'blue'],
    ['hex colour', '#00ff00'],
    ['rgb()', 'rgb(1, 2, 3)'],
    ['none', 'none'],
  ])('keeps %s', (_label, value) => {
    expect(fillAfter(value)).toBe(value)
  })
})

describe('sanitizePreviewSvg: <use> may only reference this document', () => {
  // `<use>` fetches and renders what its href points at. Only `#id` stays. The
  // value goes into the XML source as written (raw text or a character
  // reference); the assertions read the attribute off the reparsed DOM.
  const NS = 'xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"'

  function useAfter(attrs: string): Element | null {
    return elements(
      sanitizePreviewSvg(`<svg ${NS}><defs><rect id="a" width="4" height="4"/></defs><use ${attrs} x="1"/></svg>`),
    ).querySelector('use')
  }

  function hrefNames(el: Element | null): string[] {
    return [...(el?.attributes ?? [])].map((a) => a.name.toLowerCase()).filter((n) => n.endsWith('href'))
  }

  it.each([
    ['an external URL', 'https://evil.example/x.svg#a'],
    ['an external URL with an uppercase scheme', 'HTTPS://evil.example/x.svg#a'],
    ['a protocol-relative URL', '//evil.example/x.svg#a'],
    ['a same-origin absolute path', '/x.svg#a'],
    ['a relative file', 'x.svg#a'],
    ['a dot-relative file', './x.svg#a'],
    ['a parent-relative file', '../x.svg#a'],
    ['a data: URL', 'data:image/svg+xml,%3Csvg%3E#a'],
    ['a bare #', '#'],
    ['a bare # with spaces around it', '  #  '],
    ['an empty value', ''],
    ['an external URL after leading spaces', '   https://evil.example/x.svg#a'],
    ['an external URL after a tab', '&#x9;https://evil.example/x.svg#a'],
    ['a protocol-relative URL after a newline', '&#xA;//evil.example/x.svg#a'],
    ['a fragment with an embedded tab', '#a&#x9;b'],
    ['a fragment with an embedded newline', '#a&#xA;b'],
    ['a fragment with an inner space', '#a b'],
    ['a fragment led by a zero-width space', '&#x200B;#a'],
    ['a fragment ending in a zero-width space', '#a&#x200B;'],
    ['a fragment led by a BOM', '&#xFEFF;#a'],
    ['a fragment with a bidi override', '#&#x202E;a'],
    ['a fragment with a C1 control', '#a&#x85;'],
    ['a fragment with DEL', '#a&#x7F;'],
    ['a fragment led by a non-breaking space', '&#xA0;#a'],
  ])('removes href holding %s and keeps the element', (_label, value) => {
    const use = useAfter(`href="${value}"`)
    expect(use).not.toBeNull()
    expect(hrefNames(use)).toEqual([])
    expect(use?.getAttribute('x')).toBe('1')
  })

  it('parser rejection (not coverage of the href check): a NUL or C0 reference makes the file unparseable', () => {
    // U+0000 and U+0001 are not legal XML, so DOMParser rejects the file before
    // stripAttrs runs and nothing of it is returned. This stays green without
    // the <use> href check; it only pins what the parser does with such input.
    for (const ref of ['&#x0;', '&#x1;']) {
      const html = sanitizePreviewSvg(`<svg ${NS}><use href="${ref}https://evil.example/x.svg#a"/></svg>`)
      expect(elements(html).querySelector('[href]')).toBeNull()
      expect(html).not.toContain('evil.example')
    }
  })

  it.each([
    ['a plain fragment', '#a', '#a'],
    ['a fragment with spaces at both ends (kept trimmed)', '  #a  ', '#a'],
    ['a fragment with tab, newline and CR at the ends (kept trimmed)', '&#x9;&#xA;#a&#xD;&#x9;', '#a'],
    ['a fragment with an uppercase id', '#Icon-A', '#Icon-A'],
  ])('keeps href holding %s', (_label, value, expected) => {
    const use = useAfter(`href="${value}"`)
    expect(use?.getAttribute('href')).toBe(expected)
    expect(hrefNames(use)).toEqual(['href'])
  })

  it.each([
    ['an external URL', 'https://evil.example/x.svg#a'],
    ['a same-origin path', '/x.svg#a'],
    ['a fragment', '#a'],
  ])('removes xlink:href holding %s', (_label, value) => {
    const use = useAfter(`xlink:href="${value}"`)
    expect(use).not.toBeNull()
    expect(hrefNames(use)).toEqual([])
  })

  it('checks an uppercase HREF attribute name the same way', () => {
    expect(hrefNames(useAfter('HREF="https://evil.example/x.svg#a"'))).toEqual([])
    expect(useAfter('HREF="#a"')?.getAttribute('href')).toBe('#a')
  })

  it('checks an uppercase <USE> element, which the HTML reparse turns into a live <use>', () => {
    const html = sanitizePreviewSvg(`<svg ${NS}><USE href="https://evil.example/x.svg#a"/></svg>`)
    expect(elements(html).querySelector('[href]')).toBeNull()
    expect(html).not.toContain('evil.example')
  })

  it('control: an href on a Markdown <a> is not limited to fragments', () => {
    // Shows the fragment-only rule applies to SVG <use> alone and leaves Markdown links as before.
    expect(elements(renderMd('[x](https://example.com/a)')).querySelector('a')?.getAttribute('href')).toBe(
      'https://example.com/a',
    )
  })
})
