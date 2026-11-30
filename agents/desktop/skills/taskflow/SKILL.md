---
name: taskflow
description: "Manage tasks, projects, and workflows as a durable, cross-session board under <workspace>/taskflow/. A three-layer model: workflows define the allowed status flow, projects group tasks, and tasks are the atomic work items that move through statuses. Each item is Markdown with YAML frontmatter (title/slug/status/priority/assignee/timestamps) and links others with [[slug]]. LOAD when the user wants to track work that outlives one chat — create/advance/query tasks, plan a project, define a workflow, or render a board. Distinct from task-planning (the in-session todo list), plan (a one-shot plan file), and clarify (asking the user). Uses only the existing read/write/edit/find_files/list_dir/search_content/bash tools — no dedicated tool, no extra deps."
category: productivity
---

# Taskflow (task / project / workflow management)

Maintain a **cross-session, durable** task board. A **workflow** defines how statuses flow, a **project**
groups tasks, and a **task** is the smallest work item moving through a workflow. Everything is Markdown with YAML frontmatter,
stored under `<workspace>/taskflow/`. It survives the end of a session and accumulates over time into a long-term team or personal board.

This skill is **pure convention + discipline**. It uses only the workspace's existing file tools (`read`, `write`, `edit`,
`find_files`, `list_dir`, `search_content`, `bash`). **No dedicated tool, zero extra dependencies.**

---

## Boundaries with neighboring skills

| skill | What it is | Lifetime | When to use |
|-------|--------|----------|--------|
| **taskflow (this skill)** | A **durable** task/project/workflow board on disk | **Cross-session**, accumulates long term | Tracking work that spans several conversations: projects, backlogs, status flow |
| **task-planning** | An **in-session** execution list kept with the `todo` tool | One session | Already executing and want to track this turn's progress |
| **plan** | A **one-shot** Markdown plan file written before acting | One-shot | Upfront planning before a complex or unfamiliar task |
| **clarify** | **Ask the user** when information is missing or a choice is needed | One-shot | Unclear requirements, the user must decide |

In one line: **taskflow tracks "what needs doing long term and where each item stands" on disk; task-planning tracks "how far this turn has got" in the session;
plan writes "how to do this task" to a file; clarify asks the user "what exactly do you want".**

Rule of thumb: if the work **must be picked up again next conversation** (projects, requirement pools, bug lists, personal to-dos), use taskflow;
if it is only **temporary steps for this turn**, use `todo` (task-planning).

---

## Storage layout (`<workspace>/taskflow/`)

Create the directory on first write.

```
taskflow/
  workflows/<workflow-slug>.md   # optional: custom state machine; without one, the default workflow applies
  projects/<project-slug>.md     # project: goal, status, linked tasks
  tasks/<task-slug>.md           # task: a single work item, belongs to a project, moves through a workflow's statuses
  board.md                       # optional board: all tasks summarized by status
```

**Slug rule** (aligned with llm-wiki/ontology so `[[slug]]` links work): lowercase the title and collapse non-alphanumerics into a single hyphen.
Examples: "登录页重构" (login page refactor) can use `login-page-refactor`; "Fix CI flakiness" → `fix-ci-flakiness`.
**Slugs are unique within a type** (no two tasks share a slug).

**Default workflow** (when no workflow file is defined):

```
todo → doing → done
          ↘ blocked ↗        (blocked can return to doing)
  any status → cancelled     (abandoned)
```

All timestamps are ISO-8601 UTC, taken with `bash: date -u +%Y-%m-%dT%H:%M:%SZ`.

---

## File formats

### task (`tasks/<slug>.md`)

```markdown
---
title: Fix login page misalignment on mobile
slug: fix-login-mobile-layout
project: login-revamp
workflow: default
status: doing
priority: P1
assignee: alice
tags: [frontend, bug]
created: 2026-07-15T08:00:00Z
updated: 2026-07-15T09:30:00Z
due: 2026-07-20
---

## Description
Below 768px on mobile, the login box overflows its container.

## Acceptance criteria
- [ ] No horizontal scrolling in iPhone SE / Pixel viewports
- [ ] The form still works at 320px width

## Log
- 2026-07-15T08:00:00Z created, todo
- 2026-07-15T09:30:00Z todo → doing (alice took it)

## Links
Part of [[login-revamp]]; blocked by [[design-tokens-migration]].
```

Fields: `title` (human-readable title), `slug` (file name stem), `project` (owning project slug, `none` if none),
`workflow` (which workflow, default `default`), `status` (current status; must be a valid status of that workflow),
`priority` (`P0`–`P3`), `assignee` (owner, may be empty), `tags` (kebab-case list),
`created`/`updated` (ISO-8601 UTC), `due` (optional, `YYYY-MM-DD`).

### project (`projects/<slug>.md`)

```markdown
---
title: Login experience revamp
slug: login-revamp
status: active
owner: alice
created: 2026-07-15T08:00:00Z
updated: 2026-07-15T08:00:00Z
---

## Goal
Rebuild the login/sign-up flow to be responsive and usable on mobile.

## Scope
Frontend only; excludes backend auth changes.

## Tasks
- [[fix-login-mobile-layout]]
- [[add-oauth-buttons]]

## Milestones
- 2026-07-20 usable on mobile
```

