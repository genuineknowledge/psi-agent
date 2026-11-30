# psi-agent 参考资料

> [English](reference_en.md)

这里收录命令、地址、环境变量、调试日志、对话历史的存放位置、Gateway 接口和安装包核对方法。第一次使用请先看 [README](../README.md) 的「快速开始」。

## CLI 一览

`psi-agent --help` 列出的子命令如下：

```
psi-agent
├── run                       # 按 YAML 配置批量启动各组件（psi-agent run config.yml）
├── ai                        # 统一的 AI 后端，转发到任意 LLM provider
├── session                   # Session 层的入口与编排
├── channel                   # 用户界面通道
│   ├── repl                  # 交互式 REPL
│   ├── cli                   # 发送单条消息
│   └── telegram              # Telegram bot
├── gateway                   # 已弃用，请改用 gateway-desktop
├── gateway-desktop           # 桌面端 Gateway，包含 REST 核心、spa-v2、托盘与 webview、登录
├── router                    # 在统一入口后面运行一个明确选定的 Router 模式
└── logs                      # 删除从未写入内容的零字节 psi-debug-*.log
```

保留 `gateway` 只是为了让旧的启动命令还能用，新部署请直接用 `gateway-desktop`。

## 分开启动各组件

想单独观察某个组件时，可以在三个终端里分别启动。下面的地址是 macOS 和 Linux 的写法：

```bash
# 终端 1
uv run psi-agent ai \
  --provider openai \
  --model gpt-4o-mini \
  --base-url https://api.openai.com/v1 \
  --session-socket ./ai.sock

# 终端 2
uv run psi-agent session \
  --workspace ./examples/a-simple-bash-only \
  --channel-socket ./channel.sock \
  --ai-socket ./ai.sock

# 终端 3
uv run psi-agent channel repl --session-socket ./channel.sock
```

终端 1 从 `PSI_AI_API_KEY` 读取 key，也可以用 `--api-key` 直接传入。只想发一条消息时，把终端 3 换成 `psi-agent channel cli --session-socket ./channel.sock --message "..."`。

在 Windows 的 PowerShell 里，续行用反引号，地址要换成命名管道：

```powershell
uv run psi-agent ai --provider openai --model gpt-4o-mini `
  --base-url https://api.openai.com/v1 --session-socket '\\.\pipe\psi-ai'
uv run psi-agent session --workspace ./examples/a-simple-windows `
  --channel-socket '\\.\pipe\psi-chan' --ai-socket '\\.\pipe\psi-ai'
uv run psi-agent channel repl --session-socket '\\.\pipe\psi-chan'
```

