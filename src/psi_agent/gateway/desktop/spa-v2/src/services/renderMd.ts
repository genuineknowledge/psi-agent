import { marked, Renderer } from 'marked'
import katex from 'katex'
import hljs from 'highlight.js/lib/common'
import { wrapMdTableHtml } from './mdTable'
import { safeUrl, sanitizeMdHtml } from './sanitizeHtml'
import { DEFAULT_LANGUAGE, type Language } from '../i18n'
import 'katex/dist/katex.min.css'

marked.setOptions({ gfm: true, breaks: true })

export function htmlEscape(s: string): string {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
}

/**
 * Language subset for unfenced / unknown-language code blocks.
 *
 * Bare ``highlightAuto(code)`` walks every grammar in highlight.js/lib/common.
 * That is the most expensive step in renderMd, and live answers re-parse the
 * whole bubble on each delta. Restricting the scan only affects coloring.
 */
const AUTO_LANGS = [
  'python',
  'javascript',
  'typescript',
  'json',
  'bash',
  'shell',
  'yaml',
  'sql',
  'xml',
  'css',
  'markdown',
  'diff',
]

function highlightCode(code: string, lang: string) {
  const language = hljs.getLanguage(lang) ? lang : null
  try {
    const out = language
      ? hljs.highlight(code, { language, ignoreIllegals: true })
      : hljs.highlightAuto(code, AUTO_LANGS)
    return { html: out.value, language: out.language || language || '' }
  } catch {
    return { html: htmlEscape(code), language: '' }
  }
}

function makeRenderer(language: Language): Renderer {
  const markedRenderer = new Renderer()
  markedRenderer.code = function ({ text, lang }: { text: string; lang?: string }) {
    const { html, language: hl } = highlightCode(text, (lang || '').trim())
    const cls = hl ? ` class="hljs language-${hl}"` : ' class="hljs"'
    return `<pre><code${cls}>${html}</code></pre>\n`
  }
  markedRenderer.table = function (token: {
    header: unknown[]
    rows: unknown[][]
  }) {
    let header = ''
    for (let i = 0; i < token.header.length; i++) {
      header += this.tablecell(token.header[i] as never)
    }
    header = this.tablerow({ text: header } as never)
    let body = ''
    for (let i = 0; i < token.rows.length; i++) {
      const row = token.rows[i]
      let cells = ''
      for (let j = 0; j < row.length; j++) {
        cells += this.tablecell(row[j] as never)
      }
      body += this.tablerow({ text: cells } as never)
    }
    if (body) body = `<tbody>${body}</tbody>`
    const tableHtml = `<table>\n<thead>\n${header}</thead>\n${body}</table>\n`
    return wrapMdTableHtml(tableHtml, language)
  }
  // Raw HTML in the source is text, not markup. The allowlist below is the
  // second gate for tags this renderer emits itself.
  markedRenderer.html = function ({ text }: { text: string }) {
    return htmlEscape(text)
  }
  // Markdown / autolink → new browser tab. File chips / preview drawers are
  // buttons, not <a>, so they stay in-page. javascript: / data: URLs are not links.
  markedRenderer.link = function (token: Parameters<Renderer['link']>[0]) {
    if (!safeUrl(token.href)) return htmlEscape(token.text)
    const html = Renderer.prototype.link.call(this, token)
    if (!html.startsWith('<a ')) return html
    return html.replace('<a ', '<a target="_blank" rel="noopener noreferrer" ')
  }
  markedRenderer.image = function (token: Parameters<Renderer['image']>[0]) {
    if (!safeUrl(token.href)) return htmlEscape(token.text)
    return Renderer.prototype.image.call(this, token)
  }
  return markedRenderer
}

const TABLE_ROW_RE = /^\s*\|.+\|\s*$/
const TABLE_SEP_RE = /^\s*\|(?:\s*:?-+:?\s*\|)+\s*$/

