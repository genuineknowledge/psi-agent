---
name: code-explainer
description: Explain a code file in detail within the full project architecture, covering its role, data flow, relationships, key functions and where to make changes. Load when the user asks "解释一下这个文件" / "explain this file", "这段代码是干什么的" / "what does this code do", "怎么改" / "how do I change this", or wants to understand specific source code in its architectural context.
category: developer-productivity
---

# Code Explainer

## Principles

- **Keywords in the request set the output depth.** Do not wait for the user to state who they are.
- **Locate before you explain.** At every level, the first sentence says which layer the file belongs to.
- **Verify with code-reading tools.** Before explaining, confirm the file exists with `head` / `rg` / `cat`. Do not rely on memory.

## Output levels

The templates below fix the structure. Write the headings and prose in the user's language; keep code, paths and identifiers as they are. The examples further down answer Chinese requests, so they are in Chinese.

### Level 1: full detail (triggers: `逐行解释`, `剖析`, `完整解释`, `详细解析`, i.e. "line by line", "dissect", "explain fully", "detailed analysis")

Use when a newcomer needs the most complete output: an architecture map, a section-by-section explanation of every function, and guidance on making changes.

```
# File: <path>

## Place in the architecture
<end-to-end map of the project, marking where this file sits>
<which part of that path this file is responsible for>

## Layer and role
<which layer it belongs to and what it does there>

## Key structures
<main classes and async def functions, one sentence each>

## Data flow (across layers)
<where input comes from → internal processing → where output goes>
<the external module / layer above / layer below used at each step>

## Related modules
<what it calls, what calls it, which shared components it uses>

## Key code sections
<section-by-section explanation of the functions or blocks the user cares about>
<after each section, one line: "if you want to change X, this is where">
```

### Level 2: concise overview (triggers: `解释一下这个文件`, `这个文件是干什么的`, i.e. "explain this file", "what is this file for")

Use when the user already knows where the file belongs and needs no architecture map, only a quick view of its overall structure.

```
Layer | What the file does
Key classes/functions, one line each | Data flow overview
Related modules | What not to change
An offer to go deeper on any specific part
```

### Level 3: function focus (triggers: `这段代码是干什么的`, `这个函数怎么实现的`, i.e. "what does this code do", "how is this function implemented")

Use when the user already knows where the file belongs and wants to understand how a specific function works.

```
Layer, in one sentence
Key function (line numbers + one-line description)
Section-by-section explanation (line range + responsibility + what changing it would do)
What not to touch
```

### Level 4: change location (triggers: `改哪里`, `怎么改`, `改动点在哪里`, i.e. "where do I change it", "how do I change it", "where is the change point")

Use when the user already understands the logic and only wants to know exactly what to change and what not to touch.

```
Layer
Key file | key function | line numbers
What to change
What not to touch
Test command
```

## Examples

### Level 1: full detail

User: "逐行解释 runtime/_manager.py"

