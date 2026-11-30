---
name: skill-authoring-when
description: "Decide WHETHER to create or patch a skill. REQUIRED before skill_manage(create): list existing skills first; if a similar domain skill exists, patch it — never spawn a parallel skill. Covers reuse-value gate and prefer-update-over-create. Load before authoring; not for one-shot tasks."
category: knowledge-base
---

# When to create / update a skill (the gate)

You **must** read this skill **before** calling `skill_manage(action="create")`.  
Self-evolution (you decide on your own to save a practice) and a new rule the user states use **the same gate**, and it comes **before** "write a new skill". (No background process saves skills automatically; you only get here when you decide to.)

## When to use

- The user gave a reusable rule (a scoring rubric, an SOP, a reminder preference, a domain process) and wants it "remembered".
- You plan to `skill_manage create`, or self-evolution is about to save something.

## When not to use

- One-off tasks, a single comparison, pure chat → do not create a skill.
- Scheduled reminders → `schedule_manage`.
- Triggers → `trigger_manage`. Name events after what the connected Channel actually emits. Do not invent them.

## Hard rule: check for duplicates first; update if one exists, create only if none

**Order (deliberate, do not skip):**

1. `skill_manage(action="list")`: scan the existing names and descriptions.  
2. If a name, description or domain is clearly similar (look at the list result; do not assume a given name exists) → `view` that skill → **`patch`** it, merging the new rule into the matching section.  
3. **Only if** the list shows no similar skill that can hold the rule → `create` is allowed.  
4. Never stack parallel skills for the same domain, such as `resume-v2` / `简历评分-某岗位` ("resume scoring for a given role"). Put role differences in the original skill's editable section, or add a "role overrides" subsection to it.

"Similar" means any of the following, and you should patch:

- The same business object (resumes / expense claims / contract review / …).  
- Heavily overlapping description keywords.  
- The user says outright 「改一下以前的规则 / 在原来的标准上加」 ("change the old rule / add to the existing standard").

## Reuse-value gate (create must still pass it)

Create a skill only for a procedure that **will be used again**. If it fails the gate → finish the work in this turn and save nothing.

| Create | Do not create |
|------|------|
| A company scoring rubric, a fixed SOP, a reusable checklist | Temporary steps that serve only this once |
| A stable preference after the user corrected you | Transient failures such as environment issues or a missing binary |

## Boundaries

- Self-evolution must also follow "list first → prefer patch → create last".  
- Never patch or create a skill with the same name as an immutable pack (such as `method`).
- See `skill-authoring-how` for how to write it.
