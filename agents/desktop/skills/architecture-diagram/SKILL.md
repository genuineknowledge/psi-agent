---
name: architecture-diagram
description: "Draw dark-themed SVG system architecture / cloud / infrastructure topology diagrams, delivered as a single HTML file that opens directly. Two routes: (A) hand-written inline SVG with full control over nodes, groups, edges and legend, pulling official cloud icons (AWS/Azure/GCP) from the iconify CDN via <image>; (B) Mermaid architecture-beta, describing groups/services/edges as text, registering an iconify icon pack (e.g. logos) so service(logos:aws-s3)[label] works, with theme:'dark' for a dark diagram. Both inline into one .html (dark background, sans-serif font, rounded cards, soft strokes), written to the workspace and delivered with [SEND:absolute-path]. LOAD when the user wants an architecture diagram, system topology, cloud deployment diagram, network diagram, data-flow diagram, microservice relationship diagram, infrastructure diagram or deployment diagram (e.g. \"画架构图\" / \"draw an architecture diagram\", \"系统拓扑\" / \"system topology\", \"云部署图\" / \"cloud deployment diagram\", \"网络图\" / \"network diagram\", \"数据流图\" / \"data-flow diagram\", \"微服务关系图\" / \"microservice diagram\", \"基础设施图\" / \"infrastructure diagram\") and wants a good-looking dark result (web page, screenshot, pasted into a doc). NOT for static bitmaps (use image-generation), pure text-layout creative work (pretext), diagrams inside PPT (powerpoint), reverse-engineering UML class diagrams from code (binary-reverse-engineering), or just finding an existing reference diagram (search directly)."
category: creative
---

# Architecture Diagram (dark SVG architecture / cloud / infrastructure diagrams)

Draw **system architecture diagrams**: cloud deployment topology, microservice relationships, network zones, data flow, infrastructure layout. The output is a **single-file HTML**: dark background, inline SVG (or inline Mermaid), rounded card nodes, soft-stroke edges, a clear legend. Write it to the workspace and deliver with `[SEND:<absolute-path>]`. **This skill is front-end only: write no Python, add no dependencies, wrap no tool.**

> This is an operating guide, not the only source of truth. Cloud icon sets (AWS/Azure/GCP) and Mermaid syntax keep changing. Before concluding something does not work, check the official docs and a demo that actually runs. Do not force version numbers or icon names from memory.

## When to use

The user wants to **draw a system's structure**. Typical signals:

- **Cloud deployment**: VPC/subnets, EC2/Lambda/S3/RDS, load balancers, CDN, multi-AZ.
- **Microservice / system architecture**: service nodes + API gateway + message queue + database + cache, and who calls whom.
- **Network / infrastructure**: firewall, DMZ, internal/external zones, VPN, leased lines.
- **Data flow**: data moving from collection → processing → storage → consumption.
- **Deployment / topology**: how containers, Pods, nodes and clusters are orchestrated.

And the user wants a **dark, good-looking, ready-to-use** result (embedded in a web page, screenshotted into a doc, put on a slide).

**Do not use this skill when:**
- A **static bitmap file** (png/jpg) is wanted → `image-generation` (`generate_image`).
- The task is pure **text visuals / layout creativity** → `pretext`.
- The diagram goes into a **PPT** → `powerpoint` (you can draw it with this skill first and screenshot it in).
- A **report/document** needs a structural explanation → `document-report-authoring`.
- The user only wants to **find an existing reference diagram** → search directly; don't draw.

## Pick a route: hand-written SVG vs Mermaid

| | Hand-written inline SVG (route A) | Mermaid architecture-beta (route B) |
|---|---|---|
| Control | Full: any coordinates, curves, gradients, official cloud icons | Medium: the engine lays it out; details are limited |
| Speed | Slow: you place coordinates yourself | Fast: a text description renders directly |
| Official cloud icons | `<image>` pulling iconify SVGs, placed pixel by pixel | Register an iconify icon pack, `service(logos:aws-s3)` |
| Best for | Polished final diagrams, non-standard layouts, fine-tuning | Quick drafts, standard groups/services/edges topology |

**Default advice**: ≤ ~12 nodes in a standard "group – service – edge" structure → route B for speed. Polished layout / special layout / careful placement of brand icons → route A. Both routes output **the same kind of dark single-file HTML**.

## Dark visual spec (shared by both routes)

Use one consistent dark base; don't reinvent it each time:

- Background: dark gradient, e.g. `#0d1117 → #161b22` (GitHub dark) or `#0b0f19 → #131a2b` (blue-black).
- Card nodes: `fill:#1f2430`, rounded `rx=10`, stroke `stroke:#2f3646 stroke-width:1.5`, a light shadow (`<filter>` Gaussian blur + low-opacity black).
- Text: primary `#e6edf3`, secondary `#8b949e`; sans-serif `font-family:'Inter','Segoe UI',system-ui,sans-serif`.
- Edges: `stroke:#4b5563`, arrows via `<marker>`; highlight paths in a brand color or `#58a6ff`.
- Group boxes (VPC/subnet/cluster): translucent fill `fill:#ffffff08`, dashed stroke `stroke-dasharray:4 3 stroke:#30363d`, title at top left.
- Accent / category palette (node colors): `#58a6ff` (blue) `#3fb950` (green) `#d29922` (yellow) `#f85149` (red) `#bc8cff` (purple).
- Legend: one row of color swatches + text, bottom right or along the bottom.

## Route A: hand-written inline SVG (full control)

One `.html` with a dark `<body>` and an inline `<svg viewBox="0 0 W H">`. Basic skeleton:

```html
<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<title>架构图</title>
<style>
  html,body{margin:0;background:#0d1117;color:#e6edf3;
    font-family:'Inter','Segoe UI',system-ui,sans-serif}
  .wrap{max-width:1100px;margin:0 auto;padding:24px}
  svg{width:100%;height:auto}
  .lbl{fill:#e6edf3;font-size:13px}
  .sub{fill:#8b949e;font-size:11px}
</style></head>
<body><div class="wrap">
<svg viewBox="0 0 1000 620" xmlns="http://www.w3.org/2000/svg">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#0d1117"/><stop offset="1" stop-color="#161b22"/>
    </linearGradient>
    <filter id="sh" x="-20%" y="-20%" width="140%" height="140%">
      <feDropShadow dx="0" dy="2" stdDeviation="3" flood-color="#000" flood-opacity="0.4"/>
    </filter>
    <marker id="arw" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
      <path d="M0 0 L10 5 L0 10 z" fill="#4b5563"/>
    </marker>
  </defs>
  <rect x="0" y="0" width="1000" height="620" fill="url(#bg)"/>

  <!-- group frame (e.g. a VPC) -->
  <rect x="60" y="70" width="880" height="360" rx="14"
        fill="#ffffff08" stroke="#30363d" stroke-dasharray="4 3"/>
  <text x="76" y="94" class="sub">VPC 10.0.0.0/16</text>

  <!-- card node (reusable as a JS function or written by hand) -->
  <g filter="url(#sh)">
    <rect x="120" y="140" width="150" height="70" rx="10" fill="#1f2430" stroke="#2f3646" stroke-width="1.5"/>
    <image href="https://api.iconify.design/logos/aws-ec2.svg?width=28&amp;height=28" x="134" y="154" width="28" height="28"/>
    <text x="172" y="170" class="lbl">Web 层</text>
    <text x="172" y="188" class="sub">EC2 · ASG</text>
  </g>

  <!-- connector -->
  <path d="M270 175 H360" stroke="#4b5563" stroke-width="1.6" fill="none" marker-end="url(#arw)"/>
</svg>
</div></body></html>
```

Key points:
- **Official cloud icons**: pull a single SVG from the **Iconify API** with `<image href>`: `https://api.iconify.design/<pack>/<icon>.svg` (add `?width=28&height=28` to set the size; inside an HTML attribute, escape `&` as `&amp;`). Note this is **not** the `@iconify-json` npm package path. That package only has the whole-pack `icons.json` and no per-file `/svg/*.svg` subpath (it returns 404), so single icons must go through `api.iconify.design`. Common packs: `logos` (color brand logos, including `aws-ec2`/`aws-s3`/`aws-aurora`/`google-cloud`/`microsoft-azure`), `skill-icons`, `devicon`. Look up icon names on icones.js.org. You can also inline the vendor's official SVG directly.
- With many nodes, don't hand-write every coordinate: in a `<script>`, build SVG strings with a `node(x,y,label,sub,icon)` function in a loop, and do the same for edges. Then set `container.innerHTML = svg`.
- Use logical coordinates in viewBox and `svg{width:100%}` to scale; for large diagrams leave horizontal margin and allow scrolling.

## Route B: Mermaid architecture-beta (text description, fast)

`architecture-beta` is Mermaid's diagram type built for architecture/cloud topology: declare `group`, `service` (service node), `edge` and `junction`. It has only 5 built-in icons by default (cloud/database/disk/internet/server). **Cloud vendor icons require registering an iconify icon pack.**

