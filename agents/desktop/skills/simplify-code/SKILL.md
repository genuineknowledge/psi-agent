---
name: simplify-code
description: "Clean up and simplify recent code changes by fanning out 3 parallel subagents over the changed files. Use after a burst of edits / a feature landing / before a PR, when asked to 精简/清理/simplify/refactor/去重 recent changes or reduce complexity without changing behavior. Splits the git diff into 3 disjoint buckets, delegates each to a background subagent (via the subagent-orchestration recipe), then merges their edits and verifies. Behavior-preserving only; no new deps; runs through git/bash/read/edit + subagent_* tools."
category: coding
---

# Simplify code (3-agent parallel cleanup)

Use this skill after a batch of changes lands (feature done, before merge, or the user says "精简 / 清理 / simplify / 去重 / 降复杂度"
("simplify / clean up / dedupe / reduce complexity")) to do **behavior-preserving** cleanup of the **recent changes**: dedupe, split long functions, delete dead code, unify naming, collapse duplicate branches,
add/fix type annotations. The core technique: split the changed files into **3 groups** and use the [subagent-orchestration](../subagent-orchestration/SKILL.md)
recipe to dispatch 3 background subagents **in parallel**, one per group, then merge their edits and verify once.

There is no dedicated tool. Everything uses the existing `bash` / `read` / `edit` / `find_files` / `search_content` and
`subagent_plan` / `background_start` / `subagent_wait` / `subagent_chat` / `background_stop`. No extra dependencies.

## Iron rules (highest priority)

- **Only behavior-equivalent cleanup.** Do not change public APIs, observable behavior or test expectations. Ask the user before any refactor that might change behavior.
- **Touch only recently changed files.** Scope = this change set (see below). Do not reorder/rename unrelated files along the way.
- **Do not commit or push** (unless the user explicitly asks). Cleanup produces edits in the working tree; committing is a separate step the user starts.
  Follow the safety rules in [git-workflow](../git-workflow/SKILL.md).
- **Run baseline tests before touching anything.** Get the "before" green, then run again after the changes and compare. With no tests, at least run `ruff check` + a compile/import smoke test.
- **The 3 groups must be disjoint.** Each file goes to exactly one subagent, to avoid parallel write conflicts.

## When to use / not use

- **Use**: a PR-sized batch of changes needs a final cleanup, several files can be cleaned independently, and you want to save wall-clock time → 3 parallel tracks.
- **Do not use**: the changes touch only 1–2 files (cleaning in the main session is faster; do not parallelize for its own sake);
  or the cleanup involves cross-file behavior changes (align the design with the user first). For fixed multi-step pipelines prefer `workflow`.

## Step 0 — Define the "recent changes" scope

Determine the change set first. By default probe in this order (with `bash`):

```bash
# 1) with uncommitted changes, use the working tree (most common: a feature just written, not committed)
git status --porcelain
git diff --name-only            # tracked changes
git diff --name-only --cached   # staged changes

# 2) otherwise the commits ahead of the main branch (cleanup before merging)
git fetch origin main:refs/remotes/origin/main 2>/dev/null || true
git diff --name-only origin/main...HEAD

# 3) or the last N commits (when the user says "the last 3 commits")
git diff --name-only HEAD~3..HEAD
```

Keep only **source files**: filter out lock files, generated output, `node_modules/`, binaries and files not in the target language.
Read the final list once (`read` / `git diff <file>`) to confirm these really are this round's changes. Do not pull stale files in.

**Empty scope or only 1–2 files** → dispatch no subagents; clean it in the main session (still following the iron rules) and skip to Step 5.

## Step 1 — Record the baseline

```bash
# use the project's real commands; psi-agent itself uses uv + ruff + pytest
ruff check . && ruff format --check .
# tests may hang on the root pyproject's --cov; for one package or file use:
# pytest <targets> -o addopts="" -p no:cov -p no:cacheprovider -q
```

Save the "before" result (pass/fail, failing items). Cleanup **must not** turn green into red.

## Step 2 — Split into 3 groups (disjoint)

Cut the Step 0 file list into 3 buckets that are as balanced as possible and **cohesive**. Grouping priority:

1. **By directory/module** (duplication within a module is more likely to be cleaned together);
2. Then balance the three buckets by **file count / changed lines**;
3. Hard constraint: **each file belongs to exactly one bucket**. If several buckets depend on one file, put it in one bucket together with its main changes.

