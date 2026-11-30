# agents/desktop

The official desktop capability pack for the product Haitun. It runs on the psi-agent kernel.
Its persona is fixed: **Haitun** (always stated in the system prompt).

- **Prompt engine** — a layered builder (system prompt, per-turn context, skills index,
  bootstrap files). The clock and runtime line are rendered **every turn** by
  `turn_context_builder()` onto the turn's user message, not the system prompt (root
  `AGENTS.md` pitfall 22). `system_prompt_rebuild_checker()` always returns `True`; the prompt
  changes only when an input file does (`tests/integration/test_haitun_volatile_placement.py`).
- **Method** — `method` hosts the formal-language method system defined by `Method.g4`;
  `method_graph` stores checked Step–Artifact structure, `method_execution` executes
  inspectable plans, and this pack's runner dispatches Agent and Program Steps plus resumable
  Human waits. `skills/method/examples/approval_gate.method` is the published approval example.
- **Skills + file tools** — domain skills (some adapted from Hermes Agent and OpenClaw; credit
  lives in `packaging/assets-licenses.toml`) on top of async file/shell tools.

## Default prompt-behavior evaluation

`agents/desktop/eval/run_prompt_behavior_eval.py` starts its own Gateway with
`HAITUN_EVAL_RECORD_SEND=1`, `HAITUN_EVAL_OFFLINE=1` and `HAITUN_EVAL_EVENTS=<file>`; ordinary
sessions set none (deliberate). Under these flags nothing reaches another party: shell-like
execution runs only a plain argv from the read-only allowlist in `tools/_delivery_paths.py`,
delivery tools return a `[recorded send]` record, and missing evidence is `inconclusive`, not
`passed`. macOS/Linux only. **A new tool that can reach another party must go into
`DELIVERY_TOOLS`**; `tests/agents/desktop/test_eval_delivery_paths.py` fails until it does.

## Instruction sources

Pinned by `tests/integration/test_prompt_instruction_sources.py`. Pack files come from the
**agent pack root** (`--agent`), never the user's workspace.

| Source | Reaches the model? | Notes |
|---|---|---|
| `~/.agent/AGENTS.md` (or `agents.md`) | **Yes** | Labelled `Global AGENTS.md (~/.agent/AGENTS.md)`. The one global file that is read. |
| `~/.agent/skills/<name>/SKILL.md` | Yes (skills index) | Pack skills win on a name clash. |
| `SOUL.md` (pack root) | **Yes** | Augments the built-in Haitun identity line. |
| `USER.md` (pack root) | **Yes** | Injected as `## User Profile`; an edit shows up on the next turn. |
| `BOOTSTRAP.md` (pack root) | While onboarding is pending | Retires once a `BOOTSTRAP_DONE` marker exists in the pack root or the workspace. |
| `HEARTBEAT.md` (pack root) | Yes, comment lines stripped | An untouched template contributes nothing. |
| `CLAUDE.md` / `.cursorrules` (pack root) | Yes | Labelled `Project Context`. |
| `AGENTS.md` (this file) | **No** | Maintainer document. `CONTEXT_FILE_ORDER` in `systems/prompt_sections.py` lists only `BOOTSTRAP.md` and `SESSION.md`. |
| `TOOLS.md`, `IDENTITY.md` | **No** | Kept in the repo for people to read. |
| `AGENTS.md` / `USER.md` in the user's open workspace | **No** | The builder reads only the agent root and `~/.agent/`. |

## Fusion Memory

Fusion Memory runs inside the Session process, scoped by normalized workspace path
(`workspace_id`), under `<workspace>/.fusion-memory/`. JSONL is the append-only authority;
SQLite is a rebuildable index. It ingests only visible chat text from a successful
`system_after_turn` and never modifies history. Add no MCP service, sidecar, watcher, daemon,
subprocess or model server. Model and SQLite errors never fail a completed chat. Credentials
(`DASHSCOPE_API_KEY`, `FUSION_MEMORY_MODEL_*` or the full `PSI_AI_*` group) come from the
launcher and are never written to memory files.

## Runtime display and service credentials