function isTableRow(line: string) {
  return TABLE_ROW_RE.test(line)
}

function isTableSeparator(line: string) {
  return TABLE_SEP_RE.test(line)
}

function isTableLine(line: string) {
  return isTableRow(line) || isTableSeparator(line)
}

function normalizeGfmTables(text: string) {
  const lines = text.split('\n')
  const out: string[] = []
  let i = 0
  while (i < lines.length) {
    if (!isTableLine(lines[i])) {
      out.push(lines[i])
      i++
      continue
    }
    const block: string[] = []
    while (i < lines.length) {
      const cur = lines[i]
      if (cur.trim() === '') {
        let j = i + 1
        while (j < lines.length && lines[j].trim() === '') j++
        if (j < lines.length && isTableLine(lines[j])) {
          i++
          continue
        }
        break
      }
      if (isTableLine(cur)) {
        block.push(cur.trim())
        i++
        continue
      }
      break
    }
    out.push(...block)
  }
  return out.join('\n')
}

function unwrapFencedTables(text: string) {
  return text.replace(/```[^\n]*\n([\s\S]*?)```/g, (full, inner: string) => {
    const body = inner.trim()
    if (!body) return full
    const innerLines = body.split('\n')
    if (innerLines.length >= 2 && innerLines.every(isTableLine)) return body
    return full
  })
}

/**
 * Run the allowlist on each HTML segment, leaving math placeholders intact.
 *
 * DOMParser drops NUL bytes, and the placeholders use them. KaTeX HTML is
 * spliced in afterwards: its tags are not on the Markdown allowlist, and
 * running the allowlist over them would strip the formula. Deliberate.
 */
function sanitizeKeepingMath(html: string): string {
  const parts = html.split(/\x00MATH(\d+)\x00/)
  let out = ''
  for (let i = 0; i < parts.length; i++) {
    out += i % 2 === 0 ? sanitizeMdHtml(parts[i]) : `\x00MATH${parts[i]}\x00`
  }
  return out
}

/** Render assistant Markdown (GFM tables, KaTeX, code highlight) — spa v1 parity. */
export function renderMd(text: string, language: Language = DEFAULT_LANGUAGE): string {
  const macros: { block: boolean; tex: string }[] = []
  const normalized = normalizeGfmTables(unwrapFencedTables(text))
  const s = normalized
    .replace(/\$\$([\s\S]+?)\$\$/g, (_, m: string) => {
      const i = macros.length
      macros.push({ block: true, tex: m.trim() })
      return `\x00MATH${i}\x00`
    })
    .replace(/\$([^$]+?)\$/g, (_, m: string) => {
      const i = macros.length
      macros.push({ block: false, tex: m.trim() })
      return `\x00MATH${i}\x00`
    })
  let html = sanitizeKeepingMath(String(marked.parse(s, { renderer: makeRenderer(language) })))
  macros.forEach((m, i) => {
    try {
      const rendered = katex.renderToString(m.tex, { displayMode: m.block, throwOnError: false })
      html = html.replace(`\x00MATH${i}\x00`, rendered)
    } catch {
      html = html.replace(`\x00MATH${i}\x00`, `<code>${htmlEscape(m.tex)}</code>`)
    }
  })
  return html
}

export function mimeType(name: string): string {
  const ext = (name || '').split('.').pop()?.toLowerCase() || ''
  const map: Record<string, string> = {
    png: 'image/png',
    jpg: 'image/jpeg',
    jpeg: 'image/jpeg',
    gif: 'image/gif',
    webp: 'image/webp',
    svg: 'image/svg+xml',
    pdf: 'application/pdf',
    txt: 'text/plain',
    json: 'application/json',
    html: 'text/html',
    htm: 'text/html',
    md: 'text/markdown',
    markdown: 'text/markdown',
    css: 'text/css',
    js: 'text/javascript',
  }
  return map[ext] || 'application/octet-stream'
}
