---
name: task-planning
description: Decide when multi-step work MUST use the session todo tool, decompose steps, and track progress. LOAD when starting or continuing complex work — not merely when the user says "make a todo list".
category: agent
---

# Task planning (session `todo`)

This skill is the authoritative convention for **when to create a todo list and how to maintain it**. Gateway / spa-v2 only **consume** a list once written (`N/M`, the current item). They do **not** decide for you whether to split the work. First decide whether a list is warranted, then act.

## In short

- **The user states the goal; the agent decides whether to split it.** Do not wait for 「帮我列个 todo」 ("make me a todo list").
- **`todo` is this Session's checkable execution list** (persistent, readable by the UI). It is not a questionnaire for the user.
- **Create a list only when splitting adds value; otherwise just do the work.** Never pad a list to look professional.
- **Once you write a list, you must maintain it as you go.** Never "create a list → repeat the table back → end the turn".

---

## Creating a list is a commitment (deliberately)

A **write** to `todo` (with `todos=`, whatever the `merge`) means you take ownership of this execution ledger. After that there are only three legitimate outcomes:

| Outcome | When | Requirement |
|------|------|------|
| **Finish** | Steps you can advance this turn | Tick items with `merge=true` as you go; mark relevant items `completed` and abandoned ones `cancelled`, then give the result summary |
| **Work until blocked** | Missing information, permission or an external dependency | Keep the current item's status honest; use `clarify` or one sentence to state the blocker; **do not** pretend the task is done |
| **Plan only, do not execute yet** | The user explicitly wants only a plan, e.g. 「先列出来别做」 ("list it first, don't do it") | Keep items `pending` (or only item 1 `in_progress`, then stop at once and wait for confirmation); the reply must say, in the user's language, **that the plan is saved and not yet executed**; **never** close with "called and done / task complete" |

**Forbidden (the core of this tightening):**

- Writing the list, pasting a Markdown progress table and stopping, with the disk still at `1/N`, as if the turn succeeded.
- When the user says 「调用一次 todo / 建 3–4 步」 ("call todo once / make 3–4 steps"), creating the list without acting and without declaring it is plan-only. The default is still to **advance item 1 immediately**. If the user only wants a demo of creating the list, use outcome three and say so clearly.
- Treating "I called the todo tool" as the deliverable.

A read-only `todo()` (no arguments) does **not** trigger this commitment.

---

## The gate (pass it first)

Ask three questions. If any answer is "yes", you **must** use `todo`. If all are "no", creating a list is **forbidden**.

1. **Several checkable steps?** Does the work need ≥3 independently checkable steps, or did the user pack several sub-goals into one request?
2. **Several outputs / files / a long tool chain?** Writing documents, editing several files, research plus drafting plus delivery, or an expected ≥3 rounds of tools?
3. **Easy to lose the thread?** Without a list, would you likely skip steps, repeat work, or be unable to check "what is left" at the end?

| Gate result | Behavior |
|----------|------|
| **Must create** | Before starting (or in the turn you find it got complex), write the plan with `todo(..., merge=false)` and advance item 1 immediately. **Product semantics**: `merge=false` opens a new sub-task segment in AppData (spa-v2 「任务历史」, task history) so the checklist can be replayed later |
| **Must not create** | Just do the work. Do not announce "let me make a plan" without writing `todo`, and do not write a decorative one-item list |
| **Upgrade midway** | You thought it was one step and it grew halfway → switch to "must" **in that turn**: restart with `merge=false` or add steps with `merge=true`. Restarting archives the previous segment |

### Must create (examples)

| Signal | Example |
|------|------|
| ≥3 dependent steps | Read materials → outline → draft → verify → `[SEND:]` |
| Several items at once | 「修 CI、改 README、再开 PR」 ("fix CI, update README, then open a PR") |
| Long chain | Many bash rounds / multi-file edits / browser research plus a report |
| Several deliverables | A full murder-mystery script + character cards + a Word bundle |
| Strong user signal | 「分步做」「别漏」「先计划再执行」 ("step by step", "don't miss anything", "plan first, then execute"); a strengthening signal, not the only condition |

### Must not create (examples)

| Case | Example |
|------|------|
| Done in one step | Read one file, answer one concept, run one command, fix one typo |
| Pure conversation | Translate, summarize, chat, clarify a concept |
| Short skill, ≤2 steps | A fixed one-shot recipe is enough |
| User wants only the result | 「别啰嗦，直接给答案 / 直接改」 ("no fuss, just give the answer / just change it") |
| A single clarify | Missing information → ask with `clarify`; do not use todo instead of asking |

### Gray area (use judgment, lean toward no list)

- Nominally 2 steps but each is heavy (for example "write a complete Word script") → split into **2–4** meaningful stages. Do not split into "write chapter 1 / chapter 2…" to inflate the count.
- You already have a clear verbal plan and will certainly finish this turn → executing it verbally is fine; you **may skip** `todo`.

---

