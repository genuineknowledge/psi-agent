---
name: opencode
description: "Delegate coding to the OpenCode CLI (implement features, fix bugs, refactor, write tests, review PRs) by driving `opencode run` non-interactively through the bash tool. Use whenever a bounded, self-contained engineering task — or a read-only PR / code review — can be handed off end-to-end to an autonomous coding agent, especially larger multi-file changes or when you want a second agent to do the coding while you orchestrate. Covers install/auth, the `run` flag set (model, agent, format, session/continue/fork, auto, dir), the permission (allow/ask/deny) safety model, PR review via `opencode pr` and a read-only review agent, resuming a session, and troubleshooting."
category: autonomous-ai-agents
---

# Delegate coding to the OpenCode CLI (`opencode run`)

Use this skill to hand a **bounded, self-contained** coding task (add a feature, fix a bug,
refactor, write tests) or a **read-only PR / code review** to the **OpenCode CLI**, let it run
to completion, and collect the result. OpenCode is SST's open-source AI coding agent (terminal,
desktop app, IDE extension; the same family as Claude Code and Codex). Every operation runs
`opencode run` (non-interactive mode) through the `bash` tool. This skill **wraps no Python
tool**; it is a set of call recipes.

## When to use

- The task is **self-contained engineering work**: implement a feature, fix a bug, refactor a
  module, add tests, and you can state what to do, which files to change, and how to verify.
- You need a **code review / PR review**: have OpenCode check out a GitHub PR branch, analyze
  the changes, and give feedback **without making any edits** (use a read-only review agent,
  see below).
- You want **another autonomous coding agent** to do the work while you orchestrate, or the
  change spans many files and is large enough to delegate whole instead of writing line by line.

**Do not use this skill:**
- Small change you can make yourself → use `read` / `write` / `edit`.
- Just running a command and reading output → use `bash` / `powershell`.
- Delegating to OpenAI Codex → use the `codex` skill; to Anthropic Claude Code → use the `claude-code` skill.

## Safety model (highest priority)

`opencode run` is **non-interactive**: it runs to the end and never stops to ask you to approve
an operation. So "what it can touch" is decided by the **permission config** (each rule resolves
to `allow` / `ask` / `deny`) together with the `--auto` flag. Always grant the minimum the task needs:

- **`--auto`**: auto-approves every permission request **not explicitly `deny`**. Non-interactive
  scripts almost always need it, or any `ask` operation hangs waiting for a human. **It only
  affects requests that would otherwise ask.** Explicit `deny` rules always hold, so the real
  guardrail is `deny` in the permission config.
- **Three permission states** (set in `opencode.json` or agent frontmatter):
  `edit` (change files: edit/write/patch), `bash` (run shell), `webfetch` (fetch URLs), each
  set to `allow` / `ask` / `deny`; `"*"` sets the global default. **The last matching rule wins**,
  so put the catch-all `"*"` first and specific rules after it.
- **Read-only review**: when review or analysis must not change anything, use `edit: deny`
  (with `bash: ask`, `webfetch: deny`), or run a read-only review agent with `mode: subagent`
  (see "PR / code review").

Other safety rules:
- **Credentials belong to the CLI**, as with `gh`: OpenCode stores provider keys in
  `~/.local/share/opencode/auth.json` (managed by `opencode auth login`). This skill
  **never prints, writes, or commits any token**.
- **Delegated is not exempt from review**: after OpenCode finishes, **review its changes with
  `git diff` first**, then decide whether to commit or push. Do not trust it blindly. For
  outbound actions such as opening a PR or pushing a branch, confirm per the repo's rules before
  letting it do them.
- Do not hand destructive or wide-scope operations (deleting files, force-push, changing
  production config) to an `edit: allow` agent running unattended. Have it produce a plan or
  diff under read-only or restricted permissions first, review that, then act.

## Setup (first run or on error)

OpenCode is an external CLI, not a pip package. When missing, `bash` reports
`opencode: command not found`. Tell the user as is; do not pretend it worked. Installing and
authenticating are **user-level** actions; the agent only guides:

```bash
opencode --version 2>&1 || echo "opencode not installed"     # check whether it is installed
curl -fsSL https://opencode.ai/install | bash          # official install script (the simplest)
# or: npm install -g opencode-ai / brew install anomalyco/tap/opencode
opencode auth login                                    # configure provider + API key (stored in auth.json)
opencode run --help 2>&1 | head -40                    # exact flags of the installed version (see troubleshooting below)
```

On Windows the official recommendation is to run it in **WSL** for the best experience; native
installs work through npm / scoop / choco. The `bash` tool calls the CLI through a shell, so it
finds the shim normally.

## Core workflow

1. **Think before delegating**: write the task as one clear prompt with the goal, the files to
   change, constraints, and **how to verify** (which test or build to run). The clearer the
   boundary, the more likely OpenCode finishes in one pass.
2. **Run `opencode run` at the repo root.** Non-interactive runs must include `--auto`; use
   `permission` to block what it must not do:

   ```bash
   # local edits only: --auto passes approvals, --dir is the repo root, --format json lets a script read the result
   opencode run --dir /path/to/repo --auto --format json \
     "在 src/api.py 加一个 GET /health 端点返回 {status:'ok'}，并在 tests/test_api.py 补一个测试，最后跑 pytest 确认通过" \
     </dev/null
   ```
   Without `--format json` the output is formatted human-readable text; `json` is the raw JSON
   event stream, which is easier to parse for the final result in a script.
