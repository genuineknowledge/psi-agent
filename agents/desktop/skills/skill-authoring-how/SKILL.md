---
name: skill-authoring-how
description: "HOW to write and save a skill via skill_manage. REQUIRED after skill-authoring-when. Prefer patch over create; body must include When to use / When not to use / Instructions (or equivalent procedure). Never raw-write under skills/."
category: knowledge-base
---

# How to write and save a skill

Pass the `skill-authoring-when` gate first, then call `skill_manage` as described here.

## When to use

- You have decided to **patch** or **create** a reusable skill.

## When not to use

- You have not listed skills yet or not confirmed there is no similar skill (go back to `skill-authoring-when`).  
- Editing `skills/**` directly with `write`/`edit` (forbidden; always go through `skill_manage`).

## Procedure

### A. Update an existing skill (the default path)

```text
skill_manage(action="list")
skill_manage(action="view", skill_name="…")
skill_manage(action="patch", skill_name="…", content="<full new body, without frontmatter>")
```

(`content` is the complete new body, without frontmatter.)

- `patch` replaces the **body** and keeps the frontmatter. It works on base skills marked `agent_editable: true` and on skills marked `created_by: agent`.  
- When merging a new user rule: **edit the matching section** and keep the original procedure's skeleton. Optionally note "user rule / date" in one sentence at the start of the section.  
- If a skill already exists for the domain, patch it first.

### B. Create a new skill (only when the when-gate passes)

```text
skill_manage(
  action="create",
  skill_name="kebab-case-name",
  description="short English description, with trigger phrases",
  category="productivity|knowledge-base|…",
  content="<body, without frontmatter>"
)
```

(`description` is a short English description that includes trigger phrases; `content` is the body without frontmatter.)

The body must include at least:

1. `## When to use`  
2. `## When not to use`  
3. `## Instructions` or an equivalent "flow / Procedure"  
4. Rubrics or rules the user may change → a separate section, so later patches are easy  

Optional frontmatter semantics (on create, the tool writes `created_by: agent`):

- For base skills where user rules should keep being merged in → explain this after create if needed; base skills preset in the repository use `agent_editable: true`.

### Naming

- Use a stable domain name, not `fix-pr-123` or `debug-today`.  
- Reserved names are forbidden: `method`, `skill-authoring-when`, `skill-authoring-how`, `_*` (directories starting with an underscore are not included in the per-turn skill index).

## Boundaries

- Never hand-write `skills/<name>/SKILL.md` to bypass the tool.  
- Never create without listing first.  
- Stacking rules in the same domain → patch, not create.
