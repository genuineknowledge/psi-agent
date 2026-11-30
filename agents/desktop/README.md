# agents/desktop

The capability pack behind Haitun, the official desktop product. It runs on the psi-agent
kernel. This directory is neither the repository name nor the workspace a user opens.

The pack is self-contained: general capabilities plus long-term local memory. The kernel resolves all six of its
hooks through the same conventions as any other pack, so it also serves as the reference
implementation when you write your own.

## What it contains

- A system-prompt engine adapted from [OpenClaw](https://github.com/openclaw/openclaw) (MIT, see
  `LICENSES/`), with all configuration kept inside the workspace.
- Fusion Memory, an embedded, same-process memory runtime isolated by normalized workspace path.
- Full **Method** authoring: the formal language defined by `Method.g4`, hosted by the `method`
  skill, plus `method_manage` and `methods/`.
- Domain skills, some adapted from [Hermes Agent](https://github.com/NousResearch/hermes-agent)
  and OpenClaw (MIT, see `LICENSES/`).
- Async file and shell tools, Serper web search, and iFLYTEK STT/TTS tools configured from the
  environment.
- The Haibao ChatBI MCP Adapter, its public tools and its skill. See
  [Haibao ChatBI](#haibao-chatbi).

The directory also carries scenario content. It is data for the tools above and does not
define the pack:

- China trade-in subsidy policy parameters in `fact-cards/guobu-2026.yaml`, read by
  `policy_query` and `subsidy_calc`.
- Login pages and readable pages for JD and Taobao in `platforms/jd.yaml` and
  `platforms/taobao.yaml`.
- `saving_calc`, the single entry point for spend thresholds, discounts and percentage
  subsidies. The trade-in subsidy is one rule set fed into that same engine.

See `AGENTS.md` for the full layout and conventions.

## Run

Start three processes in separate terminals:

```bash
# 1) AI backend
uv run psi-agent ai \
  --provider openai --model <model> --api-key <key> \
  --base-url <url> --session-socket /tmp/ai.sock

# 2) Session (this capability pack; --workspace points here when --agent is unset)
uv run psi-agent session \
  --workspace agents/desktop \
  --ai-socket /tmp/ai.sock --channel-socket /tmp/ch.sock

# 3) REPL
uv run psi-agent channel repl --session-socket /tmp/ch.sock
```

Smoke test the prompt assembly:

```bash
uv run python agents/desktop/systems/system.py
```

## Notes

- **First run** starts a short onboarding from `BOOTSTRAP.md`. Delete `BOOTSTRAP.md` to skip it.
- **Shell tools ask first.** `bash`, `powershell`, `python_run` and `background_start` run only
  after the user allows each call (`tool_permission` in `systems/system.py`). Scheduled and
  triggered turns cannot ask, so they cannot run these tools. Setting `PSI_TOOL_PERMISSIONS`
  (for example `*=allow`) replaces this default with your own rules.
- **Method** is the default for new methods. The bundled Python parser and compiler handle the
  G4 language, and the checked `run_method` executor runs Agent and Program Steps. Human waits
  continue through `run_method_resume`. No setup is needed. One-off methods go under
  `methods/<task-slug>/` and reusable declarations under `methods/registry/<slug>/`.
  `methods/curated/` remains only as a compatibility catalog for `method_manage`.
- **Serper search** needs `uvx` on `PATH`. `mcp` is already a required dependency of psi-agent.
- **Browser and canvas helpers** need Node.js (`npm`) on `PATH`. Versions are pinned in
  `tools/helpers/package.json`, and `package-lock.json` records each tarball's sha512. The first
  browser or canvas call runs `npm ci --ignore-scripts` against that lockfile into the per-user
  cache (`<platformdirs user_cache_dir>/psi-agent/helpers/<lock hash>/`, or
  `HELPER_INSTALL_DIR`). This needs network access once. Later calls reuse the cache, and a
  changed lockfile gets a fresh directory.
- The helpers receive only an allowlisted environment (`tools/_helper_env.py`): runtime, proxy
  and npm settings plus their own `PLAYWRIGHT_*` / `EXCALIDRAW_*` variables. Model API keys and
  `PSI_*` never reach them. Setting `BROWSER_MCP_PACKAGE` or `CANVAS_MCP_PACKAGE` switches that
  helper back to `npx -y <value>`, which is not checked against the lockfile and logs a warning.
  To upgrade, edit the versions in `tools/helpers/package.json` and run
  `npm install --package-lock-only --ignore-scripts` there.
- Never put API keys in this pack, in `.env` files, in instruction payloads, or in generated
  `.method` / `.g4` files.

## Haibao ChatBI

The Adapter, tools and skill are bundled. They need access to a Haibao MCP server, which
Haibao provides and which is not bundled; without one the two tools are unavailable.
[`docs/haibao-integration.md`](docs/haibao-integration.md) covers configuration, behavior and
what the server must guarantee before real data is connected.

`HAIBAO_MCP_TOKEN` is process-global. One Haitun process is one Haibao principal and one
security boundary, and it does not forward per-session identity. Never let one token or process
serve users who need different authorization. Deploy a separate process or container with its
own token for each principal or authorization cohort.

## Fusion Memory

Fusion Memory runs inside the Session process. Sessions on the same normalized workspace path
share durable evidence, and different workspaces stay isolated. The default files are
`<workspace>/.fusion-memory/evidence.jsonl` and `<workspace>/.fusion-memory/memory.sqlite3`.
The JSONL file is authoritative. SQLite is a rebuildable FTS and dense-vector index.

Only ordinary user and assistant chat text confirmed by a successful after-turn hook is
ingested. Trigger, schedule and heartbeat turns, system and tool rows, reasoning, transfer
markers, compaction output and incomplete turns stay out of the journal. Histories written
before the hook existed are not backfilled, because their rows carry no completion record. The
runtime starts no extra process. Model or SQLite failures degrade memory without failing the
completed chat.

Use `memory_search` for raw evidence and provenance, `memory_answer_context` for a bounded
evidence pack, and `memory_add` only to promote existing source span IDs. Vector requests read
`DASHSCOPE_API_KEY`. The LLM configuration uses `FUSION_MEMORY_MODEL_*` or a complete `PSI_AI_*`
group. The launcher manages these secrets, and they are never written to memory files.

## Prompt-behavior evaluation

`eval/run_prompt_behavior_eval.py` starts its own Gateway and sends cases one at a time. The
pass criteria are in that file's module docstring. By default the evaluation delivers nothing.
Shell-like execution is denied except for a small read-only allowlist that runs without a shell.
Sending tools and page-changing browser actions are only recorded. The gate writes each refusal
as one JSON line for the criteria to read.

The evaluation supports macOS and Linux only, because it relies on POSIX argv execution and path
semantics. On Windows, with the evaluation flags set, the gate refuses every shell-like tool and
records `evaluation is not supported on Windows`, and the runner exits non-zero before running
any case. Ordinary sessions do not set these flags and work normally on Windows.

## Windows installer

[`.github/workflows/pyinstaller.yml`](../../.github/workflows/pyinstaller.yml) builds only the
runnable binaries. Installer assembly, signing and notarization happen outside this repository.
