# psi-agent

[![CI](https://github.com/genuineknowledge/psi-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/genuineknowledge/psi-agent/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/psi-agent)](https://pypi.org/project/psi-agent/)
[![Python](https://img.shields.io/pypi/pyversions/psi-agent)](https://pypi.org/project/psi-agent/)
[![License: MITNC-1.0](https://img.shields.io/badge/license-MITNC--1.0-red)](LICENSE.md)

> [中文](README.md)

psi-agent is a process-isolated agent framework: AI, Session and Channel run as separate processes joined by sockets.

[Haitun (海豚)](https://www.genuineknowledge.cn/haitun/) is the desktop agent built on it. Its capability pack is in [`agents/desktop`](agents/desktop/README.md).

## Why psi-agent

- **Process isolation.** The model forwarder, the agent loop and the UI are separate processes that speak [OpenAI Chat Completions](https://platform.openai.com/docs/api-reference/chat/streaming) over a Unix socket, TCP or a Windows named pipe. Restart, replace or debug one without touching the others.
- **Tools are plain async functions.** Put `async def` functions in a `tools/` directory and they become tools, with the JSON schema taken from the signature and docstring. Edits are picked up before the next turn without a restart.
- **Several channels.** Talk to the same agent from a REPL, a one-shot CLI, a Telegram bot, or the Web Console served by the Gateway.
- **Cron schedules.** A `TASK.md` with a cron expression sends a message to the agent on schedule.

```mermaid
flowchart LR
    U([User]) --> C[Channel<br/>REPL / CLI / Telegram]
    B([Browser]) --> G[Gateway<br/>Web Console]
    C -- socket --> S[Session<br/>agent loop, tools, history]
    G -- socket --> S
    S -- socket --> A[AI<br/>stateless forwarder]
    A -- HTTPS --> P[(LLM provider)]
```

[ARCHITECTURE.md](ARCHITECTURE.md) walks through the components and the code.

## Quick start

You need [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.13.10 or newer and an API key from a model provider. uv fetches a suitable Python (3.12 or newer) if you do not have one.

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Clone the repository, set your key, and start the bundled example:

```bash
git clone https://github.com/genuineknowledge/psi-agent.git
cd psi-agent
uv sync
export PSI_AI_API_KEY=sk-...
uv run psi-agent run examples/a-simple-bash-only/config.yml
```

This starts an AI, a Session and a REPL from [`examples/a-simple-bash-only/config.yml`](examples/a-simple-bash-only/config.yml). Type a message and press `Alt+Enter` to send it. `Ctrl+D` leaves the REPL and `Ctrl+C` stops everything. The config targets OpenAI's `gpt-4o-mini`. For another provider, edit `provider`, `model` and `base_url` in the file. Any of the four upstream fields left out of the file is read from `PSI_AI_PROVIDER`, `PSI_AI_MODEL`, `PSI_AI_API_KEY` or `PSI_AI_BASE_URL`.

<details>
<summary>Windows</summary>

Use PowerShell and the Windows config, whose addresses are named pipes:

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
git clone https://github.com/genuineknowledge/psi-agent.git
cd psi-agent
uv sync
$env:PSI_AI_API_KEY = "sk-..."
uv run psi-agent run examples/a-simple-windows/config.yml
```

How to write pipe addresses in each shell is in [Transports](docs/reference_en.md#transports).

</details>

### Web Console

The Gateway serves a REST API and a browser UI where you add a model, create sessions and chat. From a source checkout, build the frontend first. This needs [Node.js](https://nodejs.org/) 26.

```bash
(
  cd src/psi_agent/gateway/desktop/spa-v2
  npm ci
  npm run build
)
uv run psi-agent gateway-desktop --listen http://127.0.0.1:8080
```

Then open <http://127.0.0.1:8080> and enter your provider and key in the UI. The PyPI package already contains the built frontend. Other options, such as running each component in its own terminal or with Nix, are in the [reference](docs/reference_en.md#running-the-components-separately).

## Install from PyPI

```bash
pip install psi-agent
```

The base package has the kernel, the REPL and CLI channels, and the Gateway. `psi-agent[mcp]` adds MCP servers, `psi-agent[telegram]` adds the Telegram channel and `psi-agent[desktop]` adds the desktop app's dependencies.

## Use it from Python

To skip YAML and separate processes, build the agent in Python. `@tool` builds and checks the tool's schema when the function is defined. `Agent` runs the model forwarder inside the same process, with the same turn loop, tool calls, history and compaction as `psi-agent run`:

```python
import anyio

from psi_agent import Agent, tool


@tool
async def get_weather(city: str) -> str:
    """Return today's forecast for a city.

    Args:
        city: City name in English.
    """
    return "sunny, 18°C"


async def main() -> None:
    async with Agent("gpt-4o-mini", tools=[get_weather], system_prompt="Answer in one sentence.") as agent:
        result = await agent.run("What is the weather in Hefei?")
        print(result.output)


anyio.run(main)
```

`agent.run_stream()` streams chunks, `history_path=` keeps the conversation in a JSONL file, and `hooks=` takes an object with any of the async `Hooks` methods. Provider, key and base URL fall back to the `PSI_AI_*` environment variables. Used as a library, psi-agent logs nothing until you call `loguru.logger.enable("psi_agent")`. See [`examples/python-api`](examples/python-api/README.md).

## Define your own agent

An agent is a directory, called a capability pack. The Session loads it from `--agent`, or from `--workspace` when `--agent` is omitted, as in the examples:

```
my-agent/
├── tools/bash.py          # tools: public async functions
├── systems/system.py      # optional hooks: system prompt, per-turn context, compaction
├── skills/hyw/SKILL.md    # skills, read by your system prompt builder
└── schedules/daily/TASK.md  # schedules, kept in the workspace
```

### Tools

Every `async def` whose name does not start with `_`, in a top-level `tools/*.py` file whose name does not start with `_`, is a tool:

```python
# tools/bash.py
import subprocess

import anyio


async def bash(command: str) -> str:
    """Run a bash command and return its output.

    Args:
        command: The command to run.
    """
    result = await anyio.run_process(["bash", "-c", command], stderr=subprocess.STDOUT, check=False)
    return result.stdout.decode().strip() or f"(exit {result.returncode}, no output)"
```

Parameters may be `str`, `int`, `float`, `bool`, `list[X]` or `X | None`. The Google-style docstring becomes the description. [`examples/http-tool`](examples/http-tool/README.md) is a typed tool that fetches a URL.

### System prompt and hooks

`systems/system.py` may define any of these async functions:

```python
import datetime as dt


async def system_prompt_builder() -> str:
    """Return the system prompt."""
    return "You are a helpful assistant."


async def system_prompt_rebuild_checker() -> bool:
    """Called before each turn. Return True to rebuild the system prompt."""
    return False


async def turn_context_builder() -> str:
    """Called before each turn. The result is appended to this turn's user message."""
    return f"Current time: {dt.datetime.now(dt.UTC):%Y-%m-%d %H:%M} UTC"
```

Volatile text such as the clock belongs in `turn_context_builder`, so the system prompt stays the same across turns and prompt caching can work ([why](docs/reference_en.md#turn-context-and-prompt-caching)). The kernel also looks for `system_before_turn`, `system_after_turn`, `compact_history`, and `tool_permission` for tool permissions. [`examples/a-all-hooks`](examples/a-all-hooks/README.md) implements all of them and documents when each runs.

### Tool permissions

By default every tool runs. Pass `--tool-permissions` to a Session to allow, ask about or deny tools one by one. Rules match in order, the first match wins, and `*` sets the default for the rest:

```bash
uv run psi-agent session --tool-permissions 'bash=ask,delete_*=deny,*=allow' ...
```

A call to an `ask` tool pauses the batch before anything runs and sends an approval request to the channel. The REPL asks `[y/N]`, the desktop app shows a dialog, and the Gateway takes the answer at `POST /sessions/{id}/approvals/{request_id}`. A denied or unanswered call does not run, and the model is told why. Only a channel that says it answers gets the request: through the Gateway, send `approvals=true` with the chat request. Other channels, and scheduled or triggered turns, refuse an `ask` call at once instead of waiting. A pack can also define `async def tool_permission(name, args)` in `systems/system.py` to decide per call; returning `None` falls back to the rules. With `Agent` in Python, pass `permissions=ToolPermissions.parse(..., approver=...)` and your function answers.

### MCP servers

A Session can connect to [MCP](https://modelcontextprotocol.io/specification) servers and offer their tools next to the ones in `tools/`. Add `mcp_servers` to the session item in YAML. Each server sets `command` (stdio) or `url` (streamable HTTP), and its tools are named `<server>_<tool>`:

```yaml
- type: session
  mcp_servers:
    notes:
      command: [uv, run, python, examples/mcp-server/notes_server.py]
```

The Session connects to every server at startup and keeps the connection for its lifetime. A server that cannot be reached is logged and skipped, and the other tools still work. Install `psi-agent[mcp]` first. On the command line pass the same mapping as JSON with `--mcp-servers`, and from Python pass `mcp_servers=[McpServer(...)]` to `Agent`. See [`examples/mcp-server`](examples/mcp-server/README.md).

### Skills

Skills are `skills/*/SKILL.md` files. The kernel does not read them; your `system_prompt_builder` decides how to present them, as [`examples/a-simple-bash-only/systems/system.py`](examples/a-simple-bash-only/systems/system.py) does.

### Schedules

A schedule is `schedules/<name>/TASK.md` in the workspace. The header has a `name` and a five-field `cron`, and the body is sent to the agent when it fires:

```markdown
---
name: daily-report
cron: "0 12 * * *"
---
Write a short progress report for today.
```

A schedule runs only if it has an approval record, which the `schedule_manage` tool writes when an agent creates the schedule. A `TASK.md` written by hand or copied in never fires. A Session fires only the schedules named by `--active-schedules`. See [Schedules](docs/reference_en.md#schedules) for the rules.

### History

The Session saves each conversation to `{appdata}/histories/{session_id}.jsonl`, outside the workspace. Start again with the same `--session-id` to continue it. See [Conversation history persistence](docs/reference_en.md#conversation-history-persistence).

## Examples

| Example | Shows |
| --- | --- |
| [`a-simple-bash-only`](examples/a-simple-bash-only/) | One `bash` tool, one skill and a system prompt. Used by the quick start |
| [`a-simple-windows`](examples/a-simple-windows/) | The same with `powershell` |
| [`http-tool`](examples/http-tool/README.md) | A typed tool that is not a shell |
| [`mcp-server`](examples/mcp-server/README.md) | Connecting a stdio MCP server |
| [`python-api`](examples/python-api/README.md) | `Agent` and `@tool` from Python, no YAML |
| [`a-all-hooks`](examples/a-all-hooks/README.md) | Every hook, including tool permissions |
| [`a-simple-schedule`](examples/a-simple-schedule/README.md) | The `TASK.md` format |
| [`agents/desktop`](agents/desktop/README.md) | The full Haitun pack: tools, skills, memory and Method |

## Telegram

```bash
uv run psi-agent channel telegram \
  --session-socket ./channel.sock \
  --bot-token "$PSI_TELEGRAM_BOT_TOKEN" \
  --allowed-user-ids 123456789
```

The bot sends and receives text, images and documents, and streams replies by editing its message. `--proxy socks5://...` or `PSI_TELEGRAM_PROXY` sets a SOCKS5 proxy.

## Documentation

| Topic | Where |
| --- | --- |
| Commands, addresses, environment variables, debug logs, Gateway API | [docs/reference_en.md](docs/reference_en.md) |
| How the code is organized | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Desktop pack walkthroughs: file tasks, Method, human hand-off | [docs/examples_en.md](docs/examples_en.md) |
| Redistributing the code or builds | [docs/redistribution.md](docs/redistribution.md) |
| Changes by release | [CHANGELOG.md](CHANGELOG.md) |

## Contributing

Issues and pull requests are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) covers setup, tests and pull requests. Report security problems privately as described in [SECURITY.md](SECURITY.md).

## License

This version uses the source-available [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE.md). It grants no rights to Anthropic or the other parties defined in Section 2. Redistributors must preserve the copyright and permission notices and the restrictions in Section 2.

[v0.1.0](https://github.com/genuineknowledge/psi-agent/blob/v0.1.0/LICENSE.md) remains under MIT. Third-party components retain [their own licenses](THIRD_PARTY_NOTICES.md). See [NOTICE.md](NOTICE.md) for the brand terms.
