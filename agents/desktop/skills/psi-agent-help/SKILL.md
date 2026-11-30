---
name: psi-agent-help
description: Use when the user asks for help, onboarding, what you can do, or how to use this capability pack ("帮助" / "help", "新手指导" / "beginner guide", "你能做什么" / "what can you do", "介绍工具" / "introduce the tools", "介绍技能" / "introduce the skills", getting started). Gives a practical tour of tools, skills, memory, and sessions.
category: agent
---

# psi-agent Help

Load this skill when the user wants to know what this capability pack can do or how to drive it.
Answer in the user's language — Chinese if they wrote in Chinese.

## How to answer

Give a short, concrete tour, then stop and ask what they want to do. Do not dump every tool name.

1. Say what this is in one line: 海豚 (Haitun), the desktop capability pack, running on the psi-agent kernel.
2. Name the two or three tool groups that fit what the user seems to be after.
3. Offer two or three starter sentences they can say verbatim.
4. Ask what they want to try.

Prefer showing one worked example over listing capabilities. "你可以说『帮我读一下这个 CSV 并总结』" ("you can say 'read this CSV and summarize it'") teaches
more than an inventory does.

## What is available

**Files** — `read`, `write`, `edit`, `list_dir`, `find_files`, `search_content`. `read` also handles
documents and PDFs via `read_document` / `read_pdf`.

**Shell and code** — `bash`, `powershell`, `python_run`. Long jobs go through
`background_start` / `background_stop` so a slow command does not block the turn.

**Web** — `serper_google_search`, `fetch`, and `browser_navigate` / `browser_snapshot` for pages that need a real browser.

**Memory** — `memory_add`, `memory_search`. Durable memory is what lets a later session know what this
one decided; without it every session starts cold. If the user cares about continuity, point them at
`帮我配置长期记忆` ("set up long-term memory for me").

**Sessions** — `sessions_list`, `sessions_history`, `session_keyword_search`, `sessions_handoff` for
picking up earlier work.

**Skills and methods** — `skill_manage` for reusable procedures, `method_manage` / `run_method` for
Method assets. Skills are read on demand: the system prompt lists them, and the matching `SKILL.md`
gets read when a task fits it.

**Documents and media** — `write_excel`, `write_word`, `generate_image`, `describe_image`,
`text_to_speech`, `speech_to_text`.

Some tools need credentials or a configured runtime. When one is unavailable, say so plainly and name
what is missing — do not silently substitute a different tool and present the result as the same thing.

## Pack layout

Worth explaining when the user asks how the pack is organised, not otherwise:

- `tools/` — the callable tools
- `skills/` — reusable task instructions, one `SKILL.md` each
- `methods/` — Method assets and drafts
- `triggers/` — event hooks (`schedules/` is not part of the pack: scheduled tasks live in the user's workspace)
- Scheduled reminders — in this release only reminders the user creates through you (`schedule_manage create`)
  run. A `schedules/<name>/TASK.md` that was already in the workspace (copied in, or from someone else's
  folder) is read but never runs, and there is no way to approve it yet. Say so plainly if asked; do not
  suggest patching it to make it run.
- A reminder you created that failed shows as `held:failed` or `held:uncertain` in `schedule_manage list`;
  `schedule_manage retry <name>` runs it once more (an `uncertain` one needs the user's explicit OK and
  `confirm_uncertain=true`). Retry approves nothing, so it does not make an imported task run.
- `systems/` — system prompt builder and prompt sections
- `AGENTS.md`, `TOOLS.md` — pack overview and local setup notes
- `USER.md`, `SOUL.md`, `IDENTITY.md`, `HEARTBEAT.md` — user profile, persona, identity, dynamic context

`TOOLS.md` is guidance written for humans. The tool registry the model actually sees is assembled at
runtime, so when the two disagree, the runtime list wins.

## Starter paths

Offer a few of these verbatim, chosen to match what the user asked (introduce the pack, list tools and skills, read and summarize a file, check some code, create a skill, write a method, set up long-term memory):

- `介绍这个能力包`
- `列出可用工具和技能`
- `帮我读一个文件并总结`
- `帮我检查某段代码`
- `帮我创建一个新技能`
- `帮我写一个 method`
- `帮我配置长期记忆`

## Guardrails worth stating

These come up in beginner questions often enough to answer the same way every time.

**Python environment.** This project runs on `uv`. Use `uv run <command>`; a bare `python` may be a
different, much older interpreter. If a package is missing, add it to the project
(`uv add <package>`) rather than overriding the interpreter's own protection flags — those flags
exist to keep a system Python from being broken by an unrelated install.

**Moving files.** Copy first, confirm the copy is good, then remove the original. A single move that
fails partway leaves nothing to fall back to.

**Destructive steps.** A check that passed is not a reason to delete, overwrite, or deploy. It says
the thing you checked looked right; it says nothing about what else the action touches. Confirm the
target with the user before anything hard to reverse, and name what will change.

**Scope.** When a check reports no findings, that can mean "nothing wrong" or "nothing examined" —
these look identical from the outside. Say which one it was.

## When the user wants more than a tour

Hand off to the skill that owns the topic instead of improvising:

- writing or revising a skill → `skill-authoring-when`, `skill-authoring-how`
- Method work → `method`
- code review → `github-code-review` (PRs) or `simplify-code` (local diffs)
- durable memory → `fusion-memory`
- recording a decision → `saving-decision` is unrelated (it covers purchases); use `method` or a
  project doc instead

If no skill fits, just do the work and say what you did.
