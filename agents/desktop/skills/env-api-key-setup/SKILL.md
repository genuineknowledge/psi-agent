---
name: env-api-key-setup
description: "When a task needs the user's API key (BYOK / third-party service): write an env config file with placeholders first, then instruct the user to set KEY=value themselves. Never ask them to paste the key into chat. Only if they insist you write it in, do so — then follow sensitive-secret-response (scrub + risk notice)."
category: knowledge-base
---

# Env API key setup (when the user's API key is needed)

## When to use

Load and follow this skill **before asking for credentials** when any of the following is true:

- A tool / skill reports missing API config (`ok: false`, “API 未配置” ("API not configured"), empty `*_API_KEY`, placeholder `YOUR_*_HERE`).
- You are about to call a BYOK service (image gen, TTS/STT, Serper, Trello, Gemini, X, Haibao, etc.) and the env is not set.
- The user asks how to configure an API key for this capability pack or one of its tools.

This is the **default credential path**. Chat is not a key vault.

## When not to use

- Gateway Hub / spa-v2 model pool (user connects models in the UI — do not invent a parallel `.env` for that).
- Channel or bot credentials already managed by the deployment — do not ask the user for an app secret.
- The env file already has a real value and the tool failure is unrelated (quota, network, wrong host).

## Hard rules

1. **Never** open with 「请把 API key 发给我 / 粘贴到对话里」 ("send me the API key / paste it into the chat").
2. **First** write (or update) an env config file under the **user workspace** with the required variable names and **placeholders only** (e.g. `MINIMAX_API_KEY=YOUR_MINIMAX_API_KEY_HERE`). Prefer the file the domain skill already names (`.env.multimodal`, `.env`, etc.); otherwise create `.env` / `.env.<service>` and tell the user which file.
3. **Then** tell the user to put the real value into that file **themselves**, or set the same names as OS / shell environment variables (`KEY=value` form). Give the exact variable names; do not invent alternate names.
4. After they configure, re-run the tool. Do not stall asking for the secret in chat.
5. **Exception — user insists:** only if the user **explicitly** insists that you write the key into the config for them (e.g. 「你帮我写进配置」「直接填进去」「我坚持把 key 给你」), you may write the value into the env file **once**. Immediately after that write (same turn), you **MUST** follow `skills/sensitive-secret-response/SKILL.md`: `secret_scrub` + forced risk notice + key-rotation advice (unless they also insist there is no security risk). Do not echo the key in the reply.

Accept insist phrases (Chinese or English), examples:

- 「帮我写进配置」「你直接填」「坚持把 key 给你」「就粘贴给你写」
- “paste it for me”, “you write it into .env”, “I insist you fill it in”

Ambiguous 「帮我配一下」 ("help me set it up") alone is **not** insist — still use the placeholder + self-fill path and ask them to edit the file.

## Instructions (mandatory order)

1. Identify which env var(s) and which config file the domain skill / tool expects.
2. If the file is missing or only has placeholders: `write` / `edit` it with placeholders; never invent a live key.
3. Reply with: file path + variable names + short how-to (edit file or set env). Stop asking for the secret in chat.
4. If the user pastes a key without insist-to-write: do **not** silently save it — follow `sensitive-secret-response` (scrub + notice) and point them back to the env file path.
5. If they insist you write it: write the key into the agreed env file → call `secret_scrub` with that value → deliver the forced risk notice from `sensitive-secret-response` → continue the original task without repeating the key.

## Example reply shape

Say this in the user's language. The meaning is fixed; the wording may adapt.

```text
This feature needs an API key configured locally. I will not ask you for the key in chat.

I have written the config file in the workspace: `<path>` (variables such as `FOO_API_KEY=YOUR_…_HERE`).
Fill in the real value in that file, or set the same variable in your system or terminal environment (`FOO_API_KEY=…`), then tell me to try again.

If you insist on sending me the key so I write it into the config, I can, but afterwards I will scrub the local records as the security procedure requires, tell you the risk, and recommend rotating the key.
```

## Boundaries

- Prefer merge/update of existing env files; do not clobber unrelated keys unless the user asks to replace the file.
- Never put secrets into `skills/`, `[SEND:]` deliverables, sample code, or commit suggestions.
- Domain skills (e.g. `image-generation`) that already say “user fills `.env.multimodal`” stay authoritative for **which** file/vars; this skill owns the **credential-collection** procedure.
