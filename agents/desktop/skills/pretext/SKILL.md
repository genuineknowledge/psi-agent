---
name: pretext
description: "Build creative browser demos with @chenglou/pretext (a 15KB, zero-dependency pure JS/TS text measurement and layout engine that never touches the DOM or triggers reflow), treating each character as geometry or a physics body: ASCII art, text that flows around obstacles, text-as-geometry mini games, kinetic typography, generative art driven by text. The output is a single HTML file that opens directly (Canvas 2D/SVG + pretext ESM imported from the esm.sh CDN), delivered with [SEND:<absolute-path>]. LOAD when the user wants a flashy text visual / text animation / typography demo, text flowing around shapes, an effect where every character moves or reacts to physics, ASCII animation, or wants to turn a passage of text into a playable/watchable web piece. NOT for regular web UI development, only measuring text height for a virtual list (pretext's core job, but not a creative demo), generating static images (use image-generation), or backend text processing (data-text-processing)."
category: creative
---

# Pretext (text as geometry · creative browser demos)

Use **`@chenglou/pretext`** to build **creative text visuals**. pretext is a pure JS/TS library by Cheng Lou (~15KB, zero runtime dependencies). It **never touches the DOM** (no `getBoundingClientRect`/`offsetHeight`, so no layout reflow). Instead it uses its own font measurement logic to compute the width and position of every line and every grapheme with **pure arithmetic**. What this means for creative demos: you get **the exact coordinates of every character**, so you can place, move and collide characters as particles/physics bodies/geometric units instead of leaving layout to CSS.

This skill produces a **single HTML file**: one `.html` with inline CSS + JS that imports pretext from the **esm.sh CDN** via `<script type="module">` and renders to **Canvas 2D** (preferred) or SVG. Write it to the workspace and deliver it to the user with `[SEND:<absolute-path>]`. **This skill writes no Python, adds no dependencies and wraps no tool.** It is pure front end.

> This is an operating guide, not the only source of truth. pretext moves fast (current npm latest is 0.0.8), and export names, options and subpaths may change. Before concluding something does not work, trust the real `README.md` (repo `chenglou/pretext`; its AGENTS.md states the README is the authoritative API source) and a demo that actually runs. Do not force APIs from memory.

## When to use

The user wants **text turned into a visual/playable piece**. Typical signals:

- **ASCII art / ASCII animation**: characters arranged into patterns that flow and morph over time.
- **Text flowing around obstacles** (text flow around obstacles / floated shapes): body text laid out around an image, a circle or an irregular shape.
- **text-as-geometry mini games**: each character is a collider / clickable target / falling object.
- **kinetic typography**: characters shake/scatter/gather with physics (gravity, springs, mouse repulsion), over time, or with audio.
- **Generative art driven by text**: a passage of text + noise/flow fields generating an evolving image.