With few files (3–5), 1–2 files per bucket is fine. You may use fewer than 3 buckets (for example, dispatch 2 tracks if there are only 2 cohesive clusters).
"3" is the cap/default, not a number to pad to.

## Step 3 — Dispatch 3 subagents in parallel (subagent-orchestration recipe)

For each bucket, run Steps 1–6 of [subagent-orchestration](../subagent-orchestration/SKILL.md)
(**a different `session_id`** each; in Gateway mode `reuse_parent_ai: true` skips starting an AI):

1. `subagent_plan(session_id="simplify-1"/-2/-3)` ×N
2. For each, `background_start` (session; use the `shell` returned by plan) → `subagent_wait` (channel_socket)
3. For each, `subagent_chat`, with `message` set to the **self-contained task template** below filled in for that bucket

**Run silently**: do not narrate spawn/debug steps to the user. One opening line such as "派 3 路并行清理" ("dispatching 3 parallel cleanup tracks") is enough; give a merged summary at the end.

### Per-bucket task template

```markdown
## Objective
Do **behavior-preserving** cleanup/simplification of the files below. Change only these files; touch no others.

## Files (your exclusive bucket; do not go outside it)
- <path-a>
- <path-b>

## Do
- Remove duplicate code / extract shared logic (only within this bucket's files)
- Split overly long functions, remove deep nesting, merge duplicate branches
- Delete dead code / unused imports / unused variables
- Unify naming and style; add clearly missing type annotations
- Use clearer equivalent forms (list/dict comprehensions, early returns, etc.)

## Don't
- Do not change public APIs, the external contract of function signatures, observable behavior or test expectations
- Do not touch files outside this bucket
- Do not commit / do not push
- Do not start the Gateway or any other psi-agent process

## Verify (run it yourself after the changes)
- <the project's lint/format command>
- Related tests (if you can locate them)
- Report: which files changed, a one-sentence reason for each cleanup, and the verification result (pass/fail)

## Deliverable
A short table: file | cleanup | reason | verification. **Write the edits directly into the working tree files** (with edit/write); do not just paste diff text.
```

(Subagents share the same workspace files with the main agent, so `edit`/`write` changes are visible to the main session.)

## Step 4 — Collect results + wrap up

- After all three `subagent_chat` calls return, **merge** their short tables **into one** (in the style of `structured-output-tables`).
- Run `background_stop(session_process_id)` for each track (also stop `ai_process_id` when `reuse_parent_ai: false`;
  **do not** stop the main Gateway's AI).

## Step 5 — Verify everything together (critical)

After merging the parallel edits, run **one full** baseline comparison in the main session:

```bash
ruff check . && ruff format --check .
# run tests the same way as in Step 1
```

- Compare with the Step 1 baseline: new failures are **never allowed**. On a regression, trace it to the specific bucket's change, revert or fix that spot, and verify again.
- If the three tracks happened to edit adjacent/overlapping areas and produced a semantic conflict (disjoint buckets should prevent this in theory), the baseline tests decide.
- Delete any temporary files after cleanup.

## Step 6 — Report

Give the user one merged table: file | cleanup | reason, plus one line of verification conclusion (before/after test comparison).
**Do not commit.** Ask the user whether to commit; if yes, follow `git-workflow`.

## Anti-patterns

| Wrong | Right |
|------|------|
| Forcing "3 tracks": dispatching 3 subagents for 2 files | Clean a few files directly in the main session |
| Putting one file in two buckets → parallel write conflicts | Keep buckets strictly disjoint |
| Renaming/reordering unrelated files along the way | Touch only the recent change set |
| Changing behavior during cleanup without saying so | Do only equivalent cleanup; ask before behavior changes |
| Narrating internal steps to the user while spawning | Run silently; report only results/blockers |
| Not stopping subagents afterwards | Step 4 `background_stop` |
| Turning green tests red and committing anyway | Step 5 baseline comparison; regressions must be fixed |

## Self-check

- [ ] Every file scoped in Step 0 is part of this change set, with generated/unrelated files filtered out
- [ ] Step 1 baseline recorded
- [ ] The 3 buckets are disjoint and as balanced as possible; fewer tracks when there are few files
- [ ] Each subagent touches only its own bucket, does not commit, does not start the Gateway
- [ ] Step 5 full verification shows no regression vs the baseline
- [ ] Subagents have been stopped with `background_stop`
- [ ] No unrequested commit/push
