# SPA v2: task-driven workbench

A React 19 + Vite desktop console in which a task is a Gateway Session. `GET /` serves `/spa-v2/index.html`; old `/spa*` paths redirect there. Gateway endpoints and `/health` are in `src/psi_agent/gateway/AGENTS.md`, UI design in `DESIGN_SPEC.md`, stylesheet rules in `CSS_ARCHITECTURE.md`. This file covers SPA behavior and contracts.

## Conventions

- No module-level mutable globals (shared bare `let` / `Map`, state on `window`). Use props, context or an owned module API; share via event broadcasts like `services/useAuthAccount.ts`.
- Formatting functions (`formatThinkingDuration`, `formatMessageClock`, `thinkingHeaderWithDuration`, `labelAisForDisplay`, `maskApiKeyTip`) take `t` from `useI18n()` and use the `time.*` / `models.*` keys. Never hard-code Chinese in them: comparing dictionary key sets cannot find text generated outside the dictionaries.
- `npm test` runs vitest; DOM tests declare `@vitest-environment jsdom`.
- The Gateway (`http://127.0.0.1:8765/`) serves `dist/`. After a source change, run `npm run build` and restart the Gateway so it picks up the newly hashed assets.

### Hidden overview and templates

`SHOW_OVERVIEW_AND_TEMPLATES = false` (`haitun-agent/uiSurface.ts`) hides the task overview and task templates from the sidebar, search, card stack and new-task page. The code and data of `OverviewCard`, `TemplateLibrary` and `INITIAL_TEMPLATES` stay; set it to `true` to restore them.

## Connection watchdog and reconnect

| Layer | File | Behavior |
|----|------|------|
| Read timeout | `services/sse.ts` | Per-read idle timeout `DEFAULT_SSE_IDLE_TIMEOUT_MS`; on timeout, `reader.cancel()` and throw `SseIdleTimeoutError`. `idleTimeoutMs<=0` is for tests only. Keep it at about 6 times the server keepalive interval, and shorten it with the keepalive |
| HTTP timeout | `services/api.ts` | 30s by default (`GatewayTimeoutError`); 120s for `/titles/generate` and `/summaries/generate`; 60s for auth forwarding, which must exceed the Gateway's upstream cloud timeout. A new long-running API passes `timeoutMs` |
| Watchdog | `services/health.ts`, `services/useGatewayHealth.ts` | Probes `GET /health` every 30s while visible and at once on `visibilitychange` / `online`; failures back off at 2/5/10/30s. `404` is an old Gateway: keep probing, show no banner. `offline` = unreachable; `degraded` = `spa_v2=false`. `reconnectNonce` increments on each offline-to-online transition |

Offline and degraded banners never block chat. A timeout shows "connection lost" and probes at once. The interrupted turn is **never resent automatically**, since a resend would be stored twice. After reconnecting, refetch `/sessions`, `/titles`, `/summaries`, and the current `/history` only when not streaming.

Tests: `services/sse.test.ts`, `health.test.ts`, `useGatewayHealth.test.ts`, `api.test.ts`.

## Data mapping

```text
Task card          <-> Gateway user Session (all workspaces)
New task           <-> POST /sessions + POST /titles + first chat SSE (multipart), then split focus
Relocation         <-> POST /sessions/{id}/relocate; pin and new-deliverable keys follow the new id, files stay
Chat               <-> POST /sessions/{id}/chat
Title              <-> first user message (titleFromHistoryMessages) -> POST /titles, never /titles/generate
History            <-> GET /sessions/{id}/history
Card step N/M      <-> GET /sessions/{id}/todos
Split-view history <-> GET /sessions/{id}/todo-segments
Summary            <-> POST /summaries/generate (after a successful turn, or when missing)
Path defaults      <-> GET /defaults (agent + workspace + appdata)
```

