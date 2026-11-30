/**
 * @vitest-environment jsdom
 */
import { afterEach, describe, expect, it } from 'vitest'
import * as XLSX from 'xlsx'
import lock from '../../package-lock.json'
import { renderBlobPreview } from './renderBlobPreview'

const LABELS = { unsupported: 'unsupported', partial: 'partial', svgUnsafe: 'svg unsafe' }

// Workbooks are built with the library itself rather than checked in as binary
// fixtures, so the cell values the assertions compare against sit next to them.
// Pairs rather than an object literal: `{ __proto__: rows }` sets the literal's
// prototype instead of creating a key, which would yield an empty workbook.
// `biff8` writes the legacy .xls container, so both extensions the previewer accepts
// go through a real parse.
function workbookBase64(
  sheets: [string, unknown[][]][],
  bookType: 'xlsx' | 'biff8' = 'xlsx',
): string {
  const book = XLSX.utils.book_new()
  for (const [name, rows] of sheets) {
    XLSX.utils.book_append_sheet(book, XLSX.utils.aoa_to_sheet(rows), name)
  }
  return XLSX.write(book, { type: 'base64', bookType }) as string
}

function cellTexts(host: HTMLElement): string[][] {
  return [...host.querySelectorAll('tr')].map((tr) =>
    [...tr.querySelectorAll('th, td')].map((cell) => cell.textContent ?? ''),
  )
}

describe('renderBlobPreview xlsx', () => {
  afterEach(() => {
    delete (Object.prototype as Record<string, unknown>).polluted
  })

  it('pins the xlsx the lockfile resolves to the patched 0.20.3 build', () => {
    // CVE-2023-30533 and CVE-2024-22363 are fixed from 0.20.2; npm only carries 0.18.5.
    // The JSON import is typed by its literal shape; widen it to what a lockfile entry may hold.
    const packages = lock.packages as unknown as Record<string, { version?: string; resolved?: string }>
    const entry = packages['node_modules/xlsx']
    expect(entry, 'package-lock.json has no node_modules/xlsx entry').toBeDefined()
    expect(entry?.version).toBe('0.20.3')
    expect(entry?.resolved).toBe('https://cdn.sheetjs.com/xlsx-0.20.3/xlsx-0.20.3.tgz')
  })

  it('renders every sheet with its cell text', async () => {
    const host = document.createElement('div')
    const data = workbookBase64([
      [
        '销售',
        [
          ['月份', '金额'],
          ['一月', 120],
          ['二月', 98.5],
        ],
      ],
      ['Notes', [['only cell']]],
    ])

    const handle = await renderBlobPreview(host, { name: 'report.xlsx', data }, LABELS)

    expect(handle.error).toBeUndefined()
    const titles = [...host.querySelectorAll('.sheet-title')].map((el) => el.textContent)
    expect(titles).toEqual(['销售', 'Notes'])
    expect(cellTexts(host)).toEqual([
      ['月份', '金额'],
      ['一月', '120'],
      ['二月', '98.5'],
      ['only cell'],
    ])
    handle.cleanup()
  })

  it('renders an ordinary .xls (BIFF8) workbook as a table', async () => {
    const host = document.createElement('div')
    const data = workbookBase64(
      [
        [
          'Q1',
          [
            ['item', 'qty'],
            ['pens', 12],
          ],
        ],
      ],
      'biff8',
    )
    // BIFF8 lives in an OLE2 compound file (D0 CF 11 E0 magic), not a zip ("PK").
    expect(atob(data).startsWith('\xd0\xcf\x11\xe0')).toBe(true)

    const handle = await renderBlobPreview(host, { name: 'legacy.xls', data }, LABELS)

    expect(handle.error).toBeUndefined()
    expect(handle.notice).toBeUndefined()
    expect([...host.querySelectorAll('.sheet-title')].map((el) => el.textContent)).toEqual(['Q1'])
    expect(cellTexts(host)).toEqual([
      ['item', 'qty'],
      ['pens', '12'],
    ])
    handle.cleanup()
  })

  it('renders only the first 5 of 7 sheets and shows the partial-preview notice', async () => {
    const host = document.createElement('div')
    const data = workbookBase64(
      Array.from({ length: 7 }, (_, i): [string, unknown[][]] => [`S${i + 1}`, [[`cell ${i + 1}`]]]),
    )

    const handle = await renderBlobPreview(host, { name: 'many.xlsx', data }, LABELS)

    expect(handle.error).toBeUndefined()
    expect([...host.querySelectorAll('.sheet-title')].map((el) => el.textContent)).toEqual([
      'S1',
      'S2',
      'S3',
      'S4',
      'S5',
    ])
    expect(handle.notice).toBe(LABELS.partial)
    expect(host.textContent).not.toContain('cell 6')
    handle.cleanup()
  })

  it('shows no notice for a workbook at the sheet limit', async () => {
    const host = document.createElement('div')
    const data = workbookBase64(
      Array.from({ length: 5 }, (_, i): [string, unknown[][]] => [`S${i + 1}`, [[`cell ${i + 1}`]]]),
    )

    const handle = await renderBlobPreview(host, { name: 'five.xlsx', data }, LABELS)

    expect(host.querySelectorAll('.sheet-title')).toHaveLength(5)
    expect(handle.notice).toBeUndefined()
    handle.cleanup()
  })

  // Robustness check, not the CVE-2023-30533 regression test: that bug sits in
  // the threaded-comment parser, which a workbook written by SheetJS never
  // reaches, and this case passes on 0.18.5 too. The regression test that turns
  // red on a vulnerable build lives in
  // tests/psi_agent/gateway/browser/test_xlsx_preview_playwright.py, which drives
  // a crafted threaded comment through a real browser preview.
  it('does not write to Object.prototype when a sheet and cells are named __proto__', async () => {
    const host = document.createElement('div')
    const data = workbookBase64([
      [
        '__proto__',
        [
          ['__proto__', 'polluted'],
          ['constructor', 'prototype'],
        ],
      ],
    ])

    const handle = await renderBlobPreview(host, { name: 'proto.xlsx', data }, LABELS)

    expect(({} as Record<string, unknown>).polluted).toBeUndefined()
    expect(Object.getPrototypeOf({})).toBe(Object.prototype)
    expect(handle.error).toBeUndefined()
    handle.cleanup()
  })

  it('shows bytes that are not a workbook as plain text instead of failing', async () => {
    // SheetJS falls back to parsing unknown bytes as delimited text, so a
    // mislabelled file still previews; this pins that behaviour.
    const host = document.createElement('div')
    const data = btoa('not a spreadsheet at all')

    const handle = await renderBlobPreview(host, { name: 'broken.xlsx', data }, LABELS)

    expect(handle.error).toBeUndefined()
    expect(host.textContent).toContain('not a spreadsheet at all')
    handle.cleanup()
  })
})
