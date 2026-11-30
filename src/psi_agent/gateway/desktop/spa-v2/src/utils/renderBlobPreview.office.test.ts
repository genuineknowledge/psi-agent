/**
 * @vitest-environment jsdom
 *
 * Inventory: the docx and pptx preview libraries insert markup into the page
 * themselves, without going through renderMd or sanitizePreviewSvg. These tests
 * build tiny packages with JSZip (already installed as a dependency of
 * docx-preview) and look at what lands in the host element.
 */
import JSZip from 'jszip'
import { describe, expect, it } from 'vitest'
import { renderBlobPreview } from './renderBlobPreview'

const LABELS = { unsupported: 'unsupported', partial: 'partial', svgUnsafe: 'svg unsafe' }

const REL = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
const PKG_REL = 'http://schemas.openxmlformats.org/package/2006/relationships'
const XML = '<?xml version="1.0" encoding="UTF-8"?>'

function rels(body: string): string {
  return `${XML}<Relationships xmlns="${PKG_REL}">${body}</Relationships>`
}

async function docxBase64(withAltChunk: boolean): Promise<string> {
  const zip = new JSZip()
  zip.file(
    '[Content_Types].xml',
    `${XML}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">`
      + '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
      + '<Default Extension="xml" ContentType="application/xml"/>'
      + '<Default Extension="html" ContentType="text/html"/>'
      + '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
      + '</Types>',
  )
  zip.file('_rels/.rels', rels(`<Relationship Id="rId1" Type="${REL}/officeDocument" Target="word/document.xml"/>`))
  zip.file(
    'word/_rels/document.xml.rels',
    rels(withAltChunk ? `<Relationship Id="rId9" Type="${REL}/aFChunk" Target="afchunk.html"/>` : ''),
  )
  zip.file('word/afchunk.html', '<html><body><img src=x onerror="parent.__pwn=1"><script>parent.__pwn=2</script>hi</body></html>')
  zip.file(
    'word/document.xml',
    `${XML}<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:r="${REL}">`
      + '<w:body><w:p><w:r><w:t>plain text</w:t></w:r></w:p>'
      + (withAltChunk ? '<w:altChunk r:id="rId9"/>' : '')
      + '</w:body></w:document>',
  )
  return zip.generateAsync({ type: 'base64' })
}

const NS =
  'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
  + `xmlns:r="${REL}" xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"`
const TREE =
  '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>'

async function pptxBase64(textXml: string): Promise<string> {
  const zip = new JSZip()
  const pml = 'application/vnd.openxmlformats-officedocument.presentationml'
  zip.file(
    '[Content_Types].xml',
    `${XML}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">`
      + '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
      + '<Default Extension="xml" ContentType="application/xml"/>'
      + `<Override PartName="/ppt/presentation.xml" ContentType="${pml}.presentation.main+xml"/>`
      + `<Override PartName="/ppt/slides/slide1.xml" ContentType="${pml}.slide+xml"/>`
      + `<Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="${pml}.slideLayout+xml"/>`
      + `<Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="${pml}.slideMaster+xml"/>`
      + '</Types>',
  )
  zip.file('_rels/.rels', rels(`<Relationship Id="rId1" Type="${REL}/officeDocument" Target="ppt/presentation.xml"/>`))
  zip.file(
    'ppt/presentation.xml',
    `${XML}<p:presentation ${NS}><p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>`
      + '<p:sldIdLst><p:sldId id="256" r:id="rId2"/></p:sldIdLst><p:sldSz cx="9144000" cy="6858000"/><p:defaultTextStyle/></p:presentation>',
  )
  zip.file(
    'ppt/_rels/presentation.xml.rels',
    rels(
      `<Relationship Id="rId1" Type="${REL}/slideMaster" Target="slideMasters/slideMaster1.xml"/>`
        + `<Relationship Id="rId2" Type="${REL}/slide" Target="slides/slide1.xml"/>`,
    ),
  )
  zip.file(
    'ppt/slideMasters/slideMaster1.xml',
    `${XML}<p:sldMaster ${NS}><p:cSld><p:spTree>${TREE}</p:spTree></p:cSld>`
      + '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst></p:sldMaster>',
  )
  zip.file(
    'ppt/slideMasters/_rels/slideMaster1.xml.rels',
    rels(`<Relationship Id="rId1" Type="${REL}/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>`),
  )
  zip.file(
    'ppt/slideLayouts/slideLayout1.xml',
    `${XML}<p:sldLayout ${NS}><p:cSld><p:spTree>${TREE}</p:spTree></p:cSld></p:sldLayout>`,
  )
  zip.file(
    'ppt/slideLayouts/_rels/slideLayout1.xml.rels',
    rels(`<Relationship Id="rId1" Type="${REL}/slideMaster" Target="../slideMasters/slideMaster1.xml"/>`),
  )
  zip.file(
    'ppt/slides/_rels/slide1.xml.rels',
    rels(`<Relationship Id="rId1" Type="${REL}/slideLayout" Target="../slideLayouts/slideLayout1.xml"/>`),
  )
  zip.file(
    'ppt/slides/slide1.xml',
    `${XML}<p:sld ${NS}><p:cSld><p:spTree>${TREE}<p:sp>`
      + '<p:nvSpPr><p:cNvPr id="2" name="t"/><p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>'
      + '<p:spPr><a:xfrm><a:off x="100000" y="100000"/><a:ext cx="5000000" cy="1000000"/></a:xfrm>'
      + '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr>'
      + `<p:txBody><a:bodyPr/><a:p><a:r><a:rPr lang="en-US"/><a:t>${textXml}</a:t></a:r></a:p></p:txBody>`
      + '</p:sp></p:spTree></p:cSld></p:sld>',
  )
  return zip.generateAsync({ type: 'base64' })
}