- **Titles**: `ensureHistory`, `refreshHistory` and each successful turn `POST /titles`. A chat with no user message leaves the title alone, or an early read overwrites the optimistic title. Only a Stop rollback with `emptyMeansDefault` restores the default.
- **Workbench identity `fp`** hashes the normalized `GET /defaults.appdata` path, not the origin, because the port changes each start. `key={fp}` remounts and isolates preferences. Partitioned localStorage keys: `gw-v2:{fp}:workspace` / `agent` / `pinned-task-ids`, `spa-v2:{fp}:pending-deliveries` / `selected-ai`. `spa-v2-ai-aliases` is keyed by `aiConfigKey`, unpartitioned. Boot fails with a notice when `appdata` is missing.
- **Switching workspace or agent pack** (`WorkspaceGate`) changes only new-task defaults; existing tasks keep their bindings. Settings and advanced settings are two pages of one dialog (`Esc` returns to the main page, then closes); never stack a second `HubDialog`.
- Legacy workspace preferences `*-workspace`, `workspace` and `haitun-workspace` are ignored.

### Boot and model pool

```text
App            -> GET /defaults -> bind fp -> pick workspace / agent (partitioned preferences win)
Workbench boot -> GET /sessions + /titles + /summaries
               -> hydrateAiForSessions() (reads the pool; never revives or deletes)
               -> setTasks (never skips sessions because the pool is empty)
               -> openModelsOnce if the pool is still empty
Free model     -> keep connected models; with no free entry, createAi(DEFAULT_REMOTE_AI) and select it
Send           -> gateModelSwitch (see the next section)
```

- Prefer the stored selection over `ais[0]`. **Never delete a connected model automatically**; the row's delete button removes every instance with the same `provider+model+api_key+base_url`. A newly connected model becomes current.
- Deleting an AI does not cascade to Sessions. On the task's next chat, its old `ai_id` is rebound to the selected model's config (the free default only when the pool is empty), through the recipient prompt.
- `labelAisForDisplay` collapses identical configs, separates free entries from own keys (last four characters) and numbers duplicate names.
- The free-model sentinel `haitun-default` in `services/bootstrapAi.ts` is a contract with the Gateway; see the free-model key substitution section of `src/psi_agent/gateway/AGENTS.md`.

## Recipient prompt before a model switch

A task's chat reaches a new destination by **rebinding** (the bound AI was deleted) or by **change** (the recipient differs from the approved one, or none was approved). **The Gateway decides**, per the recipient guard in `src/psi_agent/gateway/AGENTS.md`; the SPA stores no baseline.

- `checkModelSwitch` (`services/modelSwitch.ts`) reads `GET /sessions/{id}/recipients` (recipients, `revision`, `approved`). Approved and unchanged: send with `expected_recipients=<revision>`. Otherwise open `haitun-agent/ModelSwitchDialog` and, after "continue", send with `approve_recipients=<shown revision>`. On 409, return to `gateModelSwitch`, at most 3 rounds. **A retry never approves by itself**; only a revision shown in the dialog is sent as `approve_recipients`.
- Destinations are typed backends (`ai` / `router`), previewed with `?backend_type=&backend_id=`. A deleted bound Router blocks (`router-gone`) and is not an AI rebind. With an empty pool and a configured cloud URL, the free default is a previewable destination, created only after approval; without one, block (`no-target`).
- Approval covers the exact destination. `applyApprovedSwitch` runs `clone_from` only for the previewed target. If the target, old id, preview list or revision changed, or the clone lists something other than the preview (then `DELETE /ais/{old id}`), it returns `stale` and the dialog reopens.
- "Start from a clean context": after `verifyFreshTarget`, create a task on the same backend with the old workspace and agent pack. The free default goes only through `ensureExactDefaultAi` (reuse the identical entry, create when the pool is empty, else `null`). If `sessionMatchesPreview` fails, delete the new session and send nothing. A 409 on the first message reopens the dialog through `confirmFreshStartAgain`, not `gateOnce`, which accepts history-less sessions directly.
- A failed `/recipients` lookup blocks when a rebind is pending or the binding is a Router.
- One dialog at a time: other cards queue on `modelSwitchLockRef`, and a second send from the same card is rejected, keeping the draft. After every `await`, recheck that the workbench and task still exist and that the card's `modelSwitchEpochRef` epoch is unchanged; deleting a task increments it.
- A 409 on the summary fetched when opening a task means "no summary". Changing the current model in the pool never prompts.
- Tests: `modelSwitch.test.ts`, `ModelSwitchDialog.test.tsx`, `HaiTunAgentWorkspace.modelSwitch.test.tsx`.