如果装了 [Nix](https://nixos.org/) 并开启了 flakes，不必自己安装 Python 和 Node，就能直接启动一个不带窗口的 Gateway：

```bash
nix run github:genuineknowledge/psi-agent -- gateway-desktop --listen http://127.0.0.1:8080
```

`nix develop` 会进入一个带有 Python、`uv` 和 `node` 的开发环境。

不传 `--listen` 时，Gateway 监听 `127.0.0.1` 上的一个随机端口，并把地址写进日志。`--listen` 必须带 `http://` 前缀。从源码启动而没有构建前端时，浏览器里只会显示一页构建说明。`--tray`、`--browser`、`--webview` 和 `--socket-path` 的用法写在 [Gateway 层设计文档](../src/psi_agent/gateway/AGENTS.md#cli-integration)里，该文档是英文的。

`psi-agent run` 在批量模式下把日志级别固定为 INFO，YAML 里的 `verbose` 不起作用。想看某几个模块的 DEBUG 日志，请用下文介绍的 `PSI_DEBUG_MODULES`。

## 传输协议

所有组件都根据地址前缀自动选择传输方式：

| 地址格式 | 传输方式 |
|----------|------|
| `./ai.sock`，即文件系统路径，相对路径和绝对路径都可以 | Unix socket，只能在 POSIX 上用 |
| `http://127.0.0.1:8080` | TCP |
| `\\.\pipe\name` | 命名管道，只能在 Windows 上用 |

AI 和 Session 组件不必关心底层用的是哪种连接，这件事统一由 `_sockets.py` 处理。

命名管道是 Windows 上三个进程用来互相找到对方的名字，并不是磁盘上的文件。程序必须收到的地址始终是下面这一串，开头正好是两个反斜杠：

```text
\\.\pipe\psi-ai
```

`\\.\pipe\` 是 Windows 规定的前缀，`psi-ai` 是这个例子里起的名字。Session 和 REPL 之间要换一个名字，写成 `\\.\pipe\psi-chan`，前缀不变。少写一个反斜杠就变成了 `\.\pipe\psi-ai`，程序不认这个地址，会直接抛出 `ValueError`。

同一个地址在不同的地方要写成不同的样子。有些环境会把每两个反斜杠合并成一个，所以那里要多写一倍，合并之后程序收到的仍然是上面那一串。下表每一行都在 Windows 上验证过，代码可以整段复制，但只能粘贴到该行所说的地方：

| 环境 | 写法 | 说明 |
|------|------|------|
| cmd | `psi-agent ai --session-socket \\.\pipe\psi-ai ...` | 照原样写 |
| PowerShell | `psi-agent ai --session-socket '\\.\pipe\psi-ai' ...` | 加单引号或不加引号，都会原样传入 |
| Git Bash / MSYS | `psi-agent ai --session-socket '\\\\.\\pipe\\psi-ai' ...` | 即使在单引号里，每个反斜杠也要写两遍，因为 shell 会去掉一层。REPL 还需要用 `winpty` 启动 |
| YAML（`psi-agent run`） | `session_socket: \\.\pipe\psi-ai` | 不加引号或加单引号时照原样写，放在双引号里要写成 `"\\\\.\\pipe\\psi-ai"` |

> **Windows 上的注意事项**：Windows 没有 Unix socket，asyncio 在那里也没有 `create_unix_connection`。所以在 Windows 上传入文件系统路径会被**直接拒绝，并抛出说明清楚的 `ValueError`**，而不会退化成 Unix socket，最后在 aiohttp 深处抛出一个看不出原因的 `NotImplementedError`。在 Windows 上请使用 `\\.\pipe\name` 形式的命名管道地址，各环境的写法见上表。

> **POSIX 上的注意事项**：反过来，命名管道只能在 Windows 上用，因为它依赖 asyncio 的 `ProactorEventLoop`，而这个类在其他平台上根本不存在。所以在 Linux 或 macOS 上传入 `\\.\pipe\name` 同样会被**直接拒绝，并抛出说明清楚的 `ValueError`**，而不会让 aiohttp 内部的平台检查抛出看不出原因的 `AttributeError`。在 POSIX 上请使用文件系统路径或 TCP 地址。

组件之间的协议错误有两种形式。

第一种出现在 HTTP 层面，不经过流式传输。请求解析失败时，返回 HTTP 错误状态码和下面这样的 JSON：

```json
{
  "error": {
    "message": "...",
    "type": "...",
    "param": null,
    "code": 400
  }
}
```

第二种出现在 SSE 层面。已经返回 HTTP 200 之后再出错，错误会以 ChatCompletionChunk 的形式顺着流发下去。`finish_reason` 取值 `error` 是 psi-agent 的扩展，只出现在组件之间的 socket 上，Gateway 发给浏览器的流里没有它。Gateway 总会发送 `[DONE]`，Session 只在成功时发送，AI 不发送，流结束就意味着响应结束。

```text
data: {"id": "error", "choices": [{
  "index": 0,
  "delta": {"content": "[Upstream Error]: ..."},
  "finish_reason": "error"
}]}
```

## 环境变量

| 变量 | 用途 |
|------|------|
| `PSI_AI_PROVIDER` | AI provider，例如 openai、anthropic、gemini |
| `PSI_AI_MODEL` | 模型名 |
| `PSI_AI_API_KEY` | API key |
| `PSI_AI_BASE_URL` | 上游服务的 base URL |
| `PSI_MAX_CONTEXT_TOKENS` | 触发上下文压缩的 prompt token 阈值。不设时为 200000，设为 `0` 关闭压缩 |
| `PSI_TOOL_PERMISSIONS` | 没传 `--tool-permissions` 时使用的工具权限规则，例如 `bash=ask,delete_*=deny`。不设时所有工具都允许 |
| `PSI_CONTENT_ROOTS` | 额外的内容根目录，加载其中的 `tools/`，优先级低于能力包。写成 `name=path`，多项用系统路径分隔符隔开。同名工具时靠后的条目优先，能力包优先于所有条目。不设时只用能力包的 `tools/` |
| `PSI_APPDATA` | AppData 根目录，存放历史、todo 和 Gateway 状态。不设时使用用户数据目录下的 `Haitun/` |
| `PSI_TELEGRAM_BOT_TOKEN` | Telegram bot token |
| `PSI_TELEGRAM_PROXY` | Telegram 使用的 SOCKS5 代理 |
| `PSI_DEBUG_MODULES` | 需要输出 DEBUG 日志的模块名单，用逗号或分号分隔。不设时不创建调试日志文件 |
| `PSI_DEBUG_LOG_PATH` | 调试日志的路径，可以包含 `{pid}`。不设时根据 `PSI_APPDATA` 推导 |

命令行参数优先于环境变量。AI 参数 provider、model、api_key、base_url 以及 channel 的认证参数都是可选的，没有传入时读取环境变量。Socket 路径参数 `--session-socket`、`--channel-socket` 和 `--ai-socket` 必须传入。

## 定向 DEBUG 日志写在哪里，里面有什么

只有设置了 `PSI_DEBUG_MODULES` 才会生成这个文件，默认是关闭的。例如设置 `PSI_DEBUG_MODULES=psi_agent.ai.server,psi_agent.channel._core`，stderr 的日志级别不会改变。

文件的位置按以下顺序决定。设置了 `PSI_DEBUG_LOG_PATH` 就用它，路径里可以带 `{pid}`。否则写到 `<PSI_APPDATA>/logs/psi-debug-<进程号>.log`。两者都没有设置时，写到系统用户数据目录下的 `logs/`，这个目录由 `platformdirs` 按应用名 `Haitun` 确定。每个进程一个文件，单个文件到 20 MB 时轮转，最多保留 10 份并用 gzip 压缩，所以每个进程最多占用约 200 MB 磁盘。没有日志可写的进程不会创建文件。

文件里只有你列出的模块的 DEBUG 记录，没有列出的模块仍会记录 WARNING 及以上级别。列出 `psi_agent.ai.server` 时，文件里会有**发给模型的请求和模型返回的原始数据流**，也就是**真实的对话内容、工具输出、文件内容和用户标识**，而且**没有做脱敏处理**。

这个日志默认关闭，排查完请及时关掉。不要把文件复制到本机以外，也不要贴进工单或聊天。需要清理时，删除该目录下的 `psi-debug-*.log*`。`psi-agent logs` 只会删除 0 字节的空文件。

## 对话历史持久化

Session 会自动把对话历史保存到 `{appdata}/histories/{session_id}.jsonl`。`{appdata}` **不在 workspace 下面**，按以下优先级确定：

| 优先级 | 来源 | 取值 |
|--------|------|------|
| 1 | 命令行参数 `--appdata` | 参数给出的路径 |
| 2 | 环境变量 `PSI_APPDATA` | 变量给出的路径 |
| 3 | 两者都为空时的默认值 | 操作系统用户数据目录下的 `Haitun/` |

默认值由 `platformdirs` 决定。Windows 上是 `%LOCALAPPDATA%\Haitun`，也就是 `C:\Users\<user>\AppData\Local\Haitun`；macOS 上是 `~/Library/Application Support/Haitun`；Linux 上是 `~/.local/share/Haitun`。第一次写入时会自动创建这个目录，并在里面放一个 `.gitignore`。

读取历史时会先找 `{appdata}/histories/`，找不到再回到旧路径 `{workspace}/histories/{session_id}.jsonl`。**新内容一律写到 AppData**。旧路径只读不写，只是为了兼容迁移到 AppData 之前留下的历史文件。

如果想把历史留在 workspace 里，方便和项目一起打包或挂载，可以显式指定 `--appdata` 或设置 `PSI_APPDATA`，例如 `--appdata ./workspace/.psi/appdata`。

不传 `--session-id` 时会自动生成一个 UUID。传入自己的 ID 可以接着之前的会话继续，ID 只能包含 `[a-zA-Z0-9_-]` 中的字符。

历史文件是 JSONL 格式，每行一条消息，写入是原子的，先写临时文件，再用 `anyio.Path.replace` 替换。

历史按**回合提交**。用户消息会立即写入磁盘，作为崩溃时的恢复基线，工具轮和最终回答在各自的检查点提交。模型报错、用户停止和客户端断开分别会在磁盘和界面上留下什么，写在 [Session 层设计文档](../src/psi_agent/session/AGENTS.md)的「Session outcome table and state ownership」一节里，该文档是英文的。

用同一个 `--session-id` 再启动一次，就会接着上次的历史继续。地址的写法取决于平台：

```bash
# macOS / Linux
uv run psi-agent session --session-id mychat --channel-socket ./channel.sock --ai-socket ./ai.sock
```

```powershell
# Windows。在这里 ./channel.sock 会被直接拒绝
uv run psi-agent session --session-id mychat --channel-socket '\\.\pipe\psi-chan' --ai-socket '\\.\pipe\psi-ai'
```

## 定时任务

定时任务是 workspace 里的 `schedules/<name>/TASK.md`。文件头写 `name` 和 `cron`，正文会在触发时作为一条消息发给模型。

一个任务要同时满足两个条件才会触发。第一，它有一条批准记录。批准记录存在 AppData 里，同时绑定任务内容、workspace 和能力包，其中任何一项变了都要重新批准。目前只有 agent 用 `schedule_manage` 工具创建任务时才会写这条记录，所以手写的 `TASK.md` 或随项目目录拷来的 `TASK.md` 会被列出来，但不会触发。第二，运行它的 Session 激活了它。

每个 Session 都会读到 workspace 里的全部任务，但只触发自己激活的那些。`--active-schedules a,b` 只激活这两个任务，`--active-schedules '*'` 激活全部任务，包括启动之后才新建的。`--deactive-schedules x` 从中排除指定的任务，排除的优先级更高。默认一个任务都不激活。想表达「除了这几个都归我」，要写成 `'*'` 再加上排除名单，因为逐个列出的名单覆盖不到以后新建的任务。

一个任务只能被一个 Session 激活，否则同一条提醒会按在线会话的个数重复触发。Gateway 为每个 workspace 只维护一个激活全部任务的调度 Session。它连接哪个 AI 由 `psi-agent gateway-desktop --scheduler-ai-id` 决定，留空时不启动调度 Session。

每个任务单独加载、单独运行。某个任务读取失败、YAML 解析出错或者 cron 不合法时，只会跳过这一个任务。任务文件改动后会热重载。任务触发时会先拿到会话锁，所以同一个 Session 里的任务按顺序执行。

## 每回合上下文与提示词缓存

`turn_context_builder` 每个回合都会被调用，它的返回值不放进系统提示词，而是附在本回合用户消息的末尾。这样做有两个原因。一是如果每回合都重建系统提示词，就要重新扫描整个能力包。二是模型服务商按请求前缀做缓存，而系统提示词就在请求的最前面，只要每回合改动它，哪怕只改最后一行，缓存也永远不会命中。把容易变化的内容放到请求末尾，变化只影响当前回合，前缀保持稳定，这是缓存能够生效的前提。框架本身不会替你开启缓存，例如 Anthropic 的 [prompt caching](https://docs.anthropic.com/en/docs/build-with-claude/prompt-caching) 需要在请求里显式加上 `cache_control`。

没有定义 `turn_context_builder` 时，提示词里描述「现在」的内容会停留在上一次构建时的状态，只有 `system_prompt_rebuild_checker` 返回 True 时才会整体重建。`turn_context_builder` 抛出异常、返回非字符串或返回空字符串时，一律视为这个回合没有这部分内容。

## Gateway REST API

Gateway 提供下列 REST 端点。API 端点只在这张表里列出，SPA 页面路由和旧路径重定向 `/spa*`、`/spa-v2*` 不在表中。`/auth/*` 只有在配置了云端账号服务 `PSI_AUTH_ENDPOINT` 时才会注册，没有配置时一个都没有。状态码、字段和错误码等约定写在 [Gateway 层设计文档的 REST API 一节](../src/psi_agent/gateway/AGENTS.md#rest-api)里，该文档是英文的。

| Method | Endpoint | 说明 |
|--------|----------|------|
| POST | `/ais` | 创建 AI 实例 |
| DELETE | `/ais/{ai_id}` | 删除 AI |
| GET | `/ais` | 列出所有 AI |
| POST | `/routers` | 创建并启动 Router |
| DELETE | `/routers/{router_id}` | 停止并删除 Router |
| GET | `/routers` | 列出所有 Router |
| POST | `/sessions` | 创建 Session |
| DELETE | `/sessions/{session_id}` | 删除 Session |
| GET | `/sessions` | 列出所有 Session |
| POST | `/sessions/{session_id}/relocate` | 换到新的 workspace 或 agent，先新建 Session，再删除旧的 |
| POST | `/sessions/{session_id}/chat` | Web UI 对话，以 SSE 流式返回 |
| GET | `/sessions/{session_id}/history` | 获取会话历史 |
| GET | `/sessions/{session_id}/todos` | 获取会话的 todo 列表 |
| GET | `/sessions/{session_id}/todo-segments` | 列出 todo 子任务分段 |
| GET | `/sessions/{session_id}/todo-segments/{segment_id}` | 获取一个分段及其中的 todo |
| POST | `/sessions/{session_id}/todo-segments/{segment_id}` | 设置分段标题 |
| GET | `/sessions/{session_id}/recipients` | 列出这个会话的对话会发给哪些模型接收方，只含主机名，不含密钥 |
| POST | `/sessions/{session_id}/approvals/{request_id}` | 回答一次 `ask` 工具审批 |
| GET | `/titles` | 获取所有会话标题 |
| POST | `/titles` | 设置会话标题 |
| POST | `/titles/generate` | 由 AI 生成标题 |
| GET | `/summaries` | 获取所有任务摘要 |
| POST | `/summaries` | 设置任务摘要 |
| POST | `/summaries/generate` | 由 AI 生成任务摘要 |
| GET | `/defaults` | 默认的 agent、workspace 和 appdata |
| GET | `/workspace/cwd` | 获取工作目录 |
| GET | `/workspace/places` | 选择目录时的快捷位置和盘符 |
| GET | `/workspace/browse` | 浏览目录，用 `?path=...` 指定 |
| GET | `/workspace/file` | 按路径读取文件，以 base64 返回 |
| POST | `/workspace/reveal` | 在本机文件管理器中显示该路径 |
| POST | `/ui/attention` | 后台回合结束时提醒托盘或窗口 |
| GET | `/ui/prefs/survey` | 只为兼容旧客户端保留，当前界面不调用 |
| POST | `/ui/prefs/survey` | 只为兼容旧客户端保留，当前界面不调用 |
| GET | `/ui/prefs/language` | 读取界面语言 |
| POST | `/ui/prefs/language` | 保存界面语言 |
| GET | `/auth/status` | 当前登录状态，不含 token |
| POST | `/auth/send-code` | 发送验证码 |
| POST | `/auth/verify` | 校验验证码 |
| POST | `/auth/complete` | 新用户完成注册 |
| POST | `/auth/bind` | 绑定手机号或邮箱 |
| DELETE | `/auth/identities/{provider}` | 解绑一种登录方式 |
| GET | `/auth/me` | 当前账号 |
| POST | `/auth/logout` | 登出并清除本机凭证 |
| GET | `/auth/devices` | 已登录的设备 |
| DELETE | `/auth/devices/{device_id}` | 让一台设备下线 |
| GET | `/health` | 进程是否在响应，以及前端页面是否可读 |
| GET | `/` | 302 跳转到桌面 Web Console |
| GET | `/openapi.json` | OpenAPI schema |
| GET | `/favicon.ico` | 网站图标，只有设置了 `--icon` 时才有，否则返回 404 |

### Web Console 聊天协议

`POST /sessions/{session_id}/chat` 接收一组 Chunk，返回 SSE 流。

请求：
```json
{
  "chunks": [
    {"type": "text", "text": "Hello!"},
    {"type": "blob", "name": "image.png", "data": "base64..."}
  ]
}
```

响应（SSE）：
```
data: {"type": "reasoning", "text": "Let me think..."}
data: {"type": "text", "text": "Hello! "}
data: {"type": "blob", "name": "generated.png", "data": "base64..."}
data: {"type": "error", "error": "..."}
data: [DONE]
```

**接收方守卫。** 会话已有历史时，Gateway 只把对话发给用户批准过的接收方。请求可以带上 `expected_recipients`，表示期望的接收方清单版本，也可以带上 `approve_recipients`，表示用户看过并同意的版本。当前清单与已批准的版本不一致时，包括从未批准过的情况，Gateway 返回 `409 recipients_changed`，并且不转发任何内容。清单及其版本可以从 `GET /sessions/{session_id}/recipients` 获取。

## 打包与正式安装包

本仓库公开的是源码。桌面安装包不在这里构建，也不在这里签名或公证。

Windows 安装包用 Inno Setup 制作，macOS 安装包是 dmg，两者都由发布方在本仓库之外制作，签名和公证也在那里完成。本仓库 CI 里的 [`pyinstaller.yml`](../.github/workflows/pyinstaller.yml) 和 [`nuitka.yml`](../.github/workflows/nuitka.yml) 只产出可以运行的 `psi-agent` 可执行文件，它们不是正式安装包。

在本仓库里可以核对三样东西：源码本身、能力包 `agents/desktop`，以及解开后的安装包应当包含哪些文件。[`packaging/expected-contents.toml`](../packaging/expected-contents.toml) 列出了这些文件，[`scripts/check_bundle_contents.py`](../scripts/check_bundle_contents.py) 用来核对一个已经解开的目录：

```bash
# 核对全部三组
uv run python scripts/check_bundle_contents.py <解包目录>

# 只核对可执行文件
uv run python scripts/check_bundle_contents.py pyinstaller-dist --group kernel
```

需要正式安装包、它的数字签名或公证记录时，请向发布方索取。产品介绍和下载入口在[产品主页](https://www.genuineknowledge.cn/haitun/)。