async function render(name: string, data: string): Promise<HTMLElement> {
  const host = document.createElement('div')
  document.body.append(host)
  const handle = await renderBlobPreview(host, { name, data }, LABELS)
  expect(handle.error).toBeUndefined()
  return host
}

/**
 * HTML splits an attribute's token list on ASCII whitespace only (tab, line
 * feed, form feed, carriage return, space) and compares keyword tokens ASCII
 * case-insensitively. JavaScript's `\s` also matches no-break space, em space,
 * U+2028 and others, and `toLowerCase()` folds non-ASCII letters, so neither is
 * used here: a token such as `allow-scripts<NBSP>allow-same-origin` is ONE
 * unrecognised token to a browser and grants nothing.
 */
const HTML_ASCII_WHITESPACE = /[\t\n\f\r ]+/

function asciiLowercase(value: string): string {
  return value.replace(/[A-Z]+/g, (run) => run.toLowerCase())
}

function sandboxTokens(value: string): Set<string> {
  return new Set(value.split(HTML_ASCII_WHITESPACE).filter(Boolean).map(asciiLowercase))
}

/**
 * A frame is effectively isolated when it is absent (not in the list at all) or
 * when its sandbox attribute exists and does not grant BOTH allow-scripts and
 * allow-same-origin: that pair lets the framed document remove its own sandbox
 * and act as the page. A missing sandbox attribute means no isolation.
 */
function isEffectivelyIsolated(frame: Element): boolean {
  const sandbox = frame.getAttribute('sandbox')
  if (sandbox === null) return false
  const tokens = sandboxTokens(sandbox)
  return !(tokens.has('allow-scripts') && tokens.has('allow-same-origin'))
}

function unisolatedFrames(host: ParentNode): Element[] {
  return [...host.querySelectorAll('iframe')].filter((f) => !isEffectivelyIsolated(f))
}

describe('docx preview: ordinary content', () => {
  it('renders the paragraph text and creates no iframe', async () => {
    const host = await render('a.docx', await docxBase64(false))
    expect(host.querySelector('.docx-wrapper article p')?.textContent).toBe('plain text')
    expect(host.querySelectorAll('iframe')).toHaveLength(0)
    expect(unisolatedFrames(host)).toHaveLength(0)
  })
})

