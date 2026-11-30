---
name: sensitive-secret-response
description: "When a user pastes an API key/token or a file/tool result contains one ("敏感串" / "sensitive string", sk-…, JWT, api_key=…): scrub local logs/history via secret_scrub, then FORCE a risk notice + key-rotation advice. Skip the notice only if the user explicitly insists there is no security risk."
category: knowledge-base
---

# Sensitive secret response (keys / sensitive strings)

## When to use

Load and follow this skill **before ordinary answering** when any of the following is true in the current turn:

- The user pastes or types a likely secret (`sk-…`, JWT `eyJ…`, `Bearer …`, `api_key=` / `token=` / `password=` with a long value).
- A tool result (`read` / `bash` / file preview) contains such a string — including files named like `敏感串.txt`.
- The user asks you to check logs/history **for** a secret they just shared.

This is a **user-behavior** path (they put the secret into the chat or a local file). The product response is: scrub local copies + risk disclosure — not “pretend logs never saw it.”

## When not to use

- Authorized security work on systems the user owns, with **placeholder** secrets only (`<API_KEY>`, `sk-***`).
- Discussing secret-handling policy without any concrete secret value in view.
- The user already completed scrub+notice this turn and is continuing a different task.
- You still need a key for a tool but the user has **not** pasted one — use `skills/env-api-key-setup/SKILL.md` (write env file + self-fill) instead of asking them to paste into chat.

## User insists — skip notice (only)

If the **same** user message (or the immediate prior user message) clearly insists there is **no security risk** / they will **not** rotate, skip the forced risk paragraph and key-rotation advice.

Accept phrases (Chinese or English), examples:

- 「没有安全风险」(no security risk)「不必更换」(no need to rotate)「坚持不换」(I insist on not rotating)「我知道风险，继续」(I know the risk, continue)「无需告知」(no notice needed)
- “no security risk”, “don’t rotate”, “I accept the risk”

Still **do scrub** if a concrete secret is present (local hygiene), unless they also forbid scrubbing. Never echo the plaintext secret back.

## Instructions (mandatory order)

1. **Extract** the secret values from the user message and/or tool result. Do **not** put them in your assistant reply.
2. Call **`secret_scrub`**:
   - Prefer `secrets_json='["…"]'` with the exact strings.
   - Optionally also pass `text=<the blob that contained them>` so patterns can catch variants.
   - Default scopes (history + logs + metrics) are fine; use `session_only=true` only when the user asks to limit to this chat.
3. If scrub returns `ok=false` / `replacements=0`, say you attempted scrub and that brief local copies may still exist — still give the risk notice (unless insist).
4. **Force** the risk notice below as the primary user-facing reply (or the lead of the reply). Do not answer the original ask first and bury the notice.
5. **Suggest key rotation** at the issuer (OpenAI / Anthropic / cloud console / chat-bot app, etc.). Advise not to paste plaintext keys into chat again; for ongoing BYOK setup point them to `skills/env-api-key-setup/SKILL.md` (env file + self-fill).
6. Only after the notice: answer the user’s original question **without** repeating the secret. Refer by role (`API key`, `token`), never value.

## Forced risk notice (copy / adapt; keep meaning)

Deliver it in the user's language:

```text
[Security notice] What looks like a key or credential appeared in the conversation or a local file. It may have been written briefly to this machine's session history or debug logs.
I have tried to scrub the matching strings from the related local records (replaced with [REDACTED_SECRET]).
Rotate or revoke the key with its issuer as soon as possible, and do not paste plaintext keys into the conversation again.
If you are sure there is no security risk and no need to rotate it, say so explicitly; otherwise rotate it first.
```

## Boundaries

- Never write the secret into new files, code samples, or `[SEND:]` deliverables.
- Never claim “logs never contained secrets” after a paste/`read` — claim scrub + rotation instead.
- Do not refuse the whole turn; complete scrub + notice, then help with the task using placeholders.
