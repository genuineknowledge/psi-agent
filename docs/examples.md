# 示例：文件任务、保存与调用 Method、人工交接

> [English](examples_en.md)

本页写给在桌面版或命令行里使用 `agents/desktop` 能力包的开发者。

每个示例都列出了过程中写入的文件，这些文件分布在三个地方。workspace 是用户打开的目录，桌面版默认用桌面上的 `haitun交付`，下文写作 `<workspace>`。AppData 是进程保存状态的目录，Windows 上默认是 `%LOCALAPPDATA%\Haitun`，macOS 上默认是 `~/Library/Application Support/Haitun`，可以用 `--appdata` 或 `PSI_APPDATA` 修改，下文写作 `<appdata>`。能力包 `agents/desktop` 是只读的，示例不会往里写任何东西。

## 1. 普通文件任务

在桌面版里新建任务，说「把这三段会议纪要整理成一份 Word 文档」。

这个回合写入的文件如下：

| 文件 | 位置 | 由谁写入 |
| --- | --- | --- |
| 产出的 `.docx` | `<workspace>` 下，文件名由模型决定 | 文档工具 |
| `<appdata>/histories/<session id>.jsonl` | AppData | Session 按回合提交，先写用户消息，再追加工具轮和最终回答 |
| `<appdata>/todos/<session id>.json` | AppData | 只有模型用 todo 工具记录步骤时才会出现 |
| `<workspace>/.fusion-memory/evidence.jsonl` 与 `memory.sqlite3` | workspace | 回合结束后的 `system_after_turn` 钩子，只收录普通对话文本 |

回复中以 `[SEND:<绝对路径>]` 标出的文件会作为附件出现在对话里。每种回合结局在磁盘和界面上各留下什么，写在 `src/psi_agent/session/AGENTS.md` 里。

## 2. 保存并调用一个 Method

**保存。** 说「用 method 把『每周汇总三个数据源、交叉核对、生成周报』固化成可复用的流程，保存为 weekly-report」。模型读过 `skills/method/SKILL.md` 后会写出下面两类文件：

| 文件 | 内容 |
| --- | --- |
| `<workspace>/methods/registry/weekly-report/weekly-report.method` | Method 源码。也可以用同名的 `.g4`，两者同时存在时以 `.method` 为准 |
| `<workspace>/methods/registry/weekly-report/instructions/*.md` | 源码引用的说明文件，没有引用就不会生成 |

可复用的 Method 只保存在 `methods/registry/<slug>/` 下。一次性的 Method 放在 `<workspace>/methods/<task-slug>/`。

**调用。** 在新任务里说「跑一下 weekly-report」。模型先用 `method_manage` 找到它，再这样调用：

```text
run_method(method_path="methods/registry/weekly-report/weekly-report.method", inputs_json="{...}")
```

每次运行都会把全部 Artifact 以 Markdown 格式写到 `<workspace>/methods/registry/weekly-report/runs/<run id>/artifacts/`。

## 3. 人工交接：暂停与恢复

Method 里有 Human Step 时，`run_method` 运行到这一步就会停下，返回一个等待结构：

```json
{"$method/control": {"status": "waiting_for_human", "run_id": "...",
  "request": {"request_id": "...", "step_id": "...", "question": "...", "options": ["..."]}}}
```

这时写入的文件如下：

| 文件 | 内容 |
| --- | --- |
| `<workspace>/.psi/method/runs/<run id>.json` | 等待状态和 checkpoint，包括已完成的 Step 和已有的 Artifact 值。这是私有文件，不要放进版本库 |
| `<workspace>/.psi/method/session-runs/<run id>/` | 子 Agent 会话的运行目录 |

模型用 `clarify` 工具把 `request` 里的问题交给用户，然后结束这个回合。

**恢复。** 用户可以隔很久再回来，中途关掉桌面版也没有关系。

1. 打开桌面版。工作区里所有等待回答的问题都列在侧栏的「待您处理」里，每个问题占一行，重启后依然保留。也可以在历史任务里打开原来的任务，问题就在它的最后一条回复里。
2. 在「待您处理」的那一行里回答，或者直接在原任务里回答。
3. 模型调用 `run_method_resume(run_id=..., request_id=..., human_response_json=...)`，从 checkpoint 继续执行，已完成的 Step 不会重跑。

`run_id` 和 `request_id` 都在原回合的工具结果里，所以要在**同一个任务**里回答。在新任务里模型拿不到这两个 ID，只能从头运行。从「待您处理」回答时，界面会把两个 ID 连同放在 ```` ```answer ```` 围栏里的回答一起发给启动这次运行的会话。那个会话已经不在时，界面只会改发给运行同一个能力包、并且 Gateway 确认已加载 `run_method_resume` 的会话。找不到这样的会话，界面会说明原因并禁止提交。整个过程不需要手动输入任何 ID。围栏之外随消息附带的每回合上下文，比如日期和时间，不算作回答的一部分，所以同一个回答即使在上下文不同的时候重发，也会被当作同一个回答。

重复提交同一个回答会返回已有的结果，不会产生新的产物。对已经回答过的问题提交不同的回答会被拒绝，报错为 `already has a different response`。能打开这个任务的人都可以回答，产品不支持指定审批人，也不核对回答者的身份。

`foreach` 里的 Human Step 不受支持，因为这类请求不带迭代编号。`run_method` 会在启动时报错，不创建运行记录，「待您处理」里也不会出现这一项。

没有 Human Step 的 Method 不会写 `.psi/method/runs/`，也无法恢复，它在一次 `run_method` 调用里就会跑完。

## 4. 编写自己的能力包：全部 7 个钩子

[`examples/a-all-hooks/`](../examples/a-all-hooks/) 是一个最小的能力包，实现了内核会查找的全部 7 个钩子，每个钩子只做一件能观察到的事。每个钩子何时运行、参数怎样传入、出错时会怎样，都写在它的 `systems/system.py` 的模块说明里。`tests/psi_agent/session/test_all_hooks_example.py` 通过内核加载这个能力包，逐个检查这些钩子。
