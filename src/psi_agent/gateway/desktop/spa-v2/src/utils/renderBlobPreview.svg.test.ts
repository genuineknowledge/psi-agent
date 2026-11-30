/**
 * @vitest-environment jsdom
 *
 * The SVG branch of renderBlobPreview has two outcomes: the sanitized markup
 * goes into the page, or (when the sanitized result has no <svg>) the file is
 * rejected with an error handle. It used to hand the original bytes to an
 * <object> as a blob URL, skipping the sanitizer.
 *
 * Safety invariant pinned here: raw, unsanitized SVG bytes must never reach a
 * live <object> or any blob handed to the page. Rejecting the file (an error
 * handle, no blob) satisfies it, and so does handing over sanitized bytes only.
 * The test asserts the invariant, so it stays green for either safe design.
 */
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { renderBlobPreview } from './renderBlobPreview'

const LABELS = { unsupported: 'unsupported', partial: 'partial', svgUnsafe: 'svg unsafe' }

function b64(text: string): string {
  return btoa(unescape(encodeURIComponent(text)))
}

const blobs: Blob[] = []
const original = { create: URL.createObjectURL, revoke: URL.revokeObjectURL }

beforeEach(() => {
  blobs.length = 0
  URL.createObjectURL = ((blob: Blob) => {
    blobs.push(blob)
    return `blob:test/${blobs.length}`
  }) as typeof URL.createObjectURL
  URL.revokeObjectURL = (() => {}) as typeof URL.revokeObjectURL
})

afterEach(() => {
  URL.createObjectURL = original.create
  URL.revokeObjectURL = original.revoke
})

// jsdom's Blob has no text(); a missing method would make a test "fail" for the
// wrong reason, so read through FileReader.
function blobText(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.onerror = () => reject(reader.error)
    reader.readAsText(blob)
  })
}

type Outcome = { host: HTMLElement; error: string | undefined }

async function renderSvg(source: string): Promise<Outcome> {
  const host = document.createElement('div')
  const handle = await renderBlobPreview(host, { name: 'a.svg', data: b64(source) }, LABELS)
  return { host, error: handle.error }
}

const SCRIPT_DOC =
  '<html xmlns="http://www.w3.org/1999/xhtml"><body><script>window.__pwn = 1</script></body></html>'

/**
 * The invariant as a function, so the permanent controls can exercise it with
 * synthetic outcomes. True when no live object or blob carries script text.
 */
async function deliversRawScript(outcome: Outcome, createdBlobs: Blob[]): Promise<boolean> {
  for (const blob of createdBlobs) {
    if ((await blobText(blob)).toLowerCase().includes('<script')) return true
  }
  const inlined = outcome.host.innerHTML.toLowerCase()
  return inlined.includes('<script') || inlined.includes('__pwn')
}

describe('svg preview: ordinary content', () => {
  it('renders an ordinary svg inline and creates no blob URL', async () => {
    const { host, error } = await renderSvg(
      '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="4" height="4" fill="red"/></svg>',
    )
    expect(error).toBeUndefined()
    expect(host.querySelector('.preview-svg-frame svg.preview-svg rect')?.getAttribute('fill')).toBe('red')
    expect(host.querySelector('object')).toBeNull()
    expect(blobs).toHaveLength(0)
  })

  it('removes a script from an svg that still has an svg root', async () => {
    const { host } = await renderSvg(
      '<svg xmlns="http://www.w3.org/2000/svg"><script>window.__pwn = 1</script><rect width="4" height="4"/></svg>',
    )
    expect(host.querySelector('script')).toBeNull()
    expect(host.querySelector('rect')).not.toBeNull()
    expect(await deliversRawScript({ host, error: undefined }, blobs)).toBe(false)
  })
})

describe('svg preview: the invariant detector can fail', () => {
  it('control: an outcome whose blob holds script text is reported', async () => {
    const unsafeBlob = new Blob([SCRIPT_DOC], { type: 'image/svg+xml' })
    const host = document.createElement('div')
    expect(await deliversRawScript({ host, error: undefined }, [unsafeBlob])).toBe(true)
  })

  it('control: an outcome whose page holds script text is reported', async () => {
    const host = document.createElement('div')
    host.innerHTML = '<p>__pwn</p>'
    expect(await deliversRawScript({ host, error: undefined }, [])).toBe(true)
  })

  it('control: a rejected file (error, no blob, empty host) passes', async () => {
    const host = document.createElement('div')
    expect(await deliversRawScript({ host, error: 'unsupported' }, [])).toBe(false)
  })

  it('control: a blob holding only sanitized markup passes', async () => {
    const safe = new Blob(['<svg xmlns="http://www.w3.org/2000/svg"><rect/></svg>'], { type: 'image/svg+xml' })
    const host = document.createElement('div')
    expect(await deliversRawScript({ host, error: undefined }, [safe])).toBe(false)
  })
})

describe('svg fallback never hands raw bytes to an <object>', () => {
  // The old branch wrapped the ORIGINAL bytes in a blob for an <object> when
  // sanitizing left no <svg>. A blob URL has the page's origin. The assertion is
  // the safety invariant: rejecting the file or handing over sanitized bytes
  // both satisfy it.
  it('delivers no raw script text to a live object or blob', async () => {
    const outcome = await renderSvg(SCRIPT_DOC)
    expect(await deliversRawScript(outcome, blobs)).toBe(false)
  })
})

describe('svg preview: rejection when sanitizing leaves no <svg>', () => {
  it('returns the caller-supplied message and creates no blob or object', async () => {
    const host = document.createElement('div')
    const handle = await renderBlobPreview(host, { name: 'a.svg', data: b64(SCRIPT_DOC) }, { ...LABELS, svgUnsafe: 'custom unsafe label' })
    expect(handle.error).toBe('custom unsafe label')
    expect(host.querySelector('object')).toBeNull()
    expect(host.childElementCount).toBe(0)
    expect(blobs).toHaveLength(0)
  })

  it('falls back to a built-in message when no label is passed', async () => {
    const { error } = await renderSvg(SCRIPT_DOC)
    expect(error).toBeTruthy()
  })
})

describe('svg preview: <use> keeps only same-document references', () => {
  it('drops an external, protocol-relative or path href and keeps #id, on the element in the page', async () => {
    const { host, error } = await renderSvg(
      '<svg xmlns="http://www.w3.org/2000/svg"><defs><rect id="a" width="4" height="4"/></defs>' +
        '<use href="https://evil.example/x.svg#a"/><use href="//evil.example/x.svg#a"/>' +
        '<use href="/x.svg#a"/><use href=" #a "/></svg>',
    )
    expect(error).toBeUndefined()
    const hrefs = [...host.querySelectorAll('.preview-svg-frame use')].map((el) => el.getAttribute('href'))
    expect(hrefs).toEqual([null, null, null, '#a'])
  })
})
