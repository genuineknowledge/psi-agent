# psi-agent

[![CI](https://github.com/genuineknowledge/psi-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/genuineknowledge/psi-agent/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/psi-agent)](https://pypi.org/project/psi-agent/)
[![Python](https://img.shields.io/pypi/pyversions/psi-agent)](https://pypi.org/project/psi-agent/)
[![License: MITNC-1.0](https://img.shields.io/badge/license-MITNC--1.0-red)](LICENSE.md)

> [English](README_en.md)

psi-agent 是一个进程隔离的 agent 框架，AI、Session 和 Channel 各自作为独立进程运行，彼此通过 socket 连接。

桌面 agent [「海豚」](https://www.genuineknowledge.cn/haitun/)就建在它上面，海豚的能力包在 [`agents/desktop`](agents/desktop/README.md)。

## 为什么用 psi-agent

- **进程隔离**。模型转发、agent 循环和界面是三个进程，彼此用 [OpenAI Chat Completions](https://platform.openai.com/docs/api-reference/chat/streaming) 协议经 Unix socket、TCP 或 Windows 命名管道通信。重启、替换或调试其中一个，不影响另外两个。
- **工具就是普通的 async 函数**。把 `async def` 函数放进 `tools/` 目录就成了工具，JSON schema 从函数签名和 docstring 生成。改了文件，下一个回合就生效，不用重启。
- **多种对话入口**。同一个 agent 可以在 REPL、单次命令行、Telegram bot 里用，也可以在 Gateway 提供的网页控制台里用。
- **定时任务**。写一个带 cron 表达式的 `TASK.md`，到点就会给 agent 发一条消息。

```mermaid
flowchart LR
    U([用户]) --> C[Channel<br/>REPL / CLI / Telegram]
    B([浏览器]) --> G[Gateway<br/>网页控制台]
    C -- socket --> S[Session<br/>agent 循环、工具、历史]
    G -- socket --> S
    S -- socket --> A[AI<br/>无状态转发]
    A -- HTTPS --> P[(模型服务商)]
```

各组件怎么分工、代码从哪里读起，见 [ARCHITECTURE.md](ARCHITECTURE.md)（英文）。

## 快速开始

你需要 [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.13.10 或更新的版本，以及一个模型服务商的 API key。机器上没有合适的 Python 时，uv 会自己下载 3.12 或更新的版本。

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

克隆仓库，设好 key，启动自带的示例：

```bash
git clone https://github.com/genuineknowledge/psi-agent.git
cd psi-agent
uv sync
export PSI_AI_API_KEY=sk-...
uv run psi-agent run examples/a-simple-bash-only/config.yml
```

这条命令按 [`examples/a-simple-bash-only/config.yml`](examples/a-simple-bash-only/config.yml) 拉起 AI、Session 和一个 REPL。输入一句话，按 `Alt+Enter` 发送。`Ctrl+D` 退出 REPL，`Ctrl+C` 停掉全部进程。配置里用的是 OpenAI 的 `gpt-4o-mini`，换别的服务商就改文件里的 `provider`、`model` 和 `base_url`。这四项上游配置在文件里没写的，会分别从 `PSI_AI_PROVIDER`、`PSI_AI_MODEL`、`PSI_AI_API_KEY` 和 `PSI_AI_BASE_URL` 读取。

<details>
<summary>Windows</summary>

在 PowerShell 里用 Windows 版配置，它的地址是命名管道：

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
git clone https://github.com/genuineknowledge/psi-agent.git
cd psi-agent
uv sync
$env:PSI_AI_API_KEY = "sk-..."
uv run psi-agent run examples/a-simple-windows/config.yml
```

命名管道地址在各个 shell 里怎么写，见参考资料的「[传输协议](docs/reference.md#传输协议)」。

</details>

### 网页控制台

Gateway 提供 REST API 和一个网页界面，可以在里面添加模型、新建会话、对话。从源码运行时要先构建前端，这一步需要 [Node.js](https://nodejs.org/) 26。

```bash
(
  cd src/psi_agent/gateway/desktop/spa-v2
  npm ci
  npm run build
)
uv run psi-agent gateway-desktop --listen http://127.0.0.1:8080
```

然后打开 <http://127.0.0.1:8080>，在界面里填上服务商和 key。PyPI 上的包已经带了构建好的前端。把各组件分到三个终端里启动、用 Nix 启动等其他方式，见参考资料的「[分开启动各组件](docs/reference.md#分开启动各组件)」。

## 从 PyPI 安装

```bash
pip install psi-agent
```

基础包里有内核、REPL 和 CLI 两个对话入口，以及 Gateway。要连 MCP 服务就装 `psi-agent[mcp]`，要用 Telegram 就装 `psi-agent[telegram]`，要跑桌面应用就装 `psi-agent[desktop]`。

## 在 Python 里直接用

不想写 YAML、也不想拉起多个进程时，可以在 Python 里直接构造 agent。`@tool` 在定义时就生成并校验工具的 schema，`Agent` 在同一个进程里起模型转发，跑的是和 `psi-agent run` 相同的回合循环、工具调用、历史和上下文压缩：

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

`agent.run_stream()` 按块流式返回，`history_path=` 把对话存进 JSONL 文件，`hooks=` 接收一个实现了 `Hooks` 里任意 async 方法的对象。服务商、密钥和地址没在代码里给出时，从 `PSI_AI_*` 环境变量读取。作为库使用时 psi-agent 默认不输出日志，需要时调用 `loguru.logger.enable("psi_agent")`。完整例子见 [`examples/python-api`](examples/python-api/README.md)。

## 定义你自己的 agent

一个 agent 就是一个目录，叫作能力包。Session 从 `--agent` 指定的目录加载它；示例里没传 `--agent`，这时就从 `--workspace` 加载：

```
my-agent/
├── tools/bash.py            # 工具，即公开的 async 函数
├── systems/system.py        # 可选的 hook：系统提示词、每回合上下文、上下文压缩
├── skills/hyw/SKILL.md      # skill，由你的提示词构建函数读取
└── schedules/daily/TASK.md  # 定时任务，放在 workspace 里
```

### 工具

`tools/` 顶层每个不以 `_` 开头的 `.py` 文件里，每个不以 `_` 开头的 `async def` 都是一个工具：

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

参数类型可以是 `str`、`int`、`float`、`bool`、`list[X]` 或 `X | None`，Google 风格的 docstring 会成为工具说明。[`examples/http-tool`](examples/http-tool/README.md) 是一个抓取网页的带类型工具。

### 系统提示词和 hook

`systems/system.py` 里可以定义下面这几个 async 函数，都是可选的：

```python
import datetime as dt


async def system_prompt_builder() -> str:
    """返回系统提示词。"""
    return "You are a helpful assistant."


async def system_prompt_rebuild_checker() -> bool:
    """每个回合开始前调用，返回 True 就重建系统提示词。"""
    return False


async def turn_context_builder() -> str:
    """每个回合开始前调用，返回值接在本回合用户消息的末尾。"""
    return f"当前时间：{dt.datetime.now(dt.UTC):%Y-%m-%d %H:%M} UTC"
```

时钟这类每回合都会变的内容应该放进 `turn_context_builder`，这样系统提示词在回合之间保持不变，提示词缓存才能命中，原因见「[每回合上下文与提示词缓存](docs/reference.md#每回合上下文与提示词缓存)」。内核还会查找 `system_before_turn`、`system_after_turn`、`compact_history` 和管工具权限的 `tool_permission`。[`examples/a-all-hooks`](examples/a-all-hooks/README.md) 把这些 hook 全部实现了一遍，并写明了每个 hook 在什么时候运行。

### 工具权限

默认所有工具都直接运行。给 Session 传 `--tool-permissions` 可以逐个工具设成允许、询问或拒绝，规则按顺序匹配，第一条命中的生效，`*` 设定其余工具的默认值：

```bash
uv run psi-agent session --tool-permissions 'bash=ask,delete_*=deny,*=allow' ...
```

设成询问的工具在调用前会暂停整批工具，向对话入口发出批准请求。REPL 会问一句 `[y/N]`，桌面应用会弹出确认框，Gateway 用 `POST /sessions/{id}/approvals/{request_id}` 接收回答。被拒绝或没有答复的调用不会执行，模型收到的是一句说明。只有声明自己会作答的入口才会收到批准请求：通过 Gateway 调用时在请求里带上 `approvals=true`。其他入口，以及定时任务和触发器的回合，遇到询问规则会直接拒绝，不会卡住等待。能力包也可以在 `systems/system.py` 里定义 `async def tool_permission(name, args)`，按参数逐次决定，返回 `None` 就沿用上面的规则。在 Python 里用 `Agent` 时，传 `permissions=ToolPermissions.parse(..., approver=...)`，由你的函数作答。

### MCP 服务

Session 可以连接 [MCP](https://modelcontextprotocol.io/specification) 服务，把它的工具和 `tools/` 里的工具一起交给模型。在 YAML 的 session 一项里写 `mcp_servers`，每个服务给 `command`（stdio）或 `url`（streamable HTTP）二选一，工具名是 `<服务名>_<工具名>`：

```yaml
- type: session
  mcp_servers:
    notes:
      command: [uv, run, python, examples/mcp-server/notes_server.py]
```

Session 启动时连接每个服务，并在整个会话期间保持连接。连不上的服务会记一条日志后跳过，不影响其他工具。需要先装 `psi-agent[mcp]`。命令行上用 `--mcp-servers` 传同样内容的 JSON，在 Python 里给 `Agent` 传 `mcp_servers=[McpServer(...)]`。完整例子见 [`examples/mcp-server`](examples/mcp-server/README.md)。

### Skill

skill 是 `skills/*/SKILL.md` 文件。内核不读它们，由你的 `system_prompt_builder` 决定怎样放进提示词，写法可以参考 [`examples/a-simple-bash-only/systems/system.py`](examples/a-simple-bash-only/systems/system.py)。

### 定时任务

定时任务是 workspace 里的 `schedules/<name>/TASK.md`。文件头写 `name` 和五段式的 `cron`，正文在触发时发给 agent：

```markdown
---
name: daily-report
cron: "0 12 * * *"
---
写一份今天的简短进展报告。
```

定时任务要有批准记录才会运行，这条记录由 `schedule_manage` 工具在 agent 创建任务时写入。手写或从别处拷来的 `TASK.md` 不会触发。一个 Session 只触发 `--active-schedules` 指定的那些任务，详细规则见「[定时任务](docs/reference.md#定时任务)」。

### 对话历史

Session 把每段对话存到 `{appdata}/histories/{session_id}.jsonl`，这个位置不在 workspace 里。用同一个 `--session-id` 再启动一次，就能接着上次的对话。详见「[对话历史持久化](docs/reference.md#对话历史持久化)」。

## 示例

| 示例 | 演示什么 |
| --- | --- |
| [`a-simple-bash-only`](examples/a-simple-bash-only/) | 一个 `bash` 工具、一个 skill 和系统提示词，快速开始用的就是它 |
| [`a-simple-windows`](examples/a-simple-windows/) | 同上，工具换成 `powershell` |
| [`http-tool`](examples/http-tool/README.md) | 一个不是 shell 的带类型工具 |
| [`mcp-server`](examples/mcp-server/README.md) | 连接一个 stdio MCP 服务 |
| [`python-api`](examples/python-api/README.md) | 在 Python 里用 `Agent` 和 `@tool`，不需要 YAML |
| [`a-all-hooks`](examples/a-all-hooks/README.md) | 全部 hook，包括工具权限 |
| [`a-simple-schedule`](examples/a-simple-schedule/README.md) | `TASK.md` 的格式 |
| [`agents/desktop`](agents/desktop/README.md) | 完整的海豚能力包，包括工具、skill、记忆和 Method |

## Telegram

```bash
uv run psi-agent channel telegram \
  --session-socket ./channel.sock \
  --bot-token "$PSI_TELEGRAM_BOT_TOKEN" \
  --allowed-user-ids 123456789
```

bot 可以收发文字、图片和文档，回复时通过编辑同一条消息逐步显示。用 `--proxy socks5://...` 或 `PSI_TELEGRAM_PROXY` 设置 SOCKS5 代理。

## 文档

| 内容 | 位置 |
| --- | --- |
| 命令、地址、环境变量、调试日志、Gateway API | [docs/reference.md](docs/reference.md) |
| 代码是怎么组织的 | [ARCHITECTURE.md](ARCHITECTURE.md)（英文） |
| 桌面能力包的操作示例：文件任务、Method、人工交接 | [docs/examples.md](docs/examples.md) |
| 再分发代码或构建产物 | [docs/redistribution.md](docs/redistribution.md)（英文） |
| 各版本的变化 | [CHANGELOG.md](CHANGELOG.md)（英文） |

## 参与贡献

欢迎提 issue 和 pull request。环境准备、测试和 PR 约定写在 [CONTRIBUTING.md](CONTRIBUTING.md)（英文）里。安全问题请按 [SECURITY.md](SECURITY.md) 私下报告。

## 许可

本版本采用 [MIT + NO CLAUDE（MITNC-1.0）](LICENSE.md)，源码公开。许可证不向 Anthropic 及第 2 条列出的其他主体授予权利。再分发时须保留版权声明、许可声明和第 2 条的限制。

[v0.1.0](https://github.com/genuineknowledge/psi-agent/blob/v0.1.0/LICENSE.md) 仍适用 MIT 许可证。第三方组件保留[各自的许可](THIRD_PARTY_NOTICES.md)，品牌标识的使用范围见 [NOTICE.md](NOTICE.md)。
