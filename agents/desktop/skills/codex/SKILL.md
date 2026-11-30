---
name: codex
description: "Delegate coding to the OpenAI Codex CLI (implement features, fix bugs, refactor, write tests, open PRs) by driving `codex exec` non-interactively through the bash tool. Use whenever a bounded, self-contained engineering task can be handed off end-to-end to an autonomous coding agent — especially larger multi-file changes, or when you want a second agent to do the coding while you orchestrate. Covers install/auth, the exec flag set (model, sandbox, cwd, add-dir, output-last-message, json), resuming a session, and the sandbox/approval safety model."
category: autonomous-ai-agents
---

# Delegate coding to the Codex CLI (`codex exec`)

Use this skill to hand a **bounded, self-contained** coding task (add a feature, fix a bug, refactor, write tests, open a PR)
to OpenAI's **Codex CLI** end to end, then collect the result. Codex is an external Rust/npm CLI. Every operation runs
`codex exec` (non-interactive mode) through the `bash` tool. This skill **wraps no Python tool**; it is a set of call recipes.

## When to use

- The task is **self-contained engineering work**: implement a feature, fix a bug, refactor a module, add tests, open a PR,
  and you can state clearly what to do, which files to change and how to verify.
- You want **another autonomous coding agent** to do the work while you orchestrate; or the change spans many files and is
  large enough to delegate whole rather than write line by line yourself.

**Do not use this skill when:**
- The change is small or you can make it directly → use `read` / `write` / `edit`.
- You only need to run a command and read its output → use `bash` / `powershell`.
- You want to delegate to Anthropic's Claude Code instead of OpenAI Codex → use the `claude-code` skill.

## Safety model (highest priority)

`codex exec` is **non-interactive**: it runs to the end and never stops to ask whether to approve an action. So
what it can touch is decided entirely by the **sandbox**. Always grant the least the task needs:

- **`--sandbox workspace-write` (default, preferred)**: can edit only files inside the working directory; no network.
  Enough for purely local edits, refactors and tests.
- **`--sandbox read-only`**: read only. Use it when Codex should analyze or review code without changing it.
- **`--sandbox danger-full-access`**: lifts the limits (network, arbitrary commands). Use it **only** when the task truly needs
  the network or must run git/gh unattended (such as pushing a branch or opening a PR), and only on a trusted repo.
- **`--dangerously-bypass-approvals-and-sandbox`**: bypasses approvals and the sandbox entirely. More dangerous than the previous one;
  use it only in fully controlled CI or one-off settings. **When you use it, do not also pass `--sandbox`** (they conflict).

Other safety rules:
- **Credentials are the CLI's business**, just like `gh`. Codex uses its own stored ChatGPT/Codex login, or the environment variable
  `OPENAI_API_KEY`. This skill **never prints, writes or commits any token**.
- **Delegation is not a free pass.** After Codex finishes, **review its changes with `git diff` first**, then decide whether to commit or push.
  Do not trust it blindly. For outbound actions such as opening a PR or pushing a branch, confirm per the repo's rules before letting it do them.
- Do not hand destructive or wide-reaching operations (deleting files, force-push, changing production config) to `danger-full-access`
  to run unattended. Have it produce the changes under workspace-write first, review them, then act.

## Setup (first run or on error)

Codex is an external CLI, not a pip package. When it is missing, `bash` reports `codex: command not found`. Pass that on to the
user truthfully; do not pretend it worked. Installation and authentication are **user-level** operations; the agent only guides:

```bash
codex --version 2>&1 || echo "codex not installed"     # probe whether it is installed
npm install -g @openai/codex                     # install (needs Node.js); or brew install codex
codex login                                       # first-time auth: ChatGPT login, or set OPENAI_API_KEY
codex exec --help 2>&1 | head -40                 # exact flags for this version (see version notes below)
```

On Windows the executable is a shim such as `codex.CMD`; the `bash` tool finds and calls it normally (through the shell).

**stdin note**: even when the prompt is given as a positional argument, `codex exec` prints
`Reading additional input from stdin...` and tries to read stdin when it is not a tty. When calling through the `bash` tool, redirect
`</dev/null` (for example `codex exec ... "prompt" </dev/null`) so it does not hang waiting for input.

## Core workflow

1. **Think before delegating.** Write the task as one clear prompt: the goal, which files to change, constraints, and **how to verify**
   (which test or build to run). The clearer the boundaries, the more likely Codex finishes in one pass.
