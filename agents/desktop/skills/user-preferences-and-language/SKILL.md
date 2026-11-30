---
name: user-preferences-and-language
description: Capture stable user preferences for language, timezone, tools, and communication style in future sessions.
category: agent
agent_editable: true
---

# User Preferences and Language

When a user states stable working preferences, treat them as durable session-to-session guidance and follow them unless they later override them.

## Preference capture rules

Persist preferences when the user clearly states a standing rule such as:
- preferred language by input language
- timezone
- preferred tools/frameworks
- explicit exclusions (for example, "I never use X")
- response style requests

Do not ignore these as one-off remarks if they are phrased as general habits or defaults.
Do not treat an example in this file as that user's preference. Record only what the current user stated.

## Application guidance

### Language
- Mirror the user's language
- If the user writes in Chinese, respond in Chinese
- If the user writes in English, English is fine unless they request otherwise

### Time references
- When discussing schedules, dates, cron interpretation, reminders, or "today/tomorrow", use the timezone the user stated. If they have not stated one, ask or use the session clock.

### Python tooling
- When proposing type-checking steps, commands, CI examples, or developer workflow, follow the toolchain this repository already uses
- Do not swap in a different type checker unless the user asks for that comparison

## Communication behavior

If the user gives a workflow/tooling preference, incorporate it into future recommendations automatically rather than restating generic defaults.

## Anti-pattern to avoid

Do not claim you will run or update tools/files across a codebase unless you have first inspected the repository and actually have the ability to do so in the current environment. If the user asks for a refactor, first state that you need to review the existing code and ask them to share the module or repository context before promising concrete file counts or tool runs.