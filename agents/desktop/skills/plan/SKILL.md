---
name: plan
description: Plan mode — decompose a complex task into small, ordered, executable steps and write them to a Markdown plan file. Do NOT implement. LOAD before starting a large or unfamiliar task, or when the user says "先做个计划" / "规划一下" / "别直接写". Distinct from task-planning (the in-session todo list) and clarify (asking the user).
category: agent
---

# Plan mode (planning up front)

**Purpose**: before working on a complex task, break it into small steps and write them as an **executable Markdown plan file**.
This skill **plans only and does not implement**. Stop once the plan is written and hand control back to the user for review.

## Boundaries with neighboring skills

| skill | What it is | When to use |
|-------|--------|--------|
| **plan (this skill)** | Breaks the task into small steps and saves them as a **Markdown plan file on disk**; touches no code | Planning **before starting** a complex/unfamiliar task |
| **task-planning** | Keeps an **in-session** execution checklist with the `todo` tool, ticked off as you go | When already executing and you need to track progress |
| **clarify** | **Asks the user** when information is missing or a choice is needed | When requirements are unclear or the user must decide |

In one line: **plan writes "how to do it" to a file, task-planning tracks "how far along" in the session, clarify asks the user "what exactly do you want".**

---

## When to LOAD

### Plan first

| Signal | Example |
|------|------|
| **Multi-file / multi-module changes** | Adding a feature that spans session/gateway/channel |
| **Unfamiliar code area** | First time touching a subsystem; understand it before acting |
| **Several viable architectures** | JSONL vs SQLite for storage, sync vs async |
| **The user explicitly asks for a plan** | "先做个计划" ("make a plan first"), "规划一下别直接写" ("plan it, don't write it yet"), "分步来" ("go step by step") |
| **Risky/irreversible** | Migrations, refactors, deleting data: write the steps and verification first |

### Do not plan (just do it / use another skill)

| Situation | Instead |
|------|------|
| **Done in one or two steps** | Just do it; at most use `todo` (task-planning) |
| **The requirement itself is unclear** | Ask the user with `clarify` first; do not break down a vague requirement |
| **Pure conversation / read-only query** | Answer directly |
| **Already executing** | Track with `todo`; do not open a formal plan file midway |

---

## Plan file

### Location and naming

Write to `docs/superpowers/plans/` (if it does not exist, create a directory of that name in the workspace), named:

```
docs/superpowers/plans/<YYYY-MM-DD>-<kebab-slug>.md
```

Example: `docs/superpowers/plans/2026-07-13-add-plan-skill.md`. Use **today's real date**; the slug is short English with hyphens.

### Structure (copy this skeleton)

```markdown
# <Task title>

> **Goal:** <one sentence on what to achieve>

**Design Spec:** <link the matching docs/superpowers/specs/….md if any; otherwise delete this line>

---

### Task 1: <step title>

**Files:** `<paths of files to create/modify>`

- [ ] <specific, verifiable action>
- [ ] <specific, verifiable action>

---

### Task 2: <step title>

**Files:** `<path>`

- [ ] <action>
```

### Breakdown principles

- **3–7 Tasks**, ordered by **dependency**. Each Task is a small step that can be completed and verified on its own.
- For each step, state **which files change** + **the specific actions** (use `- [ ]` checkboxes so they can be ticked during execution).
- **Do not shatter it into 15 micro-tasks**, and do not cram a whole feature into one Task.
- **Verification/tests**: give tests their own Task only when the user asks or project convention requires it.
- When a third-party library is involved, **name it in the plan** (version, why it was chosen), and make "add a new dependency" an explicit step for review.

---

## Recipes

### A. Generate a plan

```
1. Read the relevant code/spec to understand the current state (read / find_files / delegate research to a subagent)
2. Requirement unclear → clarify first; do not force a breakdown of a vague requirement
3. Write the file using the skeleton above → write(file_path="docs/superpowers/plans/<date>-<slug>.md", …)
4. Stop. Give the user a one-sentence summary + the plan file path, and hand back control.
   Do not start implementing along the way.
```

### B. Revise a plan

```
User feedback → edit the matching Task in the plan file (change actions, add/remove Tasks, reorder)
→ hand back to the user for review again
```

### C. From plan to execution (outside this skill)

```
User approves → switch to execution: carry progress in task-planning's `todo`,
do one Task at a time, and tick [ ] to [x] in the plan file when each is done.
```

---

## Do not

- **Do not change production code while writing the plan.** The core of plan mode is "do not implement".
- Do not turn a polite wrap-up ("ask the user whether they are satisfied") into a Task.
- Do not force a breakdown when requirements are unclear; that is `clarify`'s job.
- Do not open a plan file for a simple task just to "look professional".
- After writing the plan, do not go ahead and implement on your own; wait for the user's approval.

---

## Related

- **Progress tracking during execution**: `skills/task-planning/SKILL.md` (`todo` tool)
- **Asking the user to clarify/choose**: `clarify` tool
- **Final self-check**: `skills/task-self-check/SKILL.md`
- **Past plan examples**: `docs/superpowers/plans/*.md`
