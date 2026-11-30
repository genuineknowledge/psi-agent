# Haitun Agent CSS Architecture

## 1. Cascade contract

`src/psi_agent/gateway/desktop/spa-v2/src/styles/globals.css` produces the visual result in this order: base tokens and reset, sidebar and base controls, cards and chat, drawers and deliverables, new task and templates, motion and responsive rules, the blue brand override, and finally the late rules for search, settings and the focus workspace.

The second half of the file overrides the first half on purpose. Editing a selector in the first half may have no effect, because the later blue theme or a responsive rule overrides it again. Keep the single file and its order. If it is ever split, move contiguous ranges mechanically only, and import them from the entry point in numeric order.

## 2. Core tokens

```css
--brand-rgb: 0, 123, 255;
--brand-500: #007bff;
--brand-400: #2e9eff;
--brand-600: #006ae6;
--brand-700: #0057bd;
--navy-950: #06172b;
--canvas: #f2f7fd;
--coral: #ff6b57;
--gold: #d9a62c;
--success: #27a06b;
```

`--brand-rgb` is a comma tuple so that the existing `rgba(var(--brand-rgb), alpha)` calls keep working. Do not change it to a space tuple.

Dynamic component variables:

- `--task-accent` is the inline accent color of a task card.
- `--progress` is the angle of the progress ring.
- `--focus-height` is the height of the focus workspace.
- `--coin-*` and `--cx/cy/cr/cd` drive the treasure chest and the celebration coin paths.

## 3. Responsive contract

| Condition | Layout |
| --- | --- |
| `> 1040px` | Standard desktop, 292px sidebar |
| `881–1040px` | Narrow desktop or landscape tablet, sidebar can shrink to 260px |
| `<= 880px` | Mobile: sidebar becomes a drawer, task workspace stacks vertically |
| `<= 420px` and height `<= 740px` | Compact layout for small phones |
| Height `<= 760px` and width `>= 881px` | Short desktop screens: tighter cards and spacing |
| `@container (max-width: 820px)` | Focus layout switches on the main stage's available width |

The container breakpoint and the mobile media queries can match at the same time. Mobile rules win because they come later in the source. Do not swap their order.

## 4. Motion timing

| Motion | CSS / frontend timing |
| --- | --- |
| Card exit | 260ms |
| Card enter | 55ms delay + 410ms |
| React removes the old layer | 470ms |
| Focus card morph | 420ms |
| Drawer opens after the chest opens | 430ms |
| Save-result celebration | 820ms |

React timers and CSS animations are coupled. When you change one value, change the other side too and re-test in a real browser. `prefers-reduced-motion` must limit both the CSS animations and the JavaScript delays.

## 5. Component ownership

- Base controls: `ProgressRing`, `TreasureVisual`, `StatusPill`.
- App shell: `Sidebar`, `TaskRow`, global search, settings.
- Task card area: `OverviewCard`, `TaskCard`, compact cards.
- Focus workspace: `TaskFocusDetails`.
- Overlays: `ArtifactDrawer`, `InboxDrawer`, coin celebration.
- Secondary main pages: `NewTaskWorkspace`, `TemplateLibrary`.

Do not migrate to CSS Modules yet. Many rules use dynamic parent-child selectors, global state selectors and cross-component responsive rules, so renaming classes would widen the regression surface.

## 6. Layout pitfalls

- On narrow screens only the new buttons in the top bar and chat bar collapse to icons. Never set a global width on `.topbar-create-button`, or the large empty-state CTA is squeezed into a vertical stack.
- `.task-linear-progress.done` forces `width:100%`. Apply it only when the todo list is truly complete, or when there is no todo and the phase is done.
- Deliverable previews: MD and chat bubbles share `renderMd` + `.md-table-card`. DOCX uses `ignoreWidth`, and `fitDocxTables()` clears Word's absolute column widths. XLSX / CSV tables use `max-content` width with horizontal scroll, and cells use `nowrap` + ellipsis + `title`. Never change this to `width:100%`, which squeezes many columns into one character per line. HTML previews get normalizing CSS from `wrapHtmlForInAppPreview`.