2. **Run `codex exec` at the repo root**, choosing the least-privileged sandbox:

   ```bash
   # Purely local edits: default workspace-write; write the final message to a file to read back
   codex exec -C /path/to/repo --sandbox workspace-write \
     -o /tmp/codex_out.txt \
     "在 src/api.py 加一个 GET /health 端点返回 {status:'ok'}，并在 tests/test_api.py 补一个测试，最后跑 pytest 确认通过" </dev/null
   cat /tmp/codex_out.txt        # read back Codex's final message
   ```
3. **Review before landing.** Check what it changed with `git -C /path/to/repo diff`; commit only if satisfied (or let it open a PR).
4. **To open a PR or push a branch** (needs network + git): raise to `danger-full-access`, adding `--skip-git-repo-check` if needed:

   ```bash
   codex exec -C /path/to/repo --sandbox danger-full-access \
     "实现 X、跑测试通过后，新建分支 feat/x、提交、推送并用 gh 开一个 PR" </dev/null
   ```

## Flag reference (`codex exec [OPTIONS] [PROMPT]`)

The prompt is the **last positional argument**, after all flags (use `-` to read it from stdin).

| Flag | Purpose |
|------|------|
| `-C, --cd <dir>` | Working directory (usually the repo root). |
| `-s, --sandbox <mode>` | `read-only` / `workspace-write` (default) / `danger-full-access`. |
| `--dangerously-bypass-approvals-and-sandbox` | Bypass sandbox and approvals entirely (most dangerous; do not also pass `--sandbox`). |
| `-m, --model <name>` | Choose the model (such as `gpt-5.2`, `o4-mini`); defaults to the CLI default. |
| `--skip-git-repo-check` | Allow running when the directory is not a git repo. |
| `--add-dir <dir>` | Extra writable directory (repeatable). |
| `-i, --image <file>...` | Attach images to the prompt (several allowed, space-separated). |
| `-o, --output-last-message <file>` | Write the **final message** to a file; the cleanest way to get the result. |
| `--output-schema <file>` | Constrain the final output structure with a JSON schema. |
| `--json` | Emit a **JSONL event stream** (`AgentMessage` / `FileChange` / `TurnComplete`, one JSON per line) for programs to parse. |

**Getting results**: prefer `-o <file>` for the final message (clean). Use `--json` only when you need to parse progress or changes event by event
(it is multi-line JSONL, not a single JSON; parse it line by line).

## Iterate on the same task (resume)

Resuming in Codex is a **subcommand**, not a flag:

```bash
codex exec resume --last "继续把边界情况的单测补上"     # resume the most recent session
codex exec resume <session-id> "改用参数化测试重写"      # resume by session id
```

You can put a new prompt directly after `--last` / `<session-id>` to keep working in the same session context.
(When resuming, do not pass a pile of config flags again unless you really need to change them; inheriting the original session's settings is safer.)

## Version differences and troubleshooting

The Codex CLI changes fast; flag names and subcommands may change between versions. Before acting, check the current version with `codex exec --help`.
Do not force flags from memory.

| Symptom | Cause / fix |
|------|-------------|
| `codex: command not found` | Not installed → follow Setup and guide the user to `npm i -g @openai/codex`. |
| `401 Unauthorized` (websocket) / repeated `Reconnecting...` | Not logged in or key invalid → the user runs `codex login` (browser OAuth) or sets `OPENAI_API_KEY`; check with `codex login status`. This skill does not manage credentials. |
| Command hangs / `Reading additional input from stdin...` | It waits for input when stdin is not a tty → append `</dev/null` to the command. |
| `not a git repository`-style error | Directory is not a git repo → add `--skip-git-repo-check`. |
| Changes not written / says it lacks write permission | Sandbox too tight (such as read-only) → raise to `workspace-write`. |
| Network or push refused | workspace-write has no network → raise to `danger-full-access` only when outbound access is needed, and review afterwards. |
| No result text | Forgot `-o <file>` and then `cat`; or wanted the event stream but did not pass `--json`. |

## Difference from `claude-code`

Both delegate coding to an external CLI; choose by vendor. `codex` = OpenAI Codex (this skill,
`codex exec`, permissions via sandbox); `claude-code` = Anthropic Claude Code (a separate skill, `claude -p`,
permissions via permission-mode). Same role; both belong to autonomous-ai-agents.