## Task cards and progress

- `phase` runs `advance` -> `deliver` -> `done` (`taskProgress.resolveTaskProgress`), and `applyTaskProgress` is its only writer. With a Session `todo`, show its real steps and `N/M`; without one, a single activity line. Never draw fake steps or a heuristic percentage.
- A successful turn sets `turnSettled=true` and `phase=done`, but with a todo, checkmarks and progress follow the AppData list and are never forced full. "Turn done · N/N" shows only when every item is completed. Items still `in_progress` at turn end get a toast only; the file on disk is untouched. Polling an empty todo never moves `done` back.
- `tasks` is ordered by most recent chat: new tasks prepend, boot reverses the Gateway's creation order, sending calls `bumpTaskToTop`. Pins affect only sidebar order; stale pin ids are pruned after bootReady.
- Each task has its own streaming state (`AbortController`, SSE epoch, timeline); stop affects only the current task.

Card interaction and layout details are in `DESIGN_SPEC.md` section 17.

### Needs your input (`app.pending`)

The list counts only `status===attention`, one row per pending Method question in the `attentions` of `GET /sessions` (`taskSignals.pendingEntries`), deduplicated by `run_id`+`request_id` within a workspace. `PendingList` sends the text from `buildPendingAnswerMessage` as an ordinary chat message, and the model calls `run_method_resume`. No HTTP route is involved.

