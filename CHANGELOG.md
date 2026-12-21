# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Changed

- Adopted [MIT + NO CLAUDE (MITNC-1.0)](LICENSE.md) for the project's own work. The v0.1.0 release remains under MIT. Third-party licenses and the brand exclusions are unchanged.

## [0.1.0] - 2026-11-30

First public release.

### Added

- Process-isolated kernel: AI, Session and Channel components that speak OpenAI Chat Completions over SSE across Unix sockets, TCP or Windows named pipes.
- `psi-agent run` to start a set of components from one YAML file, with `PSI_AI_*` environment fallbacks for the upstream provider, model, key and base URL.
- AI layer that forwards to any provider supported by any-llm and signals the Session when the context needs compacting.
- Session with JSONL history in AppData, turn-level commits, resume by session id, and default context compaction.
- Tools loaded from a pack's `tools/` directory as plain async functions, with schemas from type hints and docstrings and hot reload before each turn.
- Seven optional pack hooks in `systems/system.py`: prompt builder, rebuild checker, per-turn context, before-turn, after-turn, compaction and tool permission.
- Per-tool allow / ask / deny rules (`--tool-permissions`, `PSI_TOOL_PERMISSIONS`, and the pack hook `tool_permission`). An `ask` call waits for an answer from the REPL, the desktop app's approval dialog, or `POST /sessions/{id}/approvals/{request_id}`. Channels that cannot answer, and scheduled or triggered turns, refuse it at once.
- MCP client in the kernel: `mcp_servers` on a Session (stdio or streamable HTTP), tools named `<server>_<tool>`.
- `psi_agent.Agent` and `@psi_agent.tool` to run an agent from Python in one process, with `run()`, `run_stream()`, JSONL history and typed `Hooks`.
- Cron schedules from `schedules/*/TASK.md`, gated by an approval record and activated per Session.
- Channels for an interactive REPL, a one-shot CLI and a Telegram bot.
- A receipt of the writes a failed turn left in place, built from tool names, file names, link hosts and identifier lengths rather than argument values.
- Router for routing, fallback and aggregation across several models.
- Gateway with a REST API and the Web Console, running AI, Session and Router instances in one process.
- The Haitun desktop capability pack in `agents/desktop`, and example packs under `examples/`. The pack asks before `bash`, `powershell`, `python_run` and `background_start`.
- Shopping-saving tools in the desktop pack: look up China's 2026 national trade-in subsidy rules for a product category, compute the subsidy and final price from a versioned fact card, and say when the rules cannot decide (for example when only a list price is known, or local rules are not covered).
- The desktop app, the Gateway's fallback pages and the skills' reply templates follow the user's language: Simplified Chinese, Traditional Chinese or English.
- Optional extras `psi-agent[mcp]`, `psi-agent[telegram]` and `psi-agent[desktop]`.
- Support for Python 3.12 and newer.

### Security

- The desktop Gateway serves only the static frontend and `/health` to callers that are not the local user. Every other route needs a loopback peer, a loopback `Host` and no `Origin` other than the Gateway's own, which also blocks DNS rebinding and cross-site requests.

[Unreleased]: https://github.com/genuineknowledge/psi-agent/compare/v0.1.0...main
[0.1.0]: https://github.com/genuineknowledge/psi-agent/releases/tag/v0.1.0
