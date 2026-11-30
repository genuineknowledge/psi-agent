---
name: subagent-orchestration
description: Spawn a background child Agent via background_start/stop + subagent_plan/wait/chat. LOAD for isolation or parallelism. NO subagent_run — subagent = new background Agent process recipe.
category: agent
---

# Subagent orchestration

## Call-surface rules (avoid spinning)

- The only callable subagent tools are `subagent_plan` / `subagent_wait` / `subagent_chat`, plus `background_start` / `background_stop` / `background_list` from the recipe.
- **Never** call the removed `subagent_run` / `subagent_stop` / `subagent_list`, and never invent other `subagent_*` tools.
- Parameter names follow this skill's input tables and this turn's tool schema.
- If the call returns `Tool … not found`, invalid JSON arguments, `unexpected keyword` / missing required: **stop retrying with renamed tools or tweaked arguments at once**. Rescan this turn's `tools` and this skill's input tables, then call again. After two such failures in a row, the runtime refuses further calls and sends an explanation.

## Definition

**Subagent = a new background Session** (its own channel + its own history). Inside the Gateway it **reuses the AI the main Agent is already linked to** by default (no separate `psi-agent ai`, no dependence on keys in environment variables). Only when the Gateway is unreachable does it start ai+session standalone.

| Removed (forbidden) | Use instead |
|----------------|------|
| `subagent_run` / `subagent_stop` / `subagent_list` | This skill's recipe |
| `bash` + `channel cli` to reach the child Agent | **`subagent_chat`** |
| Hand-written Named Pipe paths | **`subagent_plan`** (the child channel uses **TCP** on Windows) |

**Silence rule (important):** Steps 1–7 are internal. **Do not** narrate each step to the user ("starting AI", "path resolved", "let me check the protocol" and so on). At most say in one sentence at the start that you are dispatching a child Agent, and **give a summary of the result at the end**. When debugging a failure, state the blocker briefly; do not paste long self-talk.

---

## When to use

Use this recipe when a bounded task needs a **separate Session**. For a fixed multi-step pipeline, prefer
`method`. If it takes only a step or two,
→ do it directly in the main Session. **Never** start a second Gateway.

---

# Recipe steps (inputs / outputs)

## Step 1 — `subagent_plan`

| Input | Notes |
|------|------|
| `session_id` | Empty = new `sub-xxxxxxxx`; to follow up with the same child Agent, pass its original id |
| `workspace` | Empty = current workspace |

**Output JSON (key fields):**

| Field | Use |
|------|------|
| `ok` | Continue only if `true` |
| `reuse_parent_ai` | `true` = Gateway mode; **skip** Steps 3–4 (no child AI) |
| `session_id` | Child session id |
| `ai_socket` / `channel_socket` | For later wait / chat |
| `ai_process_id` / `session_process_id` | In Gateway mode `ai_process_id` is empty |
| `ai_command` / `session_command` | The `command` for `background_start` (in Gateway mode `ai_command` is empty) |
| `shell` | `powershell` on Windows; **must** be passed to `background_start` |
| `repo_root` | The `cwd` for `background_start` |
| `gateway_url` | The resolved Gateway address (for debugging); empty in local mode |
| `binding_source` | `gateway` / `process` / `standalone`: where the parent parameters came from |

**Credentials (the user never has to export a key manually):**

1. **Gateway mode (default)**: auto-discovers the Gateway → `GET /sessions` + `GET /ais` → reuses the parent **`ai_socket`** and spawns only the child Session.
2. **Three-part mode (no Gateway)**: the parent Session process reads `--ai-socket` from its own **`sys.argv`** (the same value it was started with), and `subagent_plan` reuses the parent AI directly (`binding_source: process`). **No extra registration file needed.**
3. **Standalone fallback**: when the Gateway is unreachable and the parent AI socket is not ready, a child AI is started; credentials come from the Gateway spawn-config, **the `psi-agent ai` command registered through `background_start`**, or env (last).

`ok: false` → the Gateway is unreachable, the parent AI socket is not ready, and there are no standalone credentials. **Do not** pretend an agent was dispatched.

---

## Step 2 — `background_list` (optional)

Check whether `{session_id}-session` is already running (Gateway mode has no `-ai` process). If it is `alive` → jump to Step 6.

---

## Step 3 — Start the AI — `background_start` (only when `reuse_parent_ai: false`)