Self-contained single-file HTML:

```html
<!doctype html>
<html lang="zh"><head><meta charset="utf-8">
<title>架构图</title>
<style>html,body{margin:0;background:#0b0f19}
  .mermaid{display:flex;justify-content:center;padding:24px}</style>
</head>
<body>
<pre class="mermaid">
architecture-beta
    group api(logos:aws)[生产环境]

    service db(logos:aws-aurora)[数据库] in api
    service disk1(logos:aws-s3)[存储] in api
    service server(logos:aws-ec2)[服务] in api
    service gw(logos:aws-api-gateway)[网关] in api

    gw:R --> L:server
    server:R --> L:db
    server:B --> T:disk1
</pre>
<script type="module">
  import mermaid from 'https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs';
  mermaid.registerIconPacks([
    { name: 'logos',
      loader: () => fetch('https://cdn.jsdelivr.net/npm/@iconify-json/logos@1/icons.json').then(r => r.json()) },
  ]);
  mermaid.initialize({ startOnLoad: true, theme: 'dark' });
</script>
</body></html>
```

Syntax notes (official docs win; currently needs Mermaid v11.1.0+):
- `service id(icon)[label] in groupName`: `in` puts the service inside a group. `group id(icon)[label]` declares a group.
- Edges carry direction anchors: `svc:R --> L:other` connects the right side of svc to the left side of other; sides are `T/B/L/R`. The `{group}` syntax connects across groups.
- Icon name = registered pack name + iconify key: `logos:aws-s3`, `logos:google-cloud`, `logos:microsoft-azure`, `logos:postgresql`, `logos:redis`, `logos:kubernetes`, `logos:nginx`. Search icones.js.org for the exact key.
- Darker / custom: `mermaid.initialize({ theme:'base', themeVariables:{ darkMode:true, background:'#0b0f19', primaryColor:'#1f2430', lineColor:'#4b5563', primaryTextColor:'#e6edf3' } })`.
- Several diagrams on one page: use several `<pre class="mermaid">`; `startOnLoad` renders them all.

## Workflow

1. **Clarify the structure** (if something is missing, make a reasonable assumption and say so): which nodes/services? How are they grouped (environment/VPC/tier)? Who calls whom (edge direction)? Which cloud vendor (decides the icon pack)?
2. **Pick a route**: standard topology, fast → B; polished layout / fine-tuning → A.
3. Write the single-file HTML using the dark spec above.
4. **Verify locally** before delivering (see below).
5. Save to the workspace and deliver with `[SEND:<absolute-path>]`. Add one sentence on what the diagram shows and how to change it (which text/coordinates to edit).

## Verification (required before delivery)

- **Open and check**: the HTML opens on its own, the SVG/Mermaid actually renders, and **icons actually load** (the iconify CDN is reachable; no empty boxes or broken images). Nodes don't overlap, edges don't cross text, text doesn't overflow cards.
- Route B extra: a Mermaid syntax error fails the whole block. First confirm the `architecture-beta` syntax (direction anchors, `in` grouping, icon names) runs, then add content.
- The most reliable check is opening the output with `browser_navigate` and checking a `browser_take_screenshot` by eye. Without browser tools, at least read the HTML to confirm the structure is closed, the CDN URLs are correct and the icon keys exist.
- CDN blocked or timing out: mermaid and the iconify whole packs can use jsdelivr / unpkg as mutual backups (`cdn.jsdelivr.net/npm/...` ↔ `unpkg.com/...`); route A single icons go through `api.iconify.design`. If none work, inline the few icon SVGs you use directly into the HTML (replace `<image>` with inline `<svg>`; you can curl `https://api.iconify.design/<pack>/<icon>.svg` to get the source) so it is fully offline and self-contained.

## Security / delivery

- **Save the output to the workspace, then deliver with `[SEND:<absolute-path>]`.** Don't paste the whole HTML into the chat body (unless the user wants the source).
- **Load mermaid and iconify icon packs only from trusted CDNs (jsdelivr / unpkg)**, pinned to a major version (`@11`, `@1`). Don't load third-party scripts of unknown origin.
- Front-end only, no server, no auth surface, so there is no network exposure risk. If the user later wants to host it, discuss that separately.
- If the diagram contains real internal IPs / hostnames / account IDs or similar sensitive details, use them exactly as the user gave them. If they only need placeholders, use generic example values (`10.0.0.0/16`, `svc-a`).