3. **Review before landing**: run `git -C /path/to/repo diff` to see what it changed, then commit
   if satisfied (or have it open a PR).
4. **Pick a model / agent**: `-m provider/model` selects the model (`opencode models` lists the
   available ones); `--agent <name>` selects the agent (such as the built-in `build` or your
   own review agent).

## PR / code review (read-only)

Two routes:

**A. Check out an existing GitHub PR and review it.** `opencode pr <number>` checks out that PR
branch and runs OpenCode:

```bash
# switch to the read-only review agent first, so it does not edit code
opencode pr 123 --agent review --auto --format json \
  "审查这个 PR：找出 bug、安全问题、缺失的测试，按文件给出具体行级意见，不要改任何代码" \
  </dev/null
```

**B. Review the current working tree or a diff range.** Run `opencode run` directly with a
read-only agent:

```bash
opencode run --dir /path/to/repo --agent review --auto \
  "审查 HEAD~1..HEAD 的改动，指出问题与改进点，不要编辑文件" </dev/null
```

Define the read-only review agent in a markdown file (`~/.config/opencode/agent/review.md`
or `.opencode/agent/review.md` in the project):

```markdown
---
description: Code review without edits
mode: subagent
permission:
  edit: deny
  bash: ask
  webfetch: deny
---
只分析代码、指出问题并给出修改建议，绝不修改任何文件。
```

`edit: deny` is a hard guardrail. Even with `--auto` it is not lifted (`--auto` only lifts
requests that would ask; it never touches explicit `deny`). You can also create a restricted
agent non-interactively on the fly with `opencode agent create`.

## Flag reference (`opencode run [message..]`)

Pass the prompt as the positional message argument.

| Flag | Purpose |
|------|------|
| `--dir <dir>` | Working directory (usually the repo root). |
| `--auto` | Auto-approve non-`deny` permission requests (almost always needed in non-interactive scripts). |
| `-m, --model <provider/model>` | Select the model (`opencode models` lists them). |
| `--agent <name>` | Select the agent (such as `build` / a custom `review`). |
| `--format <default\|json>` | `default` = formatted text, `json` = raw event stream (for scripts). |
| `-c, --continue` | Continue the most recent session. |
| `-s, --session <id>` | Continue by session id. |
| `--fork` | Fork the session when continuing (with `-c` / `-s`). |
| `-f, --file <path>` | Attach a file (repeatable). |
| `--title <t>` | Set the session title. |
| `--share` | Share the session (creates a share link; do not leak private code). |
| `--thinking` | Show thinking blocks. |
| `--attach <url>` | Attach to a running `opencode serve` instance to skip MCP cold start. |

Related subcommands: `opencode models [provider]` (list models), `opencode agent list`,
`opencode session list`, `opencode auth login/list/logout`, `opencode serve` (headless HTTP server).

## Iterate on the same task (resume)

In OpenCode, resuming is a **flag** on `run` (unlike codex, where it is a subcommand):

```bash
opencode run -c --auto "继续把边界情况的单测补上" </dev/null          # continue the latest session
opencode run -s <session-id> --auto "改用参数化测试重写" </dev/null    # continue by id
opencode run -c --fork --auto "在不改动原会话的前提下试另一种实现" </dev/null  # fork a copy
```

`opencode session list --format json` lists past session ids. A resumed run inherits the original
session's context, so do not paste the background again.

## Version differences and troubleshooting

The OpenCode CLI moves fast; flag names and subcommands can change between versions. Check the
current version with `opencode run --help` before acting instead of relying on memory.

| Symptom | Cause / fix |
|------|-------------|
| `opencode: command not found` | Not installed → follow Setup and guide the user to install (curl script / npm / brew). |
| Auth fails / no model available | No provider configured → `opencode auth login`; check status with `opencode auth list` and models with `opencode models`. This skill does not manage credentials. |
| Command hangs waiting for input | When called through a `bash` pipe, stdin is not a tty and it waits → append `</dev/null` to the command. |
| Stuck "waiting for approval" | Non-interactive run without `--auto` → add `--auto` (but block what must be blocked with permission `deny`). |
| Changes not written / says no write permission | `edit` is `deny` in permission (or a review agent) → switch to the `build` agent or allow `edit`. |
| Network / webfetch refused | `webfetch: deny` → allow it in config / the agent when needed. |
| Want to skip MCP cold start | Run `opencode serve` first, then `opencode run --attach http://localhost:PORT ...`. |

## How it differs from `codex` / `claude-code`

All three delegate coding to an external CLI; pick by which one you want: `opencode` = SST
OpenCode (this skill, `opencode run`, permissions via permission `allow/ask/deny` + `--auto`,
with native `opencode pr` for PR review), `codex` = OpenAI Codex (skill, `codex exec`,
permissions via sandbox), `claude-code` = Anthropic Claude Code (skill, `claude -p`, permissions
via permission-mode). They serve the same role and all belong to autonomous-ai-agents.