| Variable | Purpose |
|---|---|
| `HAITUN_MODEL` / `HAITUN_AGENT_ID` / `HAITUN_CHANNEL` | Values shown in the runtime line. |
| `TZ` | IANA zone for the date/time section **and** for schedule cron fields and `once_at`. A UTC image serving users elsewhere must set it. |
| `HAITUN_KNOWLEDGE_CUTOFF` | Knowledge-cutoff anchor, e.g. `2026-01`. Unset → the section says `unknown`; it never invents a date. |
| `XFYUN_STT_*`, `XFYUN_TTS_*`, `XFYUN_*` | iFLYTEK STT / TTS credentials (the last group is a shared fallback). |

## Channel events

This pack has no `channel_events/`. The desktop app is a local, single-user chat, and no
platform pushes events to it. `triggers/` and `trigger_manage` stay, because the mechanism is
generic.

## Tools (`tools/`)

### Path roots (workspace and agent ContextVars, AppData)

With `agent != workspace`, tools must keep the two roots apart. The entry point is
`tools/_runtime_paths.py` (also exposed as `_session_helpers.current_workspace` /
`current_agent`). AppData comes from `psi_agent._appdata.resolve_appdata_root()`, not a
ContextVar; never hand-write `%AppData%` (three-zone paths: root `AGENTS.md`).

| API | Resolution | Use |
|---|---|---|
| `workspace_dir()` / `resolve_workspace()` | argument, `get_workspace()`, `WORKSPACE_DIR`, pack parent | relative IO, shell cwd, `schedules/`, `methods/` |
| `agent_dir()` / `resolve_agent()` | argument, `get_agent()`, `workspace_dir()` | `skills/` (`skill_manage`) |
| `resolve_user_path(path)` | relative joins the workspace; absolute passes through | `read` / `write` / `edit` / `list_dir` / `find_files` |
| `refuse_agent_write(path)` | refuses writes that resolve inside the pack | tools that produce files |
| `is_skill_ref(path)` / `skill_ref_fallback(path)` | `skills/...` only: missing in the workspace, read from the **pack** | `read` |
| AppData | `{appdata}/todos/`, `{appdata}/histories/`, `{appdata}/state/latest.json`; reads also try legacy locations | `todo`, Session JSONL, Gateway restore |

The prompt's "Workspace" section comes from `get_workspace()`. Never use `__file__` as a file IO
root, or output lands inside the pack.

**The `skills/` fallback and the `path` attribute in the skills index belong together; keep
both.** Prompts say `read skills/<name>/SKILL.md`, which resolves against the workspace, while
skills live in the pack. Without the fallback `read` returns `File not found` and the rule is
silently skipped. Each `<skill>` in `_build_skills_index` carries its absolute `path`. Pinned by
`tests/agents/desktop/test_saving_skill_path.py` and `test_help_skill_path.py`.

### Data sources for the saving tools

Module docstrings are authoritative. The rules most likely to be broken:

- **Policy parameters live only in `fact-cards/guobu-2026.yaml`**, read through
  `tools/_fact_cards.py`; no `.py` file holds a second copy. Tier defaults and category
  overrides merge once, in `_fact_cards.params_of()`. A new card key must join the
  `_fact_cards._TIER_FIELDS` allowlist or it is silently dropped. The card root is found via
  `__file__`, not `agent_dir()` (deliberate: a same-named `_runtime_paths.py` elsewhere on
  `sys.path` would shadow it). Pinned by `tests/agents/desktop/test_guobu_fact_card.py`.
- **One offer engine; scenarios only supply rules** (`_offer_engine` + `saving_calc`). The
  engine knows no policy or category enum. Normalization is at the input layer
  (`match_category` / `_norm_energy`); the engine compares literals. Stacking order, exclusion
  and threshold basis are rule fields. Without `可叠加性`, the boolean `可叠加` applies; add no
  new default. Unknown rule keys go into `警示`. A new field updates `voucher_rules`,
  `_fact_cards._TIER_FIELDS` and the engine together. Pinned by
  `tests/agents/desktop/test_offer_engine.py`.
- **Voucher sources live only in `sources/voucher-sources.yaml`** (`_voucher_sources.py`).
  `city_codes` is generated (`derived_from` / `derived_at`). Never guess a city code: a 404
  looks like "no vouchers".