If plan returned `reuse_parent_ai: true`, **skip this step and Step 4** (the main Agent's AI already runs inside the Gateway).

| Input | Value |
|------|-----|
| `command` | plan's `ai_command` |
| `process_id` | plan's `ai_process_id` |
| `cwd` | plan's `repo_root` |
| `workspace` | plan's `workspace` |
| `shell` | plan's `shell` |

**Output:** `{ "ok": true, "process_id", "pid", ... }`. On failure, stop; do not continue.

---

## Step 4 — `subagent_wait` (AI socket, standalone only)

| Input | Value |
|------|-----|
| `socket` | plan's `ai_socket` |
| `timeout_seconds` | `30` |

Skip in Gateway mode (`reuse_parent_ai: true`).

**Output:** `{ "ok": true, "message": "ready" }`

---

## Step 5 — Start the Session — `background_start`

| Input | Value |
|------|-----|
| `command` | plan's `session_command` |
| `process_id` | plan's `session_process_id` |
| `cwd` / `workspace` / `shell` | Same as Step 3 |

Then **`subagent_wait`** with `socket` = plan's `channel_socket`.

---

## Step 6 — Send the task — `subagent_chat`

| Input | Value |
|------|-----|
| `channel_socket` | plan's `channel_socket` |
| `message` | Self-contained task text (see the template) |
| `timeout_seconds` | `600` (adjustable) |
| `workspace` | `plan.workspace` (must match the child Session's `--workspace`) |
| `require_files` | `true` when the deliverable is a file |

**Output:** `{ "ok": true, "text": "<child Agent reply text>", "files": [...], "missing": [...] }`. `text` holds only the final text, **with no reasoning stream**; `files` are the `[SEND:]` files verified to exist.

To follow up with the same child Agent: keep the `session_id` and **repeat only Step 6** (skip Steps 3–5).

### Task template

```markdown
## Objective
<one-sentence completion criterion>

## Scope
Workspace: <path>

## Deliverable
Use the write tool to save every result as a file (one .md per chapter); paths must be under Workspace.
The reply body lists only the files, one per line:
[SEND:<absolute-path>]
Do not paste the full text; no written file means the task is not done.

## Constraints
Do not start a Gateway or any other psi-agent.

## Context
<only the necessary paths and snippets>
```

---

## Step 6.5 — Verify and correct (required for file deliverables)

1. Verify files only when `require_files=true` (the deliverable is a file):
   - `ok=false` or `files=[]` → the child Agent delivered no file.
   - Plain-text subtasks (`require_files=false`): verify only `ok` and `text`; `files=[]` is normal.
2. Correct (at most once): send another `subagent_chat` with the same `session_id`,
   whose message = the original task + the child Agent's missing list / original error text,
   asking it to "call write to save the files, then reply with the [SEND:<absolute-path>] list".
3. If verification still fails → mark that subtask failed and stop that branch.
4. To merge into .docx / summarize: read the paths in `files` directly with bash / python,
   and have the tool result return only statistics (word count, chapter count, file size).
5. Never use sessions_export / sessions_history to move the child session's text back into the parent context.

---

## Step 7 — Clean up — `background_stop`

When you will not reuse the child Agent: `background_stop(session_process_id)`. If `reuse_parent_ai: false`, also stop `ai_process_id`. **Do not** stop the main Gateway's AI.

**Output:** `{ "ok": true, "status": "stopped", ... }`

N child Agents in parallel: run Steps 1–7 for each `session_id`; merge the results with **structured-output-tables**; stop them all.

---

# Parallel example (two branches, P / C skills)

In the same turn:

1. `subagent_plan` ×2 (different `session_id`s)
2. `background_start` for each branch (session; no ai step if `reuse_parent_ai`) → `subagent_wait` (channel)
3. `subagent_chat` for each branch (different tasks)
4. Merge into a table for the user
5. `background_stop` for both branches (session only; also stop ai when standalone)

**Do not** narrate these internal steps to the user as you go.

---

# Anti-patterns

| Wrong | Right |
|------|------|
| Narrating the spawn debugging step by step | Run silently; report only the result or blocker |
| Git Bash + `channel cli` + Named Pipe | `subagent_plan` + `subagent_chat` |
| Omitting `shell` (Windows defaults to bash) | `background_start(..., shell=plan.shell)` |
| Not stopping after spawn | Step 7 |
| The child Agent replies with text only and writes no file, and the parent treats the text as the deliverable | `subagent_chat(..., workspace=plan.workspace, require_files=true)`; `files=[]` means correct the child Agent |
| Using sessions_export / sessions_history to move the full text back into the chat as a fix | Forbidden; read the file paths on disk directly and return only statistics |

---

# Self-check

- [ ] `subagent_plan` → `background_start` ×2 → `subagent_wait` ×2 → `subagent_chat` → summary for the user
- [ ] No step-by-step self-talk
- [ ] `background_stop` has run
- [ ] No Gateway started
- [ ] The subtask reply contains `[SEND:<absolute-path>]` and `files` is non-empty
- [ ] sessions_export / sessions_history were not used to recover text
- [ ] When a subtask wrote nothing to disk, it was corrected first instead of treating the text as the result