```
# 文件: runtime/_manager.py

## 架构定位
Gateway 进程的整体结构：
  Gateway 进程
  ├─ runtime/ 层 —— 实例生命周期管理
  │   ├─ AIManager → 管理 AI 实例生命周期
  │   ├─ SessionManager → 管理 Session 实例生命周期
  │   ├─ RouterManager → 管理 Router 实例生命周期
  │   └─ TitleManager / SummaryManager → 管理会话标题与摘要
  └─ gateway/ 层 —— HTTP 骨架
      └─ server.py → REST API 路由注册
          ↑
   runtime/ 各 Manager 都依赖同一个底层工具文件：
   runtime/_manager.py —— 共享工具函数

_manager.py 在 runtime/ 层中处于最底层——它不调用任何人，
而是被各 Manager 模块共同依赖。

## 归属与角色
属于 runtime/ 层内部工具模块（文件名以 _ 开头，表示不对外暴露）。
不包含任何业务逻辑，只提供 6 个纯工具函数。

## 关键结构
_new_uuid()              生成短 UUID（去掉连字符的 hex 形式），用于标识 AI/Session/Router 实例
_noop()                  空异步函数，作为 persist 回调的默认值
_socket_path()           根据平台生成 socket 文件路径：
                          Linux → /tmp/psi/{kind}/{id}.sock
                          Windows → \\.\pipe\{prefix}\{kind}\{entity_id}
_ensure_socket_dir()     创建 socket 文件的父目录（仅 Linux）
_remove_socket()         删除残留的 socket 文件（仅 Linux）
_wait_socket()           轮询等待 socket 就绪（一直 ping 直到能连上）

## 数据流（含跨层关系）
_manager.py 本身没有数据流——它是一个纯工具库，不维护状态，不产生数据。

但各 Manager 的 create() 方法有固定的调用顺序，展示了 runtime 层与 AI/Session 层的握手：
  _new_uuid() → _socket_path() → _ensure_socket_dir()
  → 【启动目标进程】→ _wait_socket() → 注册到 _entries
  → 失败时 _remove_socket()

  _wait_socket() 这里跨越了 Gateway → AI/Session 的边界：
  Gateway 启动子进程后，需要通过 socket 等待对方就绪
  → 这是 runtime 层和 AI/Session 层之间唯一的「握手」环节

## 关联模块
被调用于（先 grep 导入方再列，不凭印象写数量）：
  runtime/_ai_manager.py       ← 6 个函数全部用到
  runtime/_session_manager.py  ← 6 个函数全部用到
  runtime/_router_manager.py   ← 6 个函数全部用到
  runtime/_title_manager.py    ← _noop 仅作默认回调
  runtime/_summary_manager.py  ← _noop 仅作默认回调

调用了：
  sys.platform            → 判断操作系统（决定 socket 还是 pipe）
  uuid.uuid4()            → 生成唯一 ID
  aiohttp                 → NamedPipeConnector / UnixConnector / ClientSession
  anyio.Path / anyio.sleep → 异步文件操作 + 等待

不依赖于 runtime 层的任何其他模块，也不依赖 gateway 层。

## 关键代码段说明

### _socket_path() 约 L29-32
def _socket_path(prefix, kind, entity_id):
    if sys.platform == "win32":
        return rf"\\.\pipe\{prefix}\{kind}\{entity_id}"
    return f"/tmp/{prefix}/{kind}/{entity_id}.sock"

这是最简单的函数，但它承载了一个重要架构决策：
所有组件通信都通过 socket 文件或命名管道，不依赖 TCP 端口。
不同项目用不同文件路径互不干扰，没有端口冲突。
→ 如果你想改 socket 文件的存放位置（比如不想用 /tmp/），就在这里改。

### _wait_socket() 约 L51-74
async def _wait_socket(path, timeout_sec=_SOCKET_READY_TIMEOUT_SECONDS):
    ... 平台分支选择 connector ...
    deadline = anyio.current_time() + timeout_sec
    session = aiohttp.ClientSession(connector=connector)
    try:
        while anyio.current_time() < deadline:
            try:
                async with session.get("http://localhost/") as _resp:
                    pass
                return
            except Exception:
                await anyio.sleep(0.1)
        raise TimeoutError(...)
    finally:
        with anyio.CancelScope(shield=True):
            await session.close()

① 平台分支：Windows 走 NamedPipe，其他走 Unix socket
   → 对应 AGENTS.md 中 socket 传输的跨平台约定
   → 不要简化这个分支，否则 Windows 上会报 NotImplementedError

② deadline 循环：每 0.1 秒 ping 一次，超过 timeout_sec 就抛 TimeoutError
   → 上限来自模块级 _SOCKET_READY_TIMEOUT_SECONDS（L17，当前 120s）
   → 改重试间隔动 anyio.sleep(0.1)；改超时上限动 L17 或调用时传 timeout_sec
   → 这个上限不能去掉：服务起不来时没有上限会把整个 Gateway 请求挂死

③ CancelScope(shield=True)：即使外部 cancel 信号来了，
   也要保证关闭连接、不泄露资源
   → 这是 psi-agent 全框架的统一约定
   → 不要删 shield，否则 cancel 时会泄露 aiohttp 连接

### _remove_socket() 约 L40-48
async def _remove_socket(path):
    if sys.platform == "win32":
        return
    ...

Windows 上直接 return——命名管道没有文件可删。
→ 这个 return 分支不要删。POSIX 上 `_remove_socket` 是删除实例或启动失败时再删一次。
  监听进程自己的 finally 不删；正常停止时 asyncio 会 unlink，下次绑定前也会清掉残留的 socket 文件。
  见根 AGENTS.md「Pitfalls」第 1 条和「Architecture decisions」里「Socket files are not unlinked by the listener」一段。
  清理是显式动作、只在 POSIX 做，两边都不能顺手"统一"掉。

### _new_uuid() 与 _noop() 约 L20-26
这两个最简单，但体现了一个设计习惯：
_noop() 用作默认回调值，而不是 None。
这样所有调用处不用写 if callback:，符合 Default over None 原则。
→ 一般不需要改这两处。
```