- The first line is `[pending-answer] run_id=… request_id=…`, and the answer sits in an ```` ```answer ```` fence one backtick longer than the longest run in the answer. Only text inside the fence counts, because the Session appends a per-turn context block.
- `pickAnswerTarget` relies only on the session's `method_resume` (`null` is unverified, not `false`) and `agent_id`, in order: (1) `origin_session_id` with its pack present; (2) `agent_id` equal to `origin_agent` and `method_resume===true`; (3) for old runs with no origin, exactly one usable session in the workspace with `method_resume===true`; (4) otherwise blocked (`no-usable-session` / `open-original-task`). Never choose by sidebar order or because one session is left.
- When the recorded pack directory is gone, `sessionToTask` marks the card `attention` and names the path.

## Chat

- **Failure and retry**: `normalizeFailedTurns` marks a turn without a complete reply `failed`. The undo arrow moves the user message and attachments back to the composer. `RetryReconcileDialog` (bound to its cardId) lists the previous turn's effects, and attachments are read only after the user continues (`restoreRetryAttachments`). Attachment 409 `upload_changed`, 404 `upload_missing`, no permission and `needs_reselect` go into `unresolvedAttachments[cardId]` with reasons. Every submit path (`sendMessage`, `enqueueFollowUp`, `flushQueuedSend`) goes through `submitBlockedReason`; disabling the button alone misses Enter and queued sends. A history stub (`data: ''`) never becomes a 0-byte `File`: `restoreFailedDraft` takes only files with bytes and marks stubs `reselect`. Tests: `retryFlow.test.tsx`, `retryReselect.test.tsx`, `tests/psi_agent/gateway/browser/test_retry_reconcile_playwright.py`.
- **Regenerate** exists only on the last complete assistant bubble, the only one `runChatTurn` streams into. Feedback is in memory only.
- **Stop**: without a queued send, withdraw this turn's optimistic messages and restore the composer, without marking `failed`. With one, withdraw the bubbles and send the queue in `finally` (`bypassSuppress`). Never `refreshHistory` right after Stop: it races with the Session discarding the turn and brings the user message back as failed. The stop button uses `pointerdown` plus a brief `suppressSubmit` so one click cannot resend. `streamEpoch` and `signal.aborted` drop late events. `readSSE` ends on `data: [DONE]` without waiting for the connection to close.
- **Pre-send queue** (`queuedSends[cardId]`, one per card, replaced on requeue):

  | Turn outcome | Queue |
  |----------|----------|
  | Success | Hide the chip, park it in `deferredQueueFlushRef`, stay busy until `refreshHistory` finishes, then send. A manual send in the idle gap would bump `streamEpoch` and lose the queue |
  | Stop / abort | Send at once via `queueMicrotask` |
  | Failure (401, network, empty completion) | No chain send; restore the composer and toast `app.queuedSendHeld` |
  | Epoch superseded | Restore the composer and toast |

  Quick actions never queue while streaming.
- **Streaming**: the answer must stream in the live turn; never hide the bubble behind `!isLiveAgent`. `MarkdownBubble` (`haitun-agent/markdown-bubble.tsx`) needs `memo` + `useMemo(renderMd)` + `useDeferredValue`, and `hljs.highlightAuto` in `renderMd` must pass `AUTO_LANGS`. Test: `tests/psi_agent/gateway/test_spa_v2_stream_render.py`.

Scrolling and input keys are in `DESIGN_SPEC.md` section 17.

### Process timeline and turn settlement

SSE `reasoning` `kind` (`thinking` / `tool_call` / `tool_result`) is unrelated to `/history` provenance `kind`. In `services/turnProgress.ts`:

- Only `tool_call` lines are sealed. The trailing line is only "planning next step" or "writing reply", and the former never enters `lines`.
- Only `reasoning.kind === "tool_call"` splits content. `sealContentBeforeTools` moves earlier content into `message.interimText`; at turn end `settleContentSegments` keeps the last segment as `message.text`. A Markdown `---` is not a boundary.
- At turn end, thinking goes to `message.reasoning` and sealed lines to `message.tools`. `historyToChat` restores `tools`, `reasoning`, `created_at` and `thinking_ms` from `/history` when present.
- The task summary comes from a separate `POST /summaries/generate` round, never from the last reply.

### Rendering safety

- `renderMd` turns raw HTML into text, parses with `DOMParser`, cleans against tag and attribute allowlists, and only then serializes for `innerHTML`. Never set `template.innerHTML` and `append`: that activates inert content before cleaning. Math is spliced in after cleaning. SVG previews go through `sanitizePreviewSvg` and are refused (`preview.svgUnsafe`) if no `<svg>` survives. HTML file previews use an iframe with an empty `sandbox`.
- `tests/psi_agent/gateway/test_spa_v2_html_sinks.py` scans `src/**/*.{ts,tsx}` for markup sinks (`innerHTML`, `dangerouslySetInnerHTML`, `srcdoc` and similar), and each must match `REGISTERED_SINKS`. Register a new sink in the same change. `utils/renderBlobPreview.*.test.ts` pins third-party preview options (`docx-preview` gets `renderAltChunks: false`).

## History, attachments and deliverables

- `/history` arrives allowlisted, without `[SEND:]` / `[RECV:]`, with paths in `sends` / `recvs`. `historyToChat` still strips the markers and drops empty rows and leaked `schedule.silent`.
- `historyToChat` turns `sends` / `recvs` into `message.files` stubs (`data: ''` plus `path`), loaded through `GET /workspace/file` when opened. Keep attachment-only bubbles, or their chips vanish on refresh.
- Merging adjacent assistant rows keeps the last text segment (as `settleContentSegments` does), dedupes files by basename and takes `createdAt` / `thinkingMs` from the later row. A `user` row breaks the merge.
- `services/attachmentOpen.ts` maps `WorkspaceFileError` to `chat.attachmentUnresolved.open.*` only for known file states (a bare 404 is `missing`); network errors, timeouts and 500s keep their own error. With `unverified: true`, the preview shows `preview.unverified` and download asks `window.confirm`. Test: `haitun-agent/attachmentOpen.test.tsx`.

| Field | Meaning |
|------|------|
| `deliverables` | All deliverables of the Session, rehydrated from `/history` `sends` |
| `newDeliverables` | Unviewed ones; the gold chest and the sidebar badge depend only on this, and opening the chest clears it |
| `deliverablePaths` | basename -> `[SEND:]` path. Call `GET /workspace/file` without `root`, since an absolute SEND path gets 403 from the workspace guard. Show-in-folder (`POST /workspace/reveal`) needs a path |

- SSE `blob` writes `deliverables`, `newDeliverables`, and `deliverablePaths` when it has a `path`. Appending streamed text must keep `message.files`. The chest counts only assistant `sends`, never uploads.
- Downloads use an `application/octet-stream` Blob, never a `text/html` data URL. Heavy preview libraries load through dynamic `import()`. Preview layout rules are in `CSS_ARCHITECTURE.md`.

## Login (desktop account)

UI in `components/user-hub/HubLoginPanel.tsx`, logic in `services/authFlow.ts`. Gateway forwarding and credential storage are in `src/psi_agent/gateway/AGENTS.md`.

- **Tokens never reach the browser.** The page only calls `fetch('/auth/*')`; the Gateway holds credentials, including the registration `tempToken`. `needsComplete()` checks `registrationRequired`. If the Gateway's auth response shape changes, update `components/user-hub/__fixtures__/fakeAuthBackend.ts` too.
- `normalizePhoneDigits()` strips `+86`, `86` or `0086` before truncating to 11 digits. `AUTH_ERROR_CODES` and the `auth.error.<code>` i18n keys are the cloud's real `code` values; unknown codes show as is.
- Unconfigured `/auth/*` returns 404, which `getAuthStatus()` turns into `available: false` (a frontend-only field), and the UI shows local mode.
- `resolveAccountDisplayName` uses the cloud nickname unless it looks like a phone number or email, then `gw-user-name`, then `app.defaultUser`. It never shows the phone number.
- **Hard login gate.** When logged out, `authGate` in `HaiTunAgentWorkspace` opens a login dialog that cannot be closed, since the free model's key depends on login. Block all three close paths (✕, backdrop, Esc), which are spread over `HubDialog` and `UserHub`, and use `show={loginRequired || panel === 'login'}` so no other panel can replace it. `recheckAuthGate` runs after login. Only `available === false` or a thrown check lets the user through; offline leaves only retry. Test: `describe('硬门禁：不可跳过')` in `HubLoginPanel.smoke.test.tsx`.
- **Login expiring mid-session** arrives as SSE text (HTTP 200) and is detected by `looksLikeAuthTokenFailure` (`services/authExpired.ts`). `AuthExpiredDialog` opens only when already logged out locally or on the free sentinel model. Logging in again first calls `authLogout`, then opens the hard gate.
- The login screen shows no agreement text (`HubLoginPanel.smoke.test.tsx` guards this). A future agreement link must use `import.meta.env.BASE_URL`, because the SPA is mounted under `/spa-v2/`.
- `public/terms.html` and `privacy.html` are generated from the Markdown under `legal/` by `scripts/gen_legal_html.py`, checked in CI with `--check`. Do not edit them; bold text belongs in the Markdown.

## Local development

Vite proxies `/ais`, `/sessions`, `/titles`, `/summaries`, `/defaults`, `/auth`, `/workspace`, `/ui`, `/openapi.json` and `/health` to `GATEWAY_ORIGIN` (default `http://127.0.0.1:8765`) with that origin as `Origin`; the Gateway refuses any other Origin.

```bash
# Terminal 1: Gateway. Without --appdata it shares the installer's default AppData.
# --listen needs the http:// scheme.
uv run psi-agent gateway-desktop --listen http://127.0.0.1:8765

# Terminal 2
cd src/psi_agent/gateway/desktop/spa-v2
npm run dev
# -> http://localhost:5174/spa-v2/
```

