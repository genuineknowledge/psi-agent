---
name: hermes-agent
description: "Configure, extend, or contribute to Hermes Agent — the open-source AI agent framework by Nous Research (terminal / desktop / messaging / IDE, same category as Claude Code and Codex). LOAD whenever a task needs to install or run Hermes (`hermes` CLI), pick/configure an inference provider (OpenRouter, Anthropic, OpenAI, Ollama, vLLM, custom endpoints, credential pools, fallback/routing), manage config (`~/.hermes/config.yaml` + `.env`), enable tools/skills/MCP/webhooks/cron, run the multi-platform gateway, troubleshoot (`hermes doctor`), or extend/contribute to the framework (repo layout, dev setup, tests, PR conventions). Shell-only recipe driven through the `bash` tool — no dedicated Python tool and no new dependency."
category: autonomous-ai-agents
---

# Hermes Agent (configure / extend / contribute)

Use this skill to help the user **install, configure, run, extend, or contribute code to Hermes Agent**. Hermes Agent is
an open-source AI agent framework from Nous Research (MIT, runs on linux/macOS/windows). It runs in the terminal, a native desktop
app, messaging platforms, and IDEs, and belongs to the same class of "autonomous coding / chat agent" as Claude Code and Codex.

Everything goes through the `hermes` command line. It is an **external CLI** (installed with `pip install hermes-agent` or the official install script),
not a Python package dependency. Run every operation with the workspace `bash` tool. **There is no dedicated Python tool and no new
dependency** (so do not touch `pyproject.toml` / nuitka / pyinstaller). Credentials **belong to the user**.
Store them in `~/.hermes/.env` or the system credential store. **Never print them, never paste them into chat, never commit them to git.**