### Level 2: concise overview

User: "解释一下 runtime/_manager.py"

```
归属: runtime/ 层内部工具模块（_ 开头 = 不对外暴露）
职责: 提供 6 个纯工具函数：ID生成 / socket路径 / 目录创建 / 文件删除 / 就绪等待 / 空回调
关键结构:
  _socket_path()    — 跨平台路径生成（核心架构决策：通信走 socket/pipe 不走 TCP）
  _wait_socket()    — 轮询握手（runtime 层和 AI/Session 层的唯一握手点）
  _ensure_socket_dir() / _remove_socket() — 目录创建 + 残留清理
  _new_uuid() / _noop() — 工具函数
数据流: 无自身数据流，被各 Manager 的 create/delete 流程按顺序调用
关联: 被 runtime/ 下 _ai_manager / _session_manager / _router_manager / _title_manager / _summary_manager 导入
不建议改: _new_uuid / _noop 不需要动；_remove_socket Windows return 不要删

可继续问我更具体的函数，如"解释一下 _wait_socket 怎么实现的"
```

### Level 3: function focus

User: "解释一下 _wait_socket 这个函数怎么实现的"

```
归属: runtime/_manager.py

_wait_socket(path: str, timeout_sec: float = _SOCKET_READY_TIMEOUT_SECONDS)  @约 L51-74
职责: 轮询等待 socket/pipe 就绪
调用者: grep 出的每一处都列出 —— 例如 _ai_manager.py、_router_manager.py、_session_manager.py 中的调用行

L53-58: 平台分支——Windows 走 NamedPipe，其他走 Unix socket
        → 对应 AGENTS.md 中 socket 传输的跨平台约定
L60-71: deadline 循环——每 0.1 秒 ping 一次，超时抛 TimeoutError
        → 改重试间隔在循环里；改超时上限动 L17 的 _SOCKET_READY_TIMEOUT_SECONDS
          或在调用处传 timeout_sec，不必改本文件
L72-74: CancelScope(shield=True) 保护 session.close()
        → psi-agent 全框架的取消安全统一约定
        → 不要删 shield，否则 cancel 时会泄露连接

不动区域：
- _new_uuid() 和 _noop() 不需要改
- Windows 分支判断不要简化
```

### Level 4: change location

User: "给 socket 等待加超时改哪里"

```
归属: runtime/_manager.py
文件: _manager.py
函数: _wait_socket()
行号: L51-L74
改动点: 超时已实现——上限是模块级 _SOCKET_READY_TIMEOUT_SECONDS（L17，当前 120s），
        由 timeout_sec 参数默认值传入，循环按 deadline 判定。
        要改默认上限动 L17；要让某个调用方单独用别的值，传 timeout_sec 即可，不用改本文件。
不动区域: CancelScope(shield=True) 不要动
测试: 需通过 AIManager/SessionManager 的集成测试验证，见 tests/integration/
```


## Fallback

If the request matches no level's triggers, default to **Level 2 (concise overview)**.

Why: Level 1 is too long to be the default (a full architecture map plus line-by-line code). Levels 3 and 4 need a clear target function or change intent. Level 2 balances information density against reading cost, and the user can ask for more.

## Do not

- Do not draw the architecture map at Levels 2, 3 or 4 unless the user asks for it.
- Do not start explaining before reading the file. Confirm with `head` / `rg` / `cat` first.
- Do not assume the user knows what to ask. End Level 1 with a prompt such as "ask me about anything more specific", in the user's language.