- **The category enum lives only in `sources/category-enum.yaml`**; `_category_enum.py` is the
  only entry point. Tiers exist only in scenario subsets, and ids match the fact card's
  `categories` keys exactly. Unknown input returns `unknown_category`, never a nearest match.
  `_guobu_categories.match_category` only delegates; `voucher_clues._CATEGORY_HINTS` is a title
  keyword table, not the enum. Pinned by `tests/agents/desktop/test_category_enum.py`.

### Shared rules for fact tools

`saving_facts`, `saving_login`, `saving_read` and `voucher_clues`: **"could not read" is not
"does not exist".** `MISSING` never becomes `false`; a negative claim cites its source. An
`ok=false` result carries no fact fields (`count`, `coupons`, `empty`, `rows`, `clues`), since a
stray `count: 0` is a false fact. On a CAPTCHA or risk-control page, stop and tell the user
(`blocked`); never retry or switch entry points.

### Tool table

Chinese field values (`标价`, `结算价`, `可叠加`, `警示`) are tool contract literals.

| Tool | Notes |
|---|---|
| `saving_facts` (`saving_facts.py`) | Validates a saving-facts draft into a fact-contract payload. No judging, arithmetic, network or policy parameters. `price_basis` is `标价` (list) or `结算价` (checkout). |
| `policy_query` (`policy_query.py` + `_fact_cards.py` + `_guobu_categories.py`) | Trade-in subsidy parameters from the fact card. Unknown category: `ok=false`, `suggest_search=true`. The card holds national rules only, so `policy.地方细则` says provincial rules are unknown and gives no provincial numbers. No network. |
| `subsidy_calc` (`subsidy_calc.py` + `_fact_cards.py` + `_guobu_categories.py`) | Trade-in subsidy adapter over `_offer_engine`. Tier gates come from the card's `energy_required` / `price_gate`. `price_basis` is required, and a list price alone is not calculated. `quantity` and `quota_used` decide how many units `quota_per_category` covers. When it cannot tell (unreadable grade or category, or over the national cap with no provincial rule recorded), `status` is `unknown`, not `ineligible`. |
| `review_search` (`review_search.py`) | Buying-guide article search (vertical sources, Bing RSS, DuckDuckGo). Every one of the 10 subsidy categories has vertical sources; categories go through `match_category`. Returns articles; the model judges. |
| `saving_login` (`saving_login.py` + `platforms/*.yaml`) | Platform authorization: `list` / `status` / `report` / `confirm` / `blocked` / `forget`. Unsure means `unknown` and no record. Records in `{appdata}/saving/platforms.json`. |
| `saving_read` (`saving_read.py` + `_browser_eval.py` + `reads:` in `platforms/*.yaml`) | Reads the current page into facts via `browser_evaluate`; never navigates, clicks or retries. **Never extracts recipient or payment details** (three gates in the docstring), including on the JD `reads.checkout` page. |
| `saving_calc` (`saving_calc.py` + `_offer_engine.py`) | Offer engine entry (`card=` or `rules_json=`; optional `fill_candidates_json`, `observed_json`). An inapplicable rule is marked unusable without failing the call. |
| `voucher_clues` (`voucher_clues.py` + `_voucher_sources.py` + `sources/voucher-sources.yaml`) | Local voucher pages (title, date, link), never face values. Each carries `freshness`; undated sort last. |
| `profile_update` | Update the workspace-local learner profile; `system_after_turn` also aggregates successful turns. Only per-topic statistics are stored. |
| `bash` | Shell commands (anyio, Windows-aware bash detection). **cwd = workspace**. |
| `powershell` | Windows-native shell. **Default cwd = workspace**. |
| `read` / `write` / `edit` | Async file ops; relative paths resolve against the **workspace**. |
| `list_dir` / `find_files` | List one level; recursive glob sorted newest-first; default root is the **workspace**. |
| `write_excel` / `write_word` | Real `.xlsx` / `.docx`; `write_word` sets `w:eastAsia` on every style. |
| `skill_manage` | CRUD on **agent** `skills/<name>/SKILL.md`. List before create; patch an existing similar skill. `patch` requires `created_by: agent` or `agent_editable: true` (`tests/agents/desktop/test_skill_manage_patchable.py`). |
| `method_manage` | CRUD + promote on **workspace** `methods/` (`.method` / `.g4`). |
| `run_method` / `run_method_resume` | Execute Method plans; Human Steps resume only through `run_method_resume`. |
| `trigger_manage` | CRUD on **agent** `triggers/<name>/TRIGGER.md`. `event` names follow the Channel (`src/psi_agent/channel/AGENTS.md`, `post_event`). `fire=tool` calls the tool directly. |
| `haibao_list_datasets` / `haibao_ask` | Haibao MCP Adapter tools; need a Haibao MCP server, not bundled (see Prerequisites). |
| `search` (`search.py` + `_mcp.py`) | Serper search via in-process MCP; needs `SERPER_API_KEY`. `serper_google_search` is generated at import; 12 vertical searches go through `serper_call(tool, args_json)`. If `mcp` drops the import-time decorator, nothing registers (`tests/agents/desktop/test_mcp_tool_registration.py`). |
| `x_search` (`x_search.py` + `_x_search_impl.py`) | X API v2 recent search; needs `X_BEARER_TOKEN`. |
| `canvas` (`canvas.py` + `_canvas_impl.py` + `_mcp.py`) | Excalidraw canvas; all 26 actions via `canvas_call(tool, args_json)`. Needs Node.js/`npx`. |
| `browser` (`browser.py` + `_browser_impl.py` + `_mcp.py`) | Playwright MCP on the system browser; needs Node.js/`npx`. Resident: `browser_navigate` / `browser_snapshot` / `browser_click` / `browser_type` / `browser_tabs` / `browser_take_screenshot`. The rest go through `browser_call(tool, args_json)` (generated `browser-mcp` skill). |
| `speech_to_text` / `text_to_speech` | iFLYTEK STT for `[RECV:]` audio; TTS output delivered through `[SEND:]`. |
| `computer_use` | macOS background desktop control via `cua-driver`. See `skills/macos-computer-use/`. |
| `llm_wiki` (`llm_wiki.py` + `_llm_wiki_impl.py`) | Markdown knowledge base under `<workspace>/wiki/`: `wiki_write`, `wiki_read`, `wiki_search`, `wiki_list`, `wiki_links`, `wiki_delete`. |
| `todo` (`todo.py` + `_todo_store.py`) | This Session's step list. Policy is in `skills/task-planning/SKILL.md`. Stored in AppData `todos/{session_id}.json`. Gateway and spa-v2 only read it. |
| `goal` (`goal.py` + `_goal_impl.py`) | Long-lived goals under `<workspace>/goals/`: `goal_set`, `goal_progress`, `goal_get`, `goal_list`, `goal_delete`. |
| `clarify` | Return a question block, then end the turn; the answer arrives as the next message. |
| `secret_scrub` (`secret_scrub.py` + `_secret_scrub_impl.py`) | Replace exact secrets in AppData `histories/` / `logs/` / `metrics/` with `[REDACTED_SECRET]`; never returns plaintext. Pair with skill `sensitive-secret-response`. |
| `c_drive_cleanup` (`c_drive_cleanup.py` + `_c_drive_cleanup_impl.py`) | Windows C-drive scan/clean; deletes only unchanged allowlisted cache candidates after user confirmation. See `skills/windows-c-drive-cleanup/SKILL.md`. |