**Do not use this skill for:**
- **Regular web layout/components** (buttons that don't wrap, virtual list heights). pretext can do it, but that is not this creative skill's goal; just write normal front-end code.
- **Static image files** → `image-generation` (`generate_image` tool).
- **Backend/offline text processing** (cleaning, extraction, classification) → `data-text-processing` / `text-classifier-training`.
- **Local pixel work/rendering/frame extraction** → `media-graphics`.

## pretext mental model (understand this before writing)

pretext works in **two calls**: one expensive preprocessing `prepare*()`, then many cheap `layout*()` calls. **Never call `prepare()` repeatedly on the same text + same font**; that throws away its precomputation. On resize/each frame, rerun only `layout*()`.

It serves two main use cases:

1. **Height/line count only** (virtualization, avoiding jank): `prepare()` → `layout()`.
2. **Placing every line/character yourself** (almost every creative demo takes this path): `prepareWithSegments()` → `layoutWithLines()` / `walkLineRanges()` / `layoutNextLineRange()`.

**font and letterSpacing must match the style you actually draw with**: `font` uses the canvas `ctx.font` format (such as `'16px Inter'`, `'18px "Helvetica Neue"'`), `lineHeight` must match the line height you lay out with, and `letterSpacing` is a CSS px value. If the measuring style and rendering style differ, every coordinate is wrong.

## Core API cheat sheet (the README is authoritative)

Use case 1 (measure height):
- `prepare(text, font, options?) -> PreparedText`
- `layout(prepared, maxWidth, lineHeight) -> { height, lineCount }`

Use case 2 (manual layout, the workhorse for creative demos):
- `prepareWithSegments(text, font, options?) -> PreparedTextWithSegments`
- `layoutWithLines(prepared, maxWidth, lineHeight) -> { height, lineCount, lines: LayoutLine[] }`: fixed width, all lines at once.
- `walkLineRanges(prepared, maxWidth, onLine)`: one callback per line with width + start/end cursor, **without building line strings**. Good for binary-searching a "nice" width (shrinkwrap / balanced text).
- `measureLineStats(prepared, maxWidth) -> { lineCount, maxLineWidth }`, `measureNaturalWidth(prepared)`.
- `layoutNextLine(prepared, start, maxWidth) -> LayoutLine | null` / `layoutNextLineRange(...) -> LayoutLineRange | null`: **line by line, with a different width per line allowed**. This is the key to "text around obstacles": give each line a different maxWidth depending on whether its current y hits the obstacle. Use the previous line's `end` as the next line's `start`; `null` means layout is finished.
- `materializeLineRange(prepared, range) -> LayoutLine`: turns a range back into a full line with `text`.

`options`: `{ whiteSpace: 'pre-wrap' }` (keep spaces/tabs/hard breaks, like a textarea), `{ wordBreak: 'keep-all' }`, `{ letterSpacing: n }`. Soft hyphens (soft hyphen `­`) are treated as optional break points.

Rich inline text (chips/mentions/multiple fonts on one line) has a separate submodule `@chenglou/pretext/rich-inline`: `prepareRichInline(items)`, `layoutNextRichInlineLineRange(...)`, `walkRichInlineLineRanges(...)`, `materializeRichInlineLineRange(...)`. `RichInlineItem` supports `break: 'never'` (atomic block) and `extraWidth` (a pill's padding/border).

`LayoutLine = { text, width, start, end }`; `LayoutCursor = { segmentIndex, graphemeIndex }`.

## How to import (single-file HTML · CDN ESM)

No npm, no build. Use an ESM import in the single HTML file and **pin the version** (currently `0.0.8`):

```html
<script type="module">
  import { prepareWithSegments, layoutWithLines }
    from 'https://esm.sh/@chenglou/pretext@0.0.8';
  // 富文本子路径:from 'https://esm.sh/@chenglou/pretext@0.0.8/rich-inline'
</script>
```

- **Always pin the version** (`@0.0.8`). Do not use an unversioned URL, so an upstream release cannot break the demo one day.
- esm.sh has been verified reachable and returns `application/javascript`; the `/rich-inline` subpath works too.
- For a fully offline, self-contained file: `npm pack @chenglou/pretext` (or fetch the `.mjs` from the CDN) and inline the source into `<script type="module">`. Use the CDN by default unless the user asks for an offline single file.
- Fallback CDN: `https://cdn.jsdelivr.net/npm/@chenglou/pretext@0.0.8/+esm` (when esm.sh misbehaves).

> Key pitfall: pretext is built on **canvas text measurement** and depends on the browser's font engine. **It runs in the browser, not in Node/Python.** So this skill's deliverable must be HTML the user opens in a browser; do not try to "run" pretext on the agent side to get results. The font must also actually load (a system font or `@font-face`/Google Fonts), or the measurement baseline will not match rendering.

## Standard way to write a demo

1. **One `<canvas>`**: get `const ctx = canvas.getContext('2d')`, set `ctx.font` = the font you measure with (**exactly the same** as what you pass to `prepare*()`), and handle devicePixelRatio for high-DPI screens (`canvas.width = cssW * dpr; ctx.scale(dpr, dpr)`).
2. **prepare once**: `const prepared = prepareWithSegments(text, FONT)` (FONT is a constant, such as `'20px Inter'`).
3. **Layout**: for static text use `layoutWithLines(prepared, maxWidth, lineHeight)` to get `lines`; for obstacles/variable width loop over `layoutNextLineRange`.
4. **Render + animate**: in a `requestAnimationFrame` loop, `ctx.clearRect` → draw text. For per-character animation, compute each character's x yourself by accumulating grapheme widths of `line.text` (with `ctx.measureText(char).width`, or prepare each character as separate text where per-character precision matters more). Attach physics state (position, velocity) to each character and update it every frame.
5. **Save + deliver**: write the HTML to the workspace (absolute path), then deliver with `[SEND:<absolute-path>]`.

### Example: text flowing around a circular obstacle (core technique)

```html
<canvas id="c" width="800" height="600"></canvas>
<script type="module">
import { prepareWithSegments, layoutNextLineRange, materializeLineRange }
  from 'https://esm.sh/@chenglou/pretext@0.0.8';

const ctx = document.getElementById('c').getContext('2d');
const FONT = '18px Georgia', LH = 26, COL = 760, PAD = 20;
ctx.font = FONT;

const text = '这里是一整段会绕开中间那个圆的正文…（放你的长文本）';
const prepared = prepareWithSegments(text, FONT);
const circle = { cx: 400, cy: 300, r: 90 };

let cursor = { segmentIndex: 0, graphemeIndex: 0 };
let y = PAD;
while (true) {
  // 这一行的可用宽度:若该行 y 落在圆的纵向范围内,就把圆挖掉一块
  let maxW = COL;
  if (y + LH > circle.cy - circle.r && y < circle.cy + circle.r) {
    maxW = Math.max(40, circle.cx - circle.r - PAD); // 只在圆左侧排字(简化版)
  }
  const range = layoutNextLineRange(prepared, cursor, maxW);
  if (range === null) break;
  const line = materializeLineRange(prepared, range);
  ctx.fillText(line.text, PAD, y + LH);
  cursor = range.end;
  y += LH;
}
</script>
```

For real two-sided flow, lay out one segment on each side of every line (the left block uses the left-side width; the right block continues from the obstacle's right edge). The core is always **giving each line a different maxWidth based on how its current y relates to the obstacle**, which is exactly what `layoutNextLineRange` is for.

### Example: kinetic typography (each character is a physics body)

Approach: first get each line's `text` and starting point with `layoutWithLines`. Walk each line's graphemes, accumulate with `ctx.measureText` to get each character's initial (x, y), and give it a particle object `{ ch, x, y, vx, vy, homeX, homeY }`. Each frame, apply a repulsion force from the mouse position and a spring force toward home; in `requestAnimationFrame`, `clearRect` then `fillText(ch, x, y)` per character. pretext gives you **an accurate layout baseline** (homeX/homeY); the physics animation is your own loop.

## Reference demos (for inspiration/techniques)

- Official live: `chenglou.me/pretext/` (`/demos` in the `chenglou/pretext` repo, run locally with `bun start`; the `dynamic-layout` demo is a rich example of variable-width line-by-line layout).
- `pretext.cool`: 20 interactive demos (reflow, games, ASCII art, multilingual editorial layout).
- `Poojan38380/pretext-playground-upgrade`: three Canvas 2D demos (a physics dragon scattering text, deep-sea jellyfish, ASCII animation), "every character is a physics body, zero DOM text". An excellent model of this skill's target form.

## Safety / delivery

- **Write the output to the workspace, then deliver with `[SEND:<absolute-path>]`.** Do not paste the whole HTML into the reply body (unless the user wants to see the source).
- **Import pretext only from trusted CDNs (esm.sh / jsdelivr)**, with a pinned version. Do not include third-party scripts of unknown origin.
- Use the user's text as given. If it contains obvious PII and only placeholder text is needed, use generic placeholder text.
- Pure front end, no server, no auth surface, so no network exposure risk. If the user later wants to host the demo, discuss hosting separately.