Fields: `title`, `slug`, `status` (`active` / `paused` / `done` / `archived`), `owner`,
`created`/`updated`. The body lists `[[task-slug]]` under `## Tasks` and records milestones under `## Milestones`.

### workflow (`workflows/<slug>.md`, optional)

```markdown
---
title: Default workflow
slug: default
states: [todo, doing, blocked, done, cancelled]
transitions:
  todo: [doing, cancelled]
  doing: [blocked, done, cancelled]
  blocked: [doing, cancelled]
  done: []
  cancelled: []
---

## State meanings
- **todo** to do, not started
- **doing** in progress
- **blocked** blocked, waiting on an external condition
- **done** finished
- **cancelled** abandoned

## Notes
`workflow: default` in a task's frontmatter refers to this file. For a custom flow, create a new workflow file
and have tasks reference its slug.
```

Fields: `title`, `slug`, `states` (list of valid states), `transitions` (each state → list of states it may move to).

---

## Recipes

### A. Create a project

```
1. Dedup first: search_content query="<keyword>" path="taskflow/projects"
   (or bash: grep -ril "<term>" taskflow/projects/)
   A hit on the same topic → update the existing project; do not create a new one.
2. bash: date -u +%Y-%m-%dT%H:%M:%SZ  to get the time
3. write taskflow/projects/<slug>.md with complete frontmatter (created == updated == now).
```

### B. Create a task

```
1. Dedup: search_content query="<keyword>" path="taskflow/tasks"
2. Decide the project (none if unowned), workflow (default: default), initial status (default: the workflow's first state),
   priority, assignee.
3. Get the time → write taskflow/tasks/<slug>.md.
4. If it belongs to a project: read that project, edit its ## Tasks to append [[task-slug]], bump updated.
```

### C. Advance a task's status (core)

```
1. read taskflow/tasks/<slug>.md to get the current status and workflow.
2. read the matching workflow (default uses the built-in default table) → check whether transitions[current] contains the target.
   - Invalid transition → stop and tell the user "current X can only move to [...]"; do not force it.
3. Valid → edit the frontmatter: set status to the new value and updated to now.
4. Append a line to ## Log: "<now> old status → new status (reason/actor)".
5. If it became done/cancelled and belongs to a project: optionally tick its checkbox in the project's ## Tasks.
```

### D. Query / filter

```
By status:    grep -rl "^status: doing"     taskflow/tasks/
By priority:  grep -rl "^priority: P0"       taskflow/tasks/
By assignee:  grep -rl "^assignee: alice"    taskflow/tasks/
By project:   grep -rl "^project: login-revamp" taskflow/tasks/
For combined filters, grep candidates first, then read each to confirm. Use search_content for full-text/fuzzy matching.
Report a compact list of "title · status · priority · assignee"; do not paste whole files.
```

### E. Board view (`board.md`)

```
1. list_dir taskflow/tasks/ → read each one's frontmatter.
2. Group by status; within a group sort by priority (P0→P3).
3. write/overwrite taskflow/board.md: one ## section per status, listing
   - [[task-slug]] — title · Pn · @assignee
4. board.md is a **derived view**: regenerate it whenever task statuses change; never hand-edit it as the source of truth.
```

### F. Custom workflow

```
1. write taskflow/workflows/<slug>.md defining states + transitions (see the format).
2. Point the workflow field in the relevant tasks' frontmatter to that slug.
3. When advancing status, validate against that workflow's transitions.
```

### G. Housekeeping (rename / delete; keep links consistent as in llm-wiki)

```
Rename a task/project:
  1. Find backlinks first: bash: grep -rl "\[\[<old-slug>\]\]" taskflow/
  2. Rename the file + update its slug/title
  3. Fix every inbound link [[old-slug]] → [[new-slug]], and update tasks' project field
Delete:
  1. grep for every [[...]] link pointing at it, and tell the user these will dangle
  2. delete the file; clean up or keep the other ends' links as the user wishes
```

---

## Principles

- **Durable across sessions**: taskflow lives on disk and is still there next conversation. That is the core difference from `todo`. Do not use it as an in-session list.
- **Status transitions must be valid**: check the workflow's transitions before changing status; reject and explain invalid transitions, never force them.
- **Every change leaves a trace**: write status changes into the task's `## Log` and bump `updated` (keep the original `created`).
- **Slugs are unique and linkable**: no duplicate slugs within a type; projects and tasks reference each other with `[[slug]]`.
- **The board is a derived view**: the task files are the source of truth; `board.md` can be rebuilt at any time and is never hand-edited.
- **Zero dependencies**: read and write Markdown with existing file tools only; never add a database or task-library dependency for this.
- **Maintain silently**: do not narrate each step when creating or changing several files; one sentence at the start, a structured summary at the end.
- **No secrets**: taskflow is plain Markdown the user can read and edit.

---

## Related

- **In-session progress list**: `skills/task-planning/SKILL.md` (`todo` tool)
- **One-shot planning before acting**: `skills/plan/SKILL.md`
- **Ask the user to clarify or choose**: `clarify` tool
- **Text knowledge base (cross-linkable)**: `skills/llm-wiki/SKILL.md`