## Skills (`skills/`)

- **Call-surface constraints (deliberate).** `browser-mcp` (and other `*-mcp` skills) and
  `subagent-orchestration` say MCP table names are not top-level tools and that `Tool not found`
  means stop guessing names. The Session enforces `CALL_SURFACE_ERROR_LIMIT`
  (`src/psi_agent/session/AGENTS.md`).
- Directories whose name starts with `_` stay out of the skill index and `skill_manage(list)`
  (`tests/agents/desktop/test_skill_index_names.py`). This pack ships none.
- `skill-authoring-when` / `skill-authoring-how` — whether and how to create or patch a skill;
  never raw `write` under `skills/`.
- `user-preferences-and-language` carries `agent_editable: true`, so `skill_manage(patch)` can merge
  stated preferences into it.
- `task-planning` — when `todo` must or must not be used; a list once written must be maintained.
- `sensitive-secret-response` — when the user pastes a secret: run `secret_scrub` first, then
  explain the risk and suggest rotating it.
- `env-api-key-setup` — when a user API key is needed: write placeholder config for the user to
  fill in; never ask for the key in chat.
- `method` — immutable skill for the G4 language and checked Step–Artifact plans.
- The remaining skills are self-describing; read each `SKILL.md`. `llm-wiki` pages are edited
  through the `wiki_*` tools, not generic `write` / `edit`.

