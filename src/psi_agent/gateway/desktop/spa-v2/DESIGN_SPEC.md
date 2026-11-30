# Haitun Agent Task Workbench: Implementation Spec

## 1. Product structure

The main workspace of Haitun Agent is a set of switchable task units, not a traditional list. Every task unit contains:

1. The current task card, or the task overview card.
2. Card pagination and the current position.
3. The chat that belongs to exactly that card.

Every way of switching must move these three parts in and out as one unit. Never replace only the card while the chat content jumps.

The main navigation is fixed:

- "任务总览" (task overview)
- "历史任务" (task history)
- "任务模板" (task templates)

New task is a separate central chat workspace, not a dialog. Task templates is a separate template library; creating or using a template happens only inside it.

## 2. Vocabulary

The UI is Chinese. Each concept has exactly one user-facing name.

| Concept | Name | Forbidden names |
| --- | --- | --- |
| Global overview | 任务总览 | 总览, 工作总览, Summary |
| User action needed | 待您处理 | 等您处理, 需要您确认 (as a status name) |
| Newly produced files or materials | 新交付物 | 待验收, 可以验收 |
| Entry point for viewing files | 查看交付物 | 验收任务 |
| Saving files | 保存到成果库 | 验收并归档 |
| Task finished | 已完成 | 已验收 |
| Ordinary running task | 进行中 | 运行中, or mixing in 推进中 |
| Long-running task | 持续运行 | 一直转, 无限任务 |

Every second-person reference to the user is the polite "您", never "你". This applies to accessibility labels, placeholders, notifications, toasts and Agent replies too.

## 3. State model

Task status and deliverable state are orthogonal. Never derive one field from the other.

```ts
type TaskStatus =
  | "working"      // 进行中
  | "attention"    // 待您处理
  | "completed"    // 已完成
  | "continuous";  // 持续运行

type DeliveryState =
  | "none"         // no file deliverable
  | "generating"   // deliverable being generated
  | "ready"        // new deliverable to view
  | "saved";       // saved to the results library
```

Business rules:

- A working task can have `deliveryState="ready"`, meaning an interim deliverable exists.
- A completed task can have `deliveryState="none"`, meaning it finished through a system state update, a notification or some other non-file result.
- Opening or saving a deliverable updates only `deliveryState`. It never sets the task to `completed`.
- "让 Agent 修改" (ask the Agent to revise) starts a new round, so it may set the task to `working` and the deliverable to `generating`. This is an explicit business action, not coupling between the two states.
- For a continuous task, the percentage is the progress of the current inspection round, not of the whole task.
- The overall progress on the task overview excludes continuous tasks, so a single round is never mistaken for total progress.

The demo covers these examples:

| Example | Task status | Deliverable state | Purpose |
| --- | --- | --- | --- |
| Canary release plan | 待您处理, 72% | Generating | Continues after the user steps in |
| Weekly market intelligence report | 已完成, 100% | New deliverable | Completed with a file |
| User feedback analysis | 进行中, 46% | New deliverable | Not finished but has interim material |
| Meeting action item sync | 已完成, 100% | None | Completed without a file |
| Competitor monitoring | 持续运行, 64% this round | None | Round progress of a long-running task |

## 4. Icons and materials

| Meaning | Visual component | Color |
| --- | --- | --- |
| Working | Blue circular progress ring | Brand blue |
| Continuous | Same progress ring with a clock in the center, showing the real percentage of this round | Brand blue |
| Needs your action | Circled exclamation mark | Red |
| Completed | Circled check mark | Success green |
| Deliverable generating | Gray treasure chest | Neutral gray |
| New deliverable | Glowing gold treasure chest | Gold |
| Saved deliverable | Gold chest with a check mark | Gold, with a reduced breathing animation |

Every chest reuses the same `TreasureVisual` structure. The top-left entry, task list, task card, overview metrics, inbox, results library button and coin celebration must not draw their own chest.

