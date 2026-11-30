---
name: claude-code
description: "Delegate a self-contained coding task to Anthropic's Claude Code CLI running headless (`claude -p`): implement a feature, fix a bug, refactor, write tests, or open a pull request end-to-end, then hand the result back. Use whenever the user asks to build/fix code in a repo and wants it done autonomously by a coding agent, to offload a bounded engineering task, or to iterate on a previous delegated task via its session id. Covers install/auth, the headless print-mode flags, permission modes (acceptEdits vs bypassPermissions for unattended git/PR work), resume/continue, and how to read the JSON result. Runs entirely through the `bash` tool — no extra Python dependency."
category: autonomous-ai-agents
---

# Delegate Coding to Claude Code CLI

Use this skill to hand a **bounded, self-contained coding task** to Anthropic's
[Claude Code](https://code.claude.com/docs/en/overview) CLI running non-interactively
(`claude -p`, "print" mode). Claude Code is itself an autonomous coding agent: give it a
clear spec and a working directory, and it will read files, edit code, run commands, and
(when allowed) commit and open a PR — then return the result plus a resumable session id.

Everything here runs through the **`bash` tool**. Claude Code is an external Node/npm CLI,
not a Python package, so there is nothing to import — you shell out to `claude`.

## When to use this skill

- The user wants to **implement a feature / fix a bug / refactor / add tests** in a repo and wants a coding agent to do it autonomously.
- You want to delegate a **well-bounded engineering task** as a whole, instead of editing step by step in the current session.
- You need to **open a PR**: create a branch, commit, and open the PR with `gh`, end to end.
- You want to **keep iterating on a previous delegation** (resume with the returned session id).

Not suitable: open-ended, poorly bounded tasks that need back-and-forth with the user. Headless mode cannot ask questions midway. Pin down the requirements first, then delegate.

## Prerequisites: install and auth

`claude` is an external CLI installed globally through npm (requires Node.js):

```bash
npm install -g @anthropic-ai/claude-code
claude --version   # confirm it is installed, e.g. 2.1.x (Claude Code)
```

Auth belongs to the CLI itself and is **independent** of haitun's `PSI_AI_*` model config:

- Interactive login: run bare `claude` once to log in through the browser and store credentials. Later headless calls reuse them.
- Or use an environment variable: `export ANTHROPIC_API_KEY=sk-...` (suits unattended runs / CI).
- Check: if any read-only headless call returns a result, auth is OK.

If `bash` cannot find `claude`, tell the user to install Node.js and run the npm command above. Do not try to install it yourself; it is a system-level action that needs the user's consent.

## ⚠️ Permission and safety model (most important)

Headless mode **cannot ask the user for permission midway**, so set the permission policy once at startup with `--permission-mode`:

| Mode | Behavior | When to use |
|---|---|---|
| `plan` | Read-only, plans only; edits no files, runs no commands | Exploring/assessing first, or read-only analysis |
| `acceptEdits` | **Default recommendation.** Edits files automatically, but does not blindly run arbitrary commands | Pure code edits, writing tests, etc. |
| `bypassPermissions` | Allows everything; runs any shell/git/gh unattended | Opening PRs, flows that must run git |

`--dangerously-skip-permissions` is equivalent to `bypassPermissions`.

**Safety baseline:**
- `bypassPermissions` **runs arbitrary commands unattended** in the target directory. Use it only in repos you trust, and only when the task really needs git/gh. When testing a new flow, point it at an empty temporary directory first.
- After the delegation finishes, **review the diff/commits it produced** before deciding to merge.
- Do not put plaintext secrets in the delegation prompt. Auth goes through the CLI's own login state or `ANTHROPIC_API_KEY`.

## Core workflow

Run in the **target repo directory** (`cd` there in the `bash` tool, or give the command a `cwd`). Basic form:

```bash
claude -p "<clear task spec>" --output-format json --permission-mode acceptEdits
```

Prompt-writing tips: state the **goal, the files involved, the constraints, and how to verify** (which tests/build to run). The more specific the prompt, the higher the first-try success rate.

### Example: implement a feature

```bash
cd /path/to/repo
claude -p "在 src/api.py 新增一个 /health GET 端点,返回 {\"status\":\"ok\"};\
并在 tests/test_api.py 补一个测试,最后跑 pytest 确认通过。" \
  --output-format json --permission-mode acceptEdits
```

### Example: open a PR (needs bypassPermissions)

```bash
cd /path/to/repo
claude -p "新建分支 feat/readme-intro,在 README 顶部加一行项目简介,\
commit 后用 gh 开一个 PR,base 为 main。" \
  --output-format json --permission-mode bypassPermissions
```

## Common flags (headless / print mode)

| Flag | Purpose |
|---|---|
| `-p, --print "<prompt>"` | Run non-interactively; the prompt is the value of `-p` |
| `--output-format text\|json\|stream-json` | Output format. `json` is structured (includes session_id/cost); `text` is plain text |
| `--model <alias\|name>` | Choose a model: aliases `opus`/`sonnet`/`haiku`/`fable` or a full name |
| `--permission-mode <mode>` | See the table above: `plan`/`acceptEdits`/`bypassPermissions`, etc. |
| `--allowed-tools "<rule>"...` | Tool rules allowed without confirmation, e.g. `"Bash(git log *)"` `Read` |
| `--disallowed-tools "<rule>"...` | Deny rules, same syntax |
| `--add-dir <path>...` | Extra directories allowed for read/write (repeatable) |
| `--max-turns <n>` | Limit agent turns; exits with an error when exceeded; omitted = unlimited |
| `--append-system-prompt "<text>"` | Append constraints to the system prompt, e.g. "Always use TypeScript" |
| `--resume <id>` / `-c, --continue` | Resume a given session / continue the most recent session in the current directory |

In `--allowed-tools`, quote a rule containing spaces as a whole; for example `"Bash(git push *)"` is one token.

## Iterating on the same task (resume)

The `--output-format json` result includes `session_id`. To continue in the same context (for example "add a power function to that feature too"), pass it to `--resume`:

```bash
claude -p "再给 calculator 加一个 power(base, exp) 函数和对应测试。" \
  --output-format json --permission-mode acceptEdits \
  --resume 9ecea103-fcd8-48db-aca7-a6d5fa6ee6a6
```

Or use `--continue` to pick up the most recent session in the target directory without remembering the id.

## Reading the result

`--output-format json` returns a JSON object. Key fields:

- `result` — the final text for the user (what was done, the conclusion).
- `session_id` — pass to `--resume` to keep iterating.
- `num_turns` / `total_cost_usd` — how many turns it used and how much it cost.
- `is_error` — whether it failed.

After getting stdout through `bash`, tell the user the `result` and **keep the `session_id`** for later iterations. For machine parsing, use `... | python -c "import sys,json;d=json.load(sys.stdin);print(d['result']);print(d['session_id'])"`.

On a non-zero exit code, read stderr. Common causes are an auth failure (login / `ANTHROPIC_API_KEY`), hitting `--max-turns`, or a missing target directory.

## Troubleshooting

- **`claude: command not found`** — not installed or not on PATH. Install Node.js + `npm i -g @anthropic-ai/claude-code`.
- **Auth error / not logged in** — run interactive `claude` once to log in, or set `ANTHROPIC_API_KEY`.
- **It didn't edit files** — most likely `--permission-mode` is `plan` (read-only). Editing tasks need `acceptEdits`.
- **git/gh steps didn't run** — they need `bypassPermissions`; `acceptEdits` does not blindly run commands.
- **Stuck waiting for input** — you left out `-p` and it entered interactive mode. Headless runs must include `-p`.

## How this differs from other delegation skills

- **claude-code** (this skill): delegates to Anthropic's Claude Code CLI. The prompt goes through `-p`, permissions through `--permission-mode`, iteration through `--resume <id>` / `--continue`.
- **codex**: delegates to OpenAI's Codex CLI (`codex exec`). The prompt is the last positional argument, permissions go through `--sandbox`, iteration through `codex exec resume`. When the task is the same and only the vendor's coding agent differs, pick either one.