## Schedules (`schedules/`)

Kernel rules are in root `AGENTS.md` pitfall 18. Pack-specific:

- Use `schedule_manage`, not hand edits to `schedules/<name>/TASK.md`.
- **Only reminders created through `schedule_manage create` run (deliberate).** Imported or
  hand-written tasks never fire and `patch` does not approve them. Approval is bound to
  plan × workspace × pack, so a task arriving with a folder cannot approve itself.
- A failed one-shot is held (`HELD.json`, `held:failed` / `held:uncertain`) and never refires by
  itself. `schedule_manage retry <name>` clears the hold and approves nothing; an `uncertain`
  hold also needs `confirm_uncertain=true` once the user agrees.
- `schedules/heartbeat/` is `visibility: silent`. With `--agent` ≠ `--workspace` it is **not**
  loaded; put schedules under the workspace.
- `visibility: display` has no channel under the Gateway scheduler session; deliver through
  `fire=tool` (e.g. `sessions_create`).

## Search and vision credentials

Defaults are `SEARCH_MODE=cloud` and `VISION_MODE=cloud`: the desktop Gateway injects
`_cloud_tools`, which reads the login state per request. Cloud keys never ship in the
installer. Direct access needs an explicit `byok`, with no automatic fallback. Other Gateways
bind none of these credentials.

Image routing is described in Article 3.7.6 of the privacy policy; change both together. Only
`describe_image` follows `VISION_MODE`. **Deliberate:** `read_pdf` scanned-page OCR and
`generate_image` reference images ignore it, go only to the user's MiniMax host, send nothing
without a key, and never fall back to the cloud. Resolution order is in
`tools/_multimodal_env.py`; `.env.multimodal` is read once per workspace, so changes need a
restart. Pinned by `tests/agents/desktop/test_describe_image_routing.py`.

## Prerequisites

- **Haibao ChatBI**: Adapter, tools and Skill are bundled; the Haibao MCP server is not. See
  [`docs/haibao-integration.md`](docs/haibao-integration.md). `HAIBAO_MCP_TOKEN` is
  process-global: one process is one principal, so differently authorized users need separate
  processes and tokens.
- **Method**: bundled; no setup.
- **Serper search**: in-process MCP, needs `SERPER_API_KEY`.
- **Browser tools**: Node.js / `npx` and a system browser (Edge by default). Optional
  `BROWSER_*` env: `CHANNEL`, `HEADLESS`, `CAPS`, `MCP_PACKAGE`, `STARTUP_TIMEOUT`,
  `PROFILE_DIR`, `HEALTH_TIMEOUT`. Without Node the `browser_*` tools are skipped at load; a
  dead server is replaced on the next call.

## Intentionally-kept un-wired code (future extension)

The kernel calls these hooks in `systems/system.py`: `system_before_turn()` (not on
`schedule.*` turns), `system_prompt_builder()`, `system_prompt_rebuild_checker()`,
`turn_context_builder()`, `compact_history()`, and `system_after_turn()` after a committed
visible answer. Before-turn advice is ephemeral and never enters history. The supervisor gets
only an allowlisted payload (no answer text, reasoning, drafts or tool traffic), and its
workspace has no hooks or tools, so it cannot recurse.

**The child-supervisor spawn is off by default** (`PSI_HAITUN_SUPERVISOR_CHILD` unset):
`ensure_supervisor()` returns `None` first (see `systems/supervisor.py` and
`tests/integration/test_haitun_supervisor_child_disabled.py`).

These are **not invoked** today. Do not delete them as dead code, and promise no behavior that
depends on them:

- `systems/system.py`: `System.compact_history()`, `System.after_turn()`, and the
  `_run_self_evolution_review` helpers. (The module-level `compact_history()` is a different
  function and *is* called on a compaction signal.)

## Smoke test

```bash
uv run python agents/desktop/systems/system.py   # prints the assembled prompt
```