A completed task never uses a chest, and a deliverable never uses the completion check mark.

## 5. Brand visuals

The primary color is Haitun blue:

```css
--brand-500: #007bff; /* rgb(0, 123, 255) */
--brand-400: #2e9eff;
--brand-600: #006ae6;
--brand-700: #0057bd;
--navy-950: #06172b;
--canvas: #f2f7fd;
```

Color rules:

- Blue is for the brand, primary buttons, running state, selection, focus and progress.
- Red means only that the user needs to act.
- Gold means only a new deliverable or a results reward.
- Green means only task completion or a successful action. It never carries brand emphasis.
- The dolphin logo is always `public/haitun-dolphin.png`, used in the sidebar, the new-task page, the Agent chat avatar and the browser icon. Pages read the static asset directly and never depend on a runtime image optimization route.
- Body text uses the system Chinese font stack. Release artifacts must not contain absolute font paths from a development machine.

## 6. Desktop layout

- The expanded sidebar is 292px wide, and can shrink to 260px on small desktop screens.
- When the sidebar is fully collapsed, the main area takes the full width.
- Expanding and collapsing on desktop use the same fixed round control. Its vertical position, size and material stay the same; it only moves horizontally along the sidebar edge and swaps its icon. It stays visible on the task overview, new task and task templates pages.
- On mobile, every main page keeps the sidebar entry in the top-left corner. The new task and task templates pages also show a back entry.
- The top right of the main area always keeps "新建任务" (new task) and the inbox.
- The main card is about 570–820px wide, with height `clamp(420px, 57dvh, 560px)`.
- The left and right arrows, keyboard arrow keys, pagination dots and mouse drag all call the same `goTo()` switching logic.

## 7. Mobile layout

- The responsive breakpoint is 880px.
- The sidebar is a drawer, `min(88vw, 330px)` wide.
- Cards accept horizontal gestures. Vertical gestures go to the page and the chat.
- The top always keeps the sidebar entry and the new-task entry.
- From new task and the template library, the user can go back through the top-left corner of the page, or return to the task overview from the bottom of the page.
- Opening a chest triggers a 12ms light vibration on coarse-pointer devices that support it. Saving a result triggers the pattern `[10, 28, 16]`.

## 8. Switching card and chat together

The DOM structure must stay:

```text
card-chat-unit-layer
└── card-chat-unit
    ├── task-context-stack
    │   ├── card-transition-frame
    │   │   ├── card-swipe-surface → task-card / overview-card
    │   │   └── compact-card-layer → compact-context-card
    │   └── card-pagination
    └── context-chat
        ├── chat-context-row
        ├── focus-workspace-scroll
        │   ├── current status and execution path
        │   ├── task history
        │   └── past deliverables
        └── composer
```

During a switch, the old and new layers render at the same time:

- Old layer: exits in 260ms with a 70px offset, slight rotation and blur.
- New layer: enters after a 55ms delay, over 410ms, with a 96px offset.
- Whole transition window: 470ms.
- Shared easing: `cubic-bezier(0.16, 1, 0.3, 1)`.
- When the system reduced-motion preference is on, animations become nearly instant.

The drag offset applies to the whole task unit, but a gesture can only start in the card area. Exclude `button/input/textarea/a`, so tapping a chest or an input never switches cards by accident.

Each card's chat draft is stored separately by `cardId`. After switching, an unsent draft from task A must never appear in task B.

## 9. Chat focus mode

Focusing the input enters an explicit chat focus mode:

- On desktop, the task unit becomes two columns: a compact context card on the left takes about 32%, the task workspace on the right about 68%. The focus track is at most 1040px wide.
- Never fade the original card and then clip it. The card content fades out first, the card body narrows within 420ms, and the compact context card takes over after a delay. Collapsing reverses the sequence.
- The compact context card keeps the category, status, title, summary, progress, estimated completion time, last update time, all execution steps and the deliverable state. Information may be rearranged, never removed.
- On mobile, the layout stacks vertically. The compact context card is 190–258px tall and the chat workspace takes the rest. On short screens the compact card scrolls itself, so all original card information stays reachable.
- The task workspace on the right (or below) shows the current status, execution path, task history and past deliverables. Task notifications and recent messages are merged into the task history.
- `ready/saved` deliverables render as file cards in the page and can open a full preview. `generating` may only be labeled "预计交付/生成中" (expected / generating) and never counts as a past deliverable.
- The task history and deliverables areas scroll independently. The input stays fixed at the bottom of the workspace and remains visible when the virtual keyboard appears.
- There is an explicit "收起" (collapse) button, and Esc also exits.
- Collapsing blurs the input but keeps the task's unsent draft.
- Switching cards exits focus mode. The exiting layer keeps its focused geometry, so it never grows back into a large card before leaving.
- The current card's React key is bound only to `cardId`, never to a transition token. Otherwise the input remounts when the animation ends and loses the cursor or the Chinese IME state.

## 10. Global search

The entry sits right below the sidebar's "新建任务" button. The shortcut is `Cmd/Ctrl + K`.

Searched fields:

- Task history: full title, short title, category, summary, status, deliverable names.
- Task templates: name, category, description, default task description, deliverable names.

Results are grouped into "历史任务" (task history) and "任务模板" (task templates):

- Clicking a past task opens its task card.
- Clicking a template opens the template library pre-filtered by the template name. It never creates a task directly.
- No results shows a clear empty state.

## 11. Inbox

On PC, the inbox is a right-side drawer with:

- 待您处理 (needs your action): red exclamation mark; clicking opens the task.
- 新交付物 (new deliverable): gold chest; clicking opens the deliverable preview directly.
- Running updates: blue progress ring; clicking opens the task.

The unread count is computed live. The inbox supports marking one item read, marking all read, closing by backdrop and closing by Esc. Close the inbox before opening a deliverable, so two right-side drawers never stack.

## 12. Sidebar settings

The three-dot menu in the account area contains:

- A notifications and reminders toggle.
- A motion and haptic feedback toggle.
- The default delivery location, the results library.
- Language and form of address, shown as "简体中文 · 您".
- Keyboard shortcuts.
- Help and feedback.
- The product name, HaiTun Agent.

The toggles must actually affect the demo. The notifications toggle controls the unread badge. The motion and haptics toggle turns off the chest loop animation, the celebration animation and mobile vibration together.

## 13. New task and templates

- `Cmd/Ctrl + N` opens the new-task chat from any main page.
- The first screen of a new task has the dolphin logo, "有什么可以帮您" (how can I help you), preset task types and a central input.
- Sending the first description creates the task and **enters that task's split chat focus** (context on the left, chat on the right) instead of staying on local bubbles in the new-task page.
- The attachment entry must confirm which files were selected.
- The template library shows saved templates by default. "新建模板" (new template) appears only inside the template library.
- "使用模板" (use template) only pre-fills the new-task chat. It never creates a task silently.

## 14. Deliverable reward feedback

- The gray chest is not clickable, and its title is "交付物生成中" (deliverable generating).
- The gold chest signals that it can be claimed with a subtle breathing animation and sparkles.
- Clicking the chest plays a 430ms opening with 9 coins scattering, then opens the right-side preview.
- "保存到成果库" (save to results library) plays a wider coin celebration and writes `deliveryState="saved"` after about 820ms.
- Saving does not change the task status.
- When motion is off in settings or the system has `prefers-reduced-motion` on, keep the state feedback but shorten or remove the motion.

## 15. Accessibility and keyboard