> This is a condensed operating guide, **not the only source of truth**. The CLI changes quickly. Before concluding "not supported / does not exist",
> check the real machine's `hermes --help` / `hermes <command> --help`, `~/.hermes/config.yaml`, the official docs
> (<https://hermes-agent.nousresearch.com/docs/>), and the repo <https://github.com/NousResearch/hermes-agent>.

## When to use

- The user wants to install or get started with Hermes, or asks "怎么跑起来 / 第一次配置" ("how do I get it running / first-time setup").
- Configuring an inference provider: OpenRouter, native Anthropic, OpenAI, Ollama, vLLM, custom endpoints,
  multi-credential rotation pools, fallback / routing.
- Managing config files (`~/.hermes/config.yaml` and `~/.hermes/.env`).
- Enabling tools / skills / MCP servers / webhooks / cron / the gateway (multi-platform messaging gateway).
- Troubleshooting (`hermes doctor`, cannot reach the model, tool calls not taking effect, context too short, etc.).
- **Extending or contributing**: adding custom tools / skills, writing plugins, running tests, opening PRs.

## Install and get started

```bash
# official install script (installs uv, Python, a venv and the launcher)
curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash

# or from PyPI
pip install hermes-agent          # or: uv pip install hermes-agent

hermes                            # interactive chat (the default interface)
hermes chat -q "帮我总结这段话"    # one-off question
hermes setup                      # setup wizard
hermes model                      # provider / model picker (run in a terminal, not inside a session)
hermes doctor                     # health check (--fix tries to repair)
```

First confirm that one clean conversation works, then layer on gateway / cron / skills / voice / routing.
To run the Ink TUI instead of the CLI, set `display.interface` in `config.yaml` to `tui`.

Other entry points: `hermes desktop` (native desktop app, alias `hermes gui`), `hermes dashboard`
(web admin panel with embedded chat), `hermes proxy` (OpenAI-compatible local proxy).

## Key paths and config layers

| Path | Purpose |
|------|------|
| `~/.hermes/config.yaml` | Main config: model, provider, endpoints, display, feature flags (**not secret**) |
| `~/.hermes/.env` | Secrets: API keys, tokens (**secrets go only here**) |
| `~/.hermes/hermes-agent/` | Source code, for a git-based install |

Rule (the framework's own hard rule): **config values go in `config.yaml`, secrets go in `.env`**. `LLM_MODEL` in `.env`
is deprecated. `OPENAI_BASE_URL` only applies to the `openai-api` provider.

View / edit config:

```bash
hermes config                 # show the current config
hermes config path            # print the config.yaml path
hermes config env-path        # print the .env path
hermes config edit            # open config.yaml in $EDITOR
hermes config set KEY VALUE   # set one key
hermes config check           # validate the config
hermes config migrate         # migrate an old format
```

## Configure an inference provider

`hermes model` is the **full wizard** run from the terminal (add a provider, run OAuth, enter an API key, configure endpoints).
The in-session `/model` **can only switch between providers/models already configured**. It cannot add new ones.

**OpenRouter (default provider)**: set `OPENROUTER_API_KEY` in `.env`. Routing is configurable:

```yaml
# config.yaml
provider_routing:
  sort: "throughput"          # "price" (default) | "throughput" | "latency"
  # only these providers
  # skip these
  # try in this order
  # only providers that support every request parameter
  # exclude providers that may store or train on data
```
Model-name suffix shortcuts: `:nitro` sorts by throughput, `:floor` sorts by price.

**Native Anthropic**: three auth methods. OAuth (needs Claude Max plus quota), `ANTHROPIC_API_KEY`,
or a manual setup-token.

```bash
export ANTHROPIC_API_KEY=***          # the secret should end up in ~/.hermes/.env
hermes chat --provider anthropic --model claude-sonnet-4-6
hermes model                          # recommended: can reuse Claude Code's credential store
```
```yaml
# config.yaml
model:
  provider: "anthropic"
  default: "claude-sonnet-4-6"        # default: and model: are equivalent; either works
```
The aliases `claude` / `claude-code` are shorthand for `anthropic`.

**OpenAI direct**: set `OPENAI_API_KEY` in `.env`, use the `openai-api` provider, optionally `OPENAI_BASE_URL`
(base URL `https://api.openai.com/v1`).

**Ollama (local)**: use a custom endpoint, no key needed:

```yaml
model:
  default: qwen2.5-coder:32b
  provider: custom
  base_url: http://localhost:11434/v1
  context_length: 64000
```
⚠️ Pitfall: Ollama's default context is small and Hermes needs at least 64000 tokens. **Set it on the server**, not through the API:
```bash
OLLAMA_CONTEXT_LENGTH=64000 ollama serve
```

**vLLM (GPU deployment)**: tool calling needs the two flags below, or the model emits tool calls as plain text:
```bash
vllm serve meta-llama/Llama-3.1-70B-Instruct \
  --port 8000 --max-model-len 65536 --tensor-parallel-size 2 \
  --enable-auto-tool-choice --tool-call-parser hermes
```
Then point Hermes at `http://localhost:8000/v1` (same custom provider form as above).

**Named custom providers** (switch in session with the three-part `/model custom:local:qwen-2.5`):
```yaml
custom_providers:
  - name: local
    base_url: http://localhost:8080/v1
  - name: work
    base_url: https://gpu-server.example.com/v1
    key_env: CORP_API_KEY
    api_mode: chat_completions
```
⚠️ Security: local custom endpoints usually have **no auth**. Any endpoint bound to `0.0.0.0` is reachable by other hosts on the same network.
Unless exposure is intended, bind to localhost or firewall the port.

**Fallback (switch mid-task without loss when a model is unavailable)**:
```yaml
fallback_providers:
  - provider: openrouter
    model: anthropic/claude-sonnet-4
  - provider: anthropic
    model: claude-sonnet-4
```
Configure interactively with `hermes fallback`.

**Credentials and rotation pools**: several keys for the same provider form an **automatic rotation pool** that skips exhausted keys:
```bash
hermes auth                       # show the auth state
hermes auth add [PROVIDER]        # add one (e.g. anthropic --type oauth / codex-oauth / xai-oauth)
hermes auth list
hermes auth remove PROVIDER INDEX
hermes auth reset PROVIDER
```

## Tools / skills / MCP / webhooks / cron

```bash
# tools
hermes tools list / tools enable NAME / tools disable NAME

# skills (install from a hub ID or a …/SKILL.md URL; --name overrides a missing frontmatter name)
hermes skills list / search QUERY / install ID / inspect ID
hermes skills check / update / uninstall N / publish PATH / browse
hermes skills tap add REPO        # add a GitHub repository as a skill source

# MCP server
hermes mcp add NAME --url ... | --command ...
hermes mcp list / test / remove / configure / install <name>

# Webhook (routes under /webhooks/<name>)
hermes webhook subscribe N / list / remove NAME / test NAME

# Cron (schedules accept '30m' / 'every 2h' / '0 9 * * *')
hermes cron list / create SCHED / edit ID / pause ID / resume ID / run ID / remove ID / status
```

## Gateway (multi-platform messaging gateway)

```bash
hermes gateway setup
hermes gateway run                # run in the foreground
hermes gateway install / start / stop / restart / status
```
Supports 20+ platforms: Telegram, Discord, Slack, WhatsApp, iMessage (Photon, `hermes photon setup`),
Signal, Email, SMS, Matrix, Teams, LINE, and more. Most adapters live under `plugins/platforms/`.

## Profiles / sessions / other

```bash
hermes profile list / create NAME [--clone|--clone-all|--clone-from] / use / delete / show
hermes sessions list / browse / export OUT / rename ID T / delete ID / prune --older-than N / stats
hermes --resume SESSION   |  --continue [NAME]   |  --worktree   |  --profile NAME  |  --skills SKILL  |  --yolo
```
`--worktree/-w` runs parallel agents in separate git worktrees. `--yolo` skips confirmation for dangerous commands (use with care).

## Extend and contribute

Repo <https://github.com/NousResearch/hermes-agent>; docs <https://hermes-agent.nousresearch.com/docs/>;
skill hub `agentskills.io`. A git install keeps the source in `~/.hermes/hermes-agent/`.

- **Add custom tools/skills**: locally written tools need a `check_fn`. Build every path with `get_hermes_home()`;
  never hard-code it. The command entry point is `hermes_cli/main.py`; the slash-command registry is `hermes_cli/commands.py`.
- **Agent loop (high level)**: build the system prompt → loop (call the LLM, dispatch tool_calls through `handle_function_call()`,
  feed results back, or return text) → auto-compress context near the token limit.
- **The system prompt environment block** comes from `agent/prompt_builder.py::build_environment_hints()`. Invariant:
  with a remote terminal backend (docker/singularity/modal/daytona/ssh/managed_modal), host info is hidden and
  all file tools run inside the backend container.
- **Run tests** with the official runner so results match CI (clean env, credentials cleared, TZ=UTC, xdist parallel;
  it redirects `HERMES_HOME` to a temp directory):
  ```bash
  scripts/run_tests.sh
  scripts/run_tests.sh tests/tools/
  scripts/run_tests.sh tests/tools/test_x.py
  scripts/run_tests.sh -v --tb=long
  ```
  Guard cross-platform tests with `@pytest.mark.skipif` (symlinks, POSIX file permissions, `signal.SIGALRM`, Windows-only).
  ⚠️ Monkeypatching only `sys.platform` is not enough. Also patch `platform.system` / `platform.release` /
  `platform.mac_ver`, because they re-read the real OS.
- **Commit convention**: `fix:` / `feat:` / `refactor:` / `docs:` / `chore:`.
- **Hard rules**: never break the prompt cache. Message roles must alternate (no two assistant or two user messages in a row).

## Troubleshooting

- Will not start / config problems: first run `hermes doctor` (`--fix` tries an automatic fix), `hermes config check`,
  `hermes status --all`.
- Cannot reach the model: confirm the key exists in `.env` and has not expired, and that the provider/base_url in `config.yaml` is correct.
  For custom/local endpoints, confirm the service is running and context ≥ 64000.
- Tool calls output as text (local model): vLLM needs `--enable-auto-tool-choice --tool-call-parser hermes`.
- Unsure about a command: always go by the real machine's `hermes --help` / `hermes <command> --help`. Never reach a negative conclusion from memory.

## Relation to claude-code / codex

All three are "autonomous coding / chat agents" (all in `autonomous-ai-agents`). The difference:
`claude-code` and `codex` (both skills) **delegate** coding tasks to an external CLI.
This skill teaches the user to **configure, extend, and contribute to the Hermes Agent framework itself**. If the user wants to hand coding work
to an agent, use claude-code / codex. If the user wants to set up, tune, or modify Hermes, use this skill.