describe('docx preview: the isolation detector can fail', () => {
  function frameWith(attrs: Record<string, string>): HTMLElement {
    const box = document.createElement('div')
    const frame = document.createElement('iframe')
    for (const [k, v] of Object.entries(attrs)) frame.setAttribute(k, v)
    box.append(frame)
    return box
  }

  it('control: no sandbox attribute is not isolated', () => {
    expect(unisolatedFrames(frameWith({ srcdoc: 'x' }))).toHaveLength(1)
  })

  it('control: allow-scripts together with allow-same-origin is not isolated', () => {
    expect(unisolatedFrames(frameWith({ sandbox: 'allow-scripts allow-same-origin' }))).toHaveLength(1)
    expect(unisolatedFrames(frameWith({ sandbox: 'allow-same-origin allow-scripts allow-forms' }))).toHaveLength(1)
  })

  it('control: token names are ASCII case-insensitive (upper and mixed case are not isolated)', () => {
    expect(unisolatedFrames(frameWith({ sandbox: 'ALLOW-SCRIPTS allow-same-origin' }))).toHaveLength(1)
    expect(unisolatedFrames(frameWith({ sandbox: 'Allow-Scripts ALLOW-SAME-ORIGIN' }))).toHaveLength(1)
    expect(unisolatedFrames(frameWith({ sandbox: 'allow-scripts ALLOW-SAME-ORIGIN' }))).toHaveLength(1)
  })

  it('control: every HTML whitespace separator splits tokens (tab, LF, FF, CR, runs, edges)', () => {
    for (const sep of ['\t', '\n', '\f', '\r', '  ', ' \t\n ']) {
      const value = ` allow-scripts${sep}allow-same-origin\n`
      expect(unisolatedFrames(frameWith({ sandbox: value })), JSON.stringify(value)).toHaveLength(1)
    }
  })

  it('control: a non-ASCII whitespace separator makes ONE unrecognised token, which is isolated', () => {
    // No-break space, en/em space, line separator, vertical tab and BOM are not
    // HTML whitespace, so a browser sees a single unknown token and grants nothing.
    for (const sep of ['\u00a0', '\u2002', '\u2003', '\u2028', '\u000b', '\ufeff']) {
      const value = `allow-scripts${sep}allow-same-origin`
      expect(unisolatedFrames(frameWith({ sandbox: value })), JSON.stringify(value)).toHaveLength(0)
    }
  })

  it('control: a non-ASCII whitespace separator next to a real one does not hide a real pair', () => {
    const value = 'allow-forms\u00a0allow-popups allow-scripts allow-same-origin'
    expect(unisolatedFrames(frameWith({ sandbox: value }))).toHaveLength(1)
  })

  it('control: an empty sandbox is isolated', () => {
    expect(unisolatedFrames(frameWith({ sandbox: '' }))).toHaveLength(0)
  })

  it('control: allow-scripts alone, or allow-same-origin alone, is still isolated', () => {
    expect(unisolatedFrames(frameWith({ sandbox: 'allow-scripts' }))).toHaveLength(0)
    expect(unisolatedFrames(frameWith({ sandbox: 'allow-same-origin' }))).toHaveLength(0)
  })

  it('control: no frame at all is isolated', () => {
    expect(unisolatedFrames(document.createElement('div'))).toHaveLength(0)
  })
})

describe('docx altChunk does not become an unsandboxed srcdoc iframe', () => {
  // docx-preview renders <w:altChunk> as <iframe srcdoc=...> when
  // renderAltChunks is true (its default); renderBlobPreview passes false. A
  // srcdoc iframe without sandbox is same-origin with the app. The assertion is
  // the isolation invariant, not "the iframe exists", so sandboxing instead of
  // dropping would also pass. Execution of the chunk's script was not checked in
  // a browser.
  it('leaves no frame without effective isolation in the preview', async () => {
    const host = await render('a.docx', await docxBase64(true))
    expect(unisolatedFrames(host)).toHaveLength(0)
  })
})

describe('pptx preview: slide text stays text', () => {
  const MARKUP = '&lt;img src=x onerror=&quot;window.__pwn=1&quot;&gt;'

  it('renders ordinary slide text in a span', async () => {
    const host = await render('a.pptx', await pptxBase64('hello deck'))
    const spans = [...host.querySelectorAll('.pptx-preview-wrapper p span')].map((s) => s.textContent)
    expect(spans).toContain('hello deck')
  })

  it('does not turn markup-looking slide text into elements', async () => {
    const host = await render('a.pptx', await pptxBase64(MARKUP))
    expect(host.querySelectorAll('img')).toHaveLength(0)
    const spans = [...host.querySelectorAll('.pptx-preview-wrapper p span')].map((s) => s.textContent)
    expect(spans).toContain('<img src=x onerror="window.__pwn=1">')
  })

  it('control: assigning the same string to innerHTML does create the element', () => {
    const span = document.createElement('span')
    span.innerHTML = '<img src=x onerror="window.__pwn=1">'
    expect(span.querySelectorAll('img')).toHaveLength(1)
  })
})