- Every icon-only button has a Chinese `aria-label`.
- Drawers use `role="dialog"` and `aria-modal="true"`.
- Sidebar settings use `aria-haspopup="menu"` and `aria-expanded`.
- Enter and Space open a sidebar task row.
- The left and right arrow keys switch task units. Esc closes layers in order: deliverable, inbox, settings, search, chat focus, sidebar.
- Ordinary arrow keys inside an input or textarea never switch cards.
- On mobile, inputs and textareas use a font size of at least 16px, so iOS does not zoom the page on focus.

## 16. Acceptance checks

1. A search of all user-visible copy in the repository finds no "你", only "您".
2. The task overview has exactly the same name in the sidebar, card, top bar, back button and chat title.
3. User feedback analysis at 46% can still open its gold interim deliverable, and after saving the task is still working.
4. Meeting action item sync shows completed with no chest.
5. The continuous task shows "本轮巡检进度 64%" (64% of this inspection round) and no completion countdown.
6. Switching once each with the arrows, the keyboard, the pagination dots and dragging moves the card and chat in and out together.
7. With unsent drafts typed in two tasks, switching back and forth never mixes the drafts.
8. With the sidebar collapsed on the task templates page, the top-left corner can still expand it.
9. Global search can hit one past task and one template, and the template result only opens the template library.
10. All three inbox notification types are clickable, and the unread count changes with each action.
11. With motion and haptic feedback off, the chest stops breathing and the phone stops vibrating.
12. On desktop and mobile, typing in a task chat shrinks the card, shows the context details and expands the chat history.
13. `npm run lint`, `npm run build` and `npm test` all pass.
14. After a refresh, the dolphin logo, the dark sidebar background and its light text still render, and no network request hits an image optimization route with a 4xx.
15. The toggle's vertical position, size and material are identical before and after expanding or collapsing the sidebar on desktop.
16. A 900px-wide desktop and a 390px-wide phone show no horizontal overflow, clipped cards or a covered top bar.
17. The inbox opens, deliverable downloads give clear feedback, and saving a result shows the chest opening and the coin shower.

## 17. Workbench interaction details

- Selecting a task in the sidebar or search goes straight to split focus (`chatExpanded`). On the card surface, clicking the card body (anything except the chest, delete, step pager and bottom signal button) enters split focus. The swipe layer's `setPointerCapture` swallows child `click` events, so open on `pointerup` when the swipe threshold was not crossed; `onClick` alone does not work.
- Selecting a task in the sidebar does not move it to the top, because reordering on select fights with switching.
- The top bar "新建任务/聊天" (new task / chat) button is not bound to `⌘/Ctrl N`, which browsers use for a new window.
- Without a todo, the task card shows one activity line: waiting to continue, working, preparing delivery, or turn done ("本轮已完成").
- `FocusChatThread` sticks to the bottom only within 60px of it, and a new slice containing `role=user` forces it down. The live thinking box follows the same rule; never set `scrollTop=scrollHeight` on every token. The stick effect is batched with `requestAnimationFrame` and cancelled in cleanup.
- `FocusChatThread` shows two blocks per finished turn: "已调用 N 个工具" (called N tools, expanded by default) and "已思考" (thought, via `stripToolMarkersFromReasoning`, collapsed, with `thinking_ms` in the header). The task summary display falls back to `plainTextFromMarkdown`.
- The assistant action bar is hidden while streaming.
- `Enter` sends; `Ctrl/Cmd+Enter` and `Shift+Enter` insert a newline. Pasting or dropping files equals the paperclip (`useComposerFileDrop` + `filesFromClipboard`); plain text paste is not intercepted.
- Attachment types without in-page preview use `aria-disabled` (a `disabled` button has no tooltip and cannot take focus) and offer a download button.
- After a Gateway restart on a new random port, an old tab cannot reconnect and can only show a notice. Under `npm run dev` the watchdog probes Vite, whose proxy has no `/health`.
- The SPA shows no survey. Do not call `/ui/prefs/survey`; it is kept only for older clients.
