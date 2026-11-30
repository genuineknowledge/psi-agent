# Examples: a file task, saving and calling a Method, human hand-off

> [中文](examples.md)

This page is for developers who use the `agents/desktop` capability pack in the desktop app or from the command line.

Each example lists the files it writes. Paths fall in three places:

- **workspace**: the directory the user opened. The desktop app defaults to `haitun交付` on the desktop. Written below as `<workspace>`.
- **AppData**: the process's state directory, by default `%LOCALAPPDATA%\Haitun` on Windows and `~/Library/Application Support/Haitun` on macOS. Change it with `--appdata` or `PSI_APPDATA`. Written below as `<appdata>`.
- **Capability pack**: `agents/desktop`. It is read-only; the examples never write to it.

## 1. A file task

In the desktop app, start a task and say "turn these three meeting notes into a Word document".

Files written during the turn:

| File | Where | Written by |
| --- | --- | --- |
| The `.docx` | under `<workspace>`, named by the model | the document tool |
| `<appdata>/histories/<session id>.jsonl` | AppData | the Session, turn by turn: the user row first, then tool rounds and the final answer |
| `<appdata>/todos/<session id>.json` | AppData | only when the model records steps with the todo tool |
| `<workspace>/.fusion-memory/evidence.jsonl` and `memory.sqlite3` | workspace | the `system_after_turn` hook after the turn; only plain conversation text |

A file named in the reply as `[SEND:<absolute path>]` appears as an attachment in the chat. What each turn outcome leaves on disk and in the UI is described in `src/psi_agent/session/AGENTS.md`.

## 2. Save and call a Method

**Save.** Say "use method to turn 'collect three data sources weekly, cross-check them, write a weekly report' into a reusable procedure, saved as weekly-report". After reading `skills/method/SKILL.md`, the model writes:

| File | Contents |
| --- | --- |
| `<workspace>/methods/registry/weekly-report/weekly-report.method` | The Method source. A `.g4` with the same name also works; `.method` wins when both exist |
| `<workspace>/methods/registry/weekly-report/instructions/*.md` | Instruction files the source refers to; absent when it refers to none |

`methods/registry/<slug>/` is the only place reusable Methods are saved. A one-off Method goes in `<workspace>/methods/<task-slug>/`.

**Call.** In a new task, say "run weekly-report". The model finds it with `method_manage` and calls:

```text
run_method(method_path="methods/registry/weekly-report/weekly-report.method", inputs_json="{...}")
```

Each run writes every Artifact as Markdown to `<workspace>/methods/registry/weekly-report/runs/<run id>/artifacts/`.

## 3. Human hand-off: pause and resume

When a Method has a Human Step, `run_method` stops there and returns a waiting structure:

```json
{"$method/control": {"status": "waiting_for_human", "run_id": "...",
  "request": {"request_id": "...", "step_id": "...", "question": "...", "options": ["..."]}}}
```

Files written at this point:

| File | Contents |
| --- | --- |
| `<workspace>/.psi/method/runs/<run id>.json` | The waiting state and checkpoint (finished Steps, Artifact values). Private; keep it out of version control |
| `<workspace>/.psi/method/session-runs/<run id>/` | Run directories of the sub-agent sessions |

The model asks the user the question from `request` with the `clarify` tool and ends the turn.

**Resume.** The user can come back much later, even after closing the app:

1. Open the desktop app. Every question waiting for an answer in the workspace is listed under "待您处理" ("waiting for you") in the sidebar, one per row, and survives a restart. You can also open the original task under history; the question is in its last reply.
2. Answer in the "待您处理" row, or in the task itself.
3. The model calls `run_method_resume(run_id=..., request_id=..., human_response_json=...)` and continues from the checkpoint. Finished Steps do not run again.

`run_id` and `request_id` are in the original turn's tool result, so answer in **the same task**. In a new task the model has neither ID and can only start over. An answer from "待您处理" is sent with both IDs to the session that started the run, with the answer inside an ```` ```answer ```` fence. If that session is gone, it goes only to a session running the same pack that the Gateway confirms has `run_method_resume` loaded. If there is none, the UI explains why and disables sending. No IDs need to be typed. Per-turn context sent outside the fence, such as the date and time, is not part of the answer, so resending the same answer with different context counts as the same answer.

Submitting the same answer again returns the existing result without new artifacts. A different answer to an already answered question is rejected with `already has a different response`. Anyone who can open the task can answer; there is no assignee and no check of who answered.

A Human Step inside `foreach` is not supported, because the request carries no iteration index. `run_method` fails at start, creates no run record, and nothing appears under "待您处理".

A Method without Human Steps writes nothing under `.psi/method/runs/` and cannot be resumed; it finishes within one `run_method` call.

## 4. Write your own pack: all seven hooks

[`examples/a-all-hooks/`](../examples/a-all-hooks/) is a minimal pack that implements all seven hooks the kernel looks for, each doing one observable thing. When each hook runs, how its arguments are passed and what happens on failure are in the module docstring of its `systems/system.py`. `tests/psi_agent/session/test_all_hooks_example.py` loads it through the kernel and checks each hook.