## Relation to the UI / progress bar (deliberate)

- **A `todo` file exists** → the frontend can show `N/M` and the current item. That is a side effect of the list, not its purpose.
- **No `todo`** → the task can still have a sidebar and status. **Do not** create empty lists or fake steps to feed the progress bar.
- The agent is **not** responsible for a percentage ring, only for an honest list and timely status updates.

---

## Recipes

### A. Start (when a list is required)

```
Gate says a list is required:
  todo(todos='[
    {"id":"1","content":"…","status":"in_progress"},
    {"id":"2","content":"…","status":"pending"},
    …
  ]', merge=false)
  → start item 1 at once (never create the list and stop)
```

**How to split:** usually **3–7 items**, ordered by dependency. Each item is a **checkable output or stage** the user understands, not a micro-action.  
**`content` must be a string** (do not pass a list or object).  
**Do not** add "ask the user if they are satisfied" by default. **Do not** add "test/verify" by default unless the user asks or project convention requires it.

**No self-referential steps (deliberately tightened):** list items describe **the work itself**. Do not make "maintain the todo / reply to the user / update the progress bar / tick the list" a step. These meta-actions have no deliverable of their own, models often forget to tick them after replying, and the UI then stays on the last item `in_progress` forever.

| Do not put in content | Do this instead |
|-------------------------|----------|
| 「更新 todo 清单状态」 ("update todo list status") | Tick with `merge=true` as soon as a real step is done; **it takes no row** |
| 「回复用户 / 告知结果」 ("reply to the user / report the result") | Give the closing summary in the conversation; **it takes no row** |
| 「同步侧栏进度 / 给用户看 N/M」 ("sync the sidebar progress / show the user N/M") | The UI reads the file automatically; **it takes no row** |
| 「收尾 / 结束本轮」 ("wrap up / end this turn") | Speak after all real work items are `completed`; **it takes no row** |

Good final items: 「确认 `segment-test-b.md` 已落盘且内容正确」 ("confirm `segment-test-b.md` is saved and correct"), 「把结果 `[SEND:]` 出去」 ("send the result with `[SEND:]`"). These are still checkable outputs, not "click the tick".

**Soft constraint (deliberately not a hard failure)**: if a `todo` write matches self-referential wording, it is still saved with `ok=true` but returns `warnings[]`. Rewrite that item as a real step immediately. If an item is still `in_progress` at the end of the turn, the frontend shows a toast and does **not** change the status automatically (to avoid falsely reporting completion).

### B. Advance (interleaved with execution in the same turn)

```
Step done      → merge=true: mark it completed, the next one in_progress
New step found → merge=true: append it as pending
Step failed    → merge=true: mark it cancelled, append a revised item
```

**Only one `in_progress` at a time.** Mark `completed` as soon as a step is done; do not save all the ticks for the end.  
**After each checkable stage, write `todo` before moving on.** Maintenance is part of execution, not a closing bonus.  
**The last item is real work too:** when it is done, mark it `completed` with `merge=true`, **then** write the result summary. Never write "done" in the summary while one item stays `in_progress` on disk.

### C. Wrap up

```
Every relevant item completed (dropped ones cancelled); nothing in_progress on disk
→ give the user a result summary (what was done, how it was checked)
→ do not repeat the whole list unless the user asks for it
```

(All relevant items `completed`, abandoned ones `cancelled`, with no `in_progress` left on disk → give the user a result summary of what was done and how it was verified → do not repeat the whole table unless the user asks.)

If only some steps were finished this turn, the summary must state **done / in progress / not started**, and the status on disk must match. **If not everything is finished, do not close with 「本轮任务已完成 / 已完成」 ("this turn's task is complete / done").**

### D. Read only

```
todo()   # no arguments → full list + summary
```

---

## Silence and announcements

- Creating the list or changing status: **do not** announce "I updated the todo" step by step.
- Start: one sentence on the goal, or just start. End: the result summary.
- On long tasks, give one line of progress **between major stages** (what just finished, what comes next). This does not replace Execution Bias.

---

## Do not

- Do not put polite closings or clarify options into the todo.
- **Do not** make "update the list / reply to the user / sync the UI" a todo step (see "No self-referential steps" above).
- Do not use todo instead of `clarify` or a plain-language question.
- Do not create a one-item decorative list for the sidebar progress or to look like you are making progress.
- Do not treat "an unmaintained list existed" as the end (see "Creating a list is a commitment").
- Do not confuse this with goal tools such as `goal_set` (long-term goals across sessions). This tool only serves **the current Session's execution steps**.

---

## Related

- Tool: `tools/todo.py` (read with no arguments; write a JSON array; `merge`; self-referential content → `warnings[]`)
- Storage: AppData `todos/{session_id}.json` (also reads legacy `{workspace}/.psi/todos/`)
- Closing self-check: `skills/task-self-check/SKILL.md`
- Isolated sub-tasks: use a subagent, not todo — `skills/subagent-orchestration/SKILL.md`
