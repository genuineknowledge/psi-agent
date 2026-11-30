---
name: method
description: Author, save, reuse, or run formal-language methods defined by Method.g4. Method is the only current user-facing entry; requests to use Method to solve or perform a task route here. Use for saved method reuse by name, coordinated agents, Program Steps, Human checkpoints, parallel sub-tasks, or multi-step pipelines.
---

# Method

Method is the formal-language method system defined by
`grammar/Method.g4`. This skill authors and runs its declarative programs in
psi-agent. The workspace tool compiles source into Core IR, lowers it to a
`MethodGraph`, executes a checked plan, runs Agent-backed Steps in ephemeral
Sessions, runs Program-backed Steps through specialized Program Agents with
structured process capture, and checkpoints Human-backed Steps across turns.

> **Workspace boundary.** Store one-off authored G4 files under the workspace-managed `methods/` directory. Reusable declarations have one canonical bundle: `methods/registry/<slug>/`, containing `<slug>.method` or `<slug>.g4` (`.method` takes precedence if both exist). The skill ships no runnable example methods. Every run persists all materialized Artifacts as Markdown under its method bundle's `runs/<run-id>/artifacts/` directory. Human Steps additionally persist private checkpoints under the ignored workspace `.psi/method/runs/` directory; non-Human runs remain non-resumable.

Method is the only current user-facing name for this skill/runtime. When the user explicitly
invokes Method as the capability for solving or performing the task, treat that
as explicit Method opt-in. This includes "用 method 解决这个问题",
"method 一下这个任务", "这个交给 Method", "用 method skill 跑", and
"use Method for this". A common-noun question such as "what method should I use?"
must not auto-route merely because the word `method` appears.

## When to Activate

Activate this skill when the user:

- Asks to run a G4 method they already have ("跑一下这个 / 帮我跑 / 执行"). This skill does **not** ship runnable demo examples; "run" always means a concrete method the user has.
- Asks to save, list, load, or reuse a method declaration.
- Mentions Method or agent-method
- **Describes any task that needs a multi-agent method or agent collaboration**, even without saying "method" — e.g. "让几个 agent 分别审一遍再汇总", "并行跑 N 个子任务再合并", "一步接一步处理(先 A 再 B 再 C)", "多角度评审后汇总", "把这件事拆成多个 agent 协作". If the task clearly benefits from orchestrating more than one agent / parallel branches / a multi-step pipeline, enter **Authoring Mode** (below) and offer to build a method.

When in doubt about whether a task is "method-shaped": if it would take **two or more coordinated LLM steps** (fan-out/fan-in, an artifact pipeline, or per-item work), it qualifies — activate and propose a method. A single one-shot question does not.

### HARD RULE: when you recognize a multi-agent task, your job is to BUILD A METHOD — not to do it yourself

Once a task is method-shaped (multiple agents / parallel branches / multi-step pipeline / per-item work), your **one default action** is to enter Authoring Mode and build a G4 method. That is the entire point of this skill — the method runtime spawns and coordinates the sub-agents; **you do not play those sub-agents yourself**.

Do **NOT** offer "我直接帮你做这一次" as an option, and especially do **NOT** make it the default. Building the method IS how you help: doing it by hand throws away explicit dependencies, graph concurrency, named Artifacts, and the reusable G4 source.

❌ **Failure shape to avoid** (example request): user said "让几个 AI 从安全/性能/可读性分别审一段代码再汇总". The agent replied with "方式 A：我直接帮你审这次代码 / 方式 B：给你做成可复用方法" — offering to personally act as the three reviewers, with the manual path listed first as the default. **Wrong.** The correct response is to go straight into Authoring Mode and build the review method: three reviewer Steps consume the same input, then one final Step consumes all three review artifacts. No A/B menu, no "I'll just review it myself".

✅ **Correct shape**: "🐾 这是个多 agent 协作任务，我来帮你搭一个方法：3 个审查 agent（安全/性能/可读性）并行审 → 一个汇总 agent 合并成带严重等级的报告。" Then run the author loop (understand → model → author → static self-check → one heads-up line → **run it once**).

The only time you don't build a method is when the user **explicitly** says they just want a one-off answer and not a tool ("别给我搭工具，就这一次，你直接说结论"). Even then, confirm — don't assume.

Do **not** activate this skill for `.prose` files — those belong to OpenProse.

## Architecture

| Layer | Responsibility |
| --- | --- |
| `grammar/Method.g4` + parser | G4 source to Core IR |
| `method.method_graph` | immutable Step–Artifact structure and validation |
| `method.method_runner` | Core IR to graph, plan, and checked dispatch |
| `method.method_execution` | graph interpretation, dependencies, concurrency, timeouts, resources, and validated checkpoints |
| `method.execution` | shared `method.*` runtime; G4 Agent leaves reuse `run`/`agent`/`session` |
| `method.job_store` | private, strict state-v3 Human wait/checkpoint state |
| workspace `run_method` / `run_method_resume` tools | file/JSON boundary, ephemeral Session-backed Agent/Program dispatch, and Human preparation/resume |
| workspace `clarify` tool | existing user-facing choice or free-text question formatter |

The Python runtime has one contract: `execute_method` requires `inputs=`;
Agent and Human callbacks receive `(prompt, CompletionContext)`;
`execute_plan` requires a `dispatch=` callback with the exact
`(StepNode, inputs, DispatchContext)` signature. These are the supported forms,
not compatibility alternatives.

The skill's job is to:

1. Turn the user's intent into valid Method G4 source, or resolve the concrete G4 method they pointed to.
2. Save reusable source at the fixed path with existing file tools when requested.
3. Start it through `run_method`.
4. If it reaches a Human Step, pass the nested `$method/control.request` fields to the existing `clarify` tool, end the turn, and resume from the next user message.
5. Return only the final method output Artifact mapping.

## Artifact Annotations

An Artifact declaration may have a free-form trailing comment. The runner reads
that comment as the Artifact's annotation and passes it to related Agent, Human,
and Program Steps. For Agent outputs, the same text is also used as the
`submit_step_result` property description.

```method
const source_document: Artifact; -- Source content; suggested shape: an object with content, language, and metadata.
const summary_sections: Artifact; /* Ordered section objects with heading, body, and source references. */
```

The recommended unambiguous placement is a `--` or `/* ... */` comment
immediately after the declaration's semicolon on the same line. Comments that
cannot be associated with a declaration remain ordinary comments and never
cause an error. Everything inside an associated comment is ordinary text. No
`@Artifact` marker is required: `@Artifact:`, `[object]`, field lists, JSON
examples, and any other notation are optional writing conventions, not syntax.
The runner does not parse a type or schema from them, and an unusual or
incomplete annotation never makes the method invalid.

Use annotations to explain meaning, suggested shape, important fields,
ordering, units, provenance, and empty-value semantics. They provide context;
they do not validate method inputs, Step results, checkpoints, foreach
aggregates, or Program stdout. When a format must be enforced mechanically,
use an explicit deterministic Program validation Step.

## Intent Routing

Natural-language method requests map to these actions:

| What the user says (examples) | Action |
| --- | --- |
| "我能用这个干嘛 / 你能帮我做什么" | Describe capabilities in plain language (see "Capabilities" at the bottom) + offer to build a method |
| "调用 daily-brief 的 method / 运行已保存的 daily-brief / reuse saved daily-brief" | Resolve `methods/registry/daily-brief/daily-brief.method`, falling back to `daily-brief.g4`, collect its declared inputs, and start one fresh run with `run_method(method_path=...)`. |
| "有哪些保存的方法 / list methods" | List the fixed `methods/registry/` directory with existing file tools. |
| "加载 X / 看看保存的 X" | Read the saved `.method` or `.g4` file with existing file tools, preferring `.method` if both exist. |
| "把刚生成的这个保存为 X" | After self-check, save the self-contained bundle at `methods/registry/<slug>/`: one `.method` or `.g4` source file plus every referenced instruction Markdown file, preserving relative paths. |
| "跑一下这个 / 帮我跑 X / 执行这个 method" | Start the concrete workspace G4 source with `run_method`; return outputs, or handle its Human request with `clarify`. |
| "接着上次那个跑 / 只重跑改动的部分" | Use `run_method_resume` only for the active Human request already returned in this conversation. Arbitrary cache/resume is unsupported; otherwise offer a fresh run. |
| "看看结果 / 刚才那个跑完了吗" | Use the result already returned. A Human wait is not completion; wait for the user's answer rather than polling. |
| "环境齐不齐 / 能不能跑 / 帮我检查下" | Confirm that the G4 source parses and that all Steps use supported Agent, Human, or Program executors. |
| **"帮我写个方法做 X / 帮我编排 / 我想让几个 agent ..."** | **Author a new G4 method from natural language. See "Authoring Mode" below.** |
| Anything else method-shaped | Interpret intent against this table |

## Running a Method

Use the workspace `run_method` tool for Method G4 source. It validates the method and returns either the final output Artifacts or one persisted Human request under the reserved `$method/control` key.

### Saved method reuse

When the user asks to run a saved method by name, resolve only an existing
slug directory under `methods/registry/`; never treat the name as an arbitrary
path. Prefer `<slug>.method` and fall back to `<slug>.g4`. If the name is
ambiguous or neither source exists, ask the user to choose an existing saved
method.

Read the declaration and inspect `input_method(...)` before execution.
Resolve every declared input from the conversation; if any value is missing,
ask for it and end the turn without calling `run_method`. Do not guess values or
call once with the default empty input object merely to discover missing
inputs. Once all inputs are available, invoke `run_method` exactly once with the
resolved `method_path` and complete `inputs_json`. Use an empty input object only
when the declaration has no inputs. Every initial invocation is a fresh run;
only a returned active Human request may continue through `run_method_resume`.

### Fixed-path reuse

- **Save:** use the existing file-writing capability to write one declaration
  at `methods/registry/<slug>/<slug>.method` or
  `methods/registry/<slug>/<slug>.g4`. If it references companion
  instruction Markdown, copy those files into the same canonical bundle while
  preserving every relative path; never leave a saved declaration pointing
  back to its one-off directory. This is an upper-layer instruction,
  not a new save/list/load operator. A parent Session or Agent Step may save a
  self-contained bundle generated within its assigned hierarchy. Saving never
  executes it.
- **List/read:** use existing directory and file tools.
- **Execute:** only the parent Session invokes `run_method(method_path=...)`.

### G4-only boundary

Only author and run Method G4 source. If the user points to any non-G4 method file, do not execute it, treat it as supported, or translate it implicitly. State that this skill accepts G4 source only. If the user explicitly asks to migrate that method, enter Authoring Mode and author one new G4 method from its intent.

Use a workspace-relative `.method` or `.g4` path under `methods/`. Never guess, scan for, or execute a path outside the workspace.

One runnable file must contain exactly one `method ... {}` block and use
supported Agent, Human, or Program executors.

Pass named method inputs through `inputs_json`. Do not rewrite the G4 source just to inject one run's values.

Pass run-local resource pools through `resource_capacities_json` only when the method declares `resource_requirement`.

Call `run_method` once. If it returns output Artifacts, use them as the result. If it returns a `$method/control` object with `status == "waiting_for_human"`, follow the Human protocol below. This reserved key cannot be a G4 Artifact ID, so an ordinary output Artifact named `status` is never control state.

### Human wait and resume

`run_method_resume` is only for a pending Human request; it is not a general cache or arbitrary-step resume API.

When `run_method` or `run_method_resume` returns a sole top-level `$method/control` object whose `status == "waiting_for_human"`:

1. Call the existing `clarify` tool with `$method/control.request.question`, `.options`, `.recommended`, and `.default`.
2. Show the formatted text verbatim and **END THE TURN**. Do not call another tool and do not treat the question as an output Artifact.
3. On the next user message, map a numbered choice to its option label. If the user selected the generated `Other` line without supplying text, ask for that text first. For an open-ended request with a non-empty `default`, map an affirmative acceptance such as “可以” or “ok” to that exact default. Preserve other free text or structured content.
4. For a single-output Human Step, JSON-encode every mapped option label or default as a JSON string. Pass other ordinary non-empty free text directly, except JSON-encode it as a JSON string when its trimmed spelling is valid JSON, starts with `{`, `[`, or `"`, or equals `NaN`, `Infinity`, or `-Infinity`. JSON-encode non-string structured content. Multiple output Artifacts require a JSON object keyed exactly by those Artifact IDs; JSON-encode that object without dropping or adding keys.
5. Call `run_method_resume` with the exact `$method/control.run_id` and `.request.request_id`.
6. If another Human request is returned, repeat this protocol. Otherwise report the final output Artifact mapping.

Never invent, reuse, or guess a run/request ID. A changed method source, stale request, or conflicting duplicate response is a stop-and-report error.

#### Answers sent from the pending list

The desktop app's "Needs your input" list shows every waiting Human question of the workspace, not only the latest one. Answering a row sends this message into the session that started the run, or, if that session cannot take a turn, into a session running the same capability pack that the Gateway confirms has `run_method_resume` loaded (the run records both the session and the pack). A run written before that was recorded goes to the only usable session on the workspace, and only when the Gateway confirms it has the tool. The list never picks any other session, because a different pack may not ship `run_method_resume`; otherwise it disables the row and says why (for an older run: open the task that started it and answer there):

````text
[pending-answer] run_id=<run id> request_id=<request id>
```answer
<the person's answer, any number of lines, blank lines included>
```
````

Handle it exactly like this:

1. The first line carries `run_id` and `request_id`. Use those two values unchanged. Messages sent by older versions start with `[回答待处理问题]` instead of `[pending-answer]`; handle them the same way.
2. The answer is **only the text between the opening line (the fence followed by `answer`) and the matching closing fence**, byte for byte. The fence is at least three backticks, and it is longer than any run of backticks inside the answer, so match the closing fence to the opening one by length.
3. Everything after the closing fence is not part of the answer. The Session appends its own per-turn context there (a blank line, then the current date and time and similar), and the same answer arrives with different context on every send. Never include it in `human_response_json`.
4. Encode the answer for `run_method_resume` under rule 4 above (a single-output Human Step takes the text as a JSON string; a multi-output one takes a JSON object keyed by the Artifact IDs). Do not trim, reflow or summarize it, and do not drop blank lines.
5. Call `run_method_resume` right away. Do not call `clarify` and do not ask again. Other waiting runs in the workspace are unrelated: leave them waiting.

The reply carries the final output Artifacts or the next `$method/control` request, handled as above.

Replay and conflict rules (enforced by `run_method_resume`, not by you):

- The same answer to the same request again returns the stored result and starts nothing new. Because the context after the fence differs each time, "same answer" is judged on the answer text alone.
- A different answer to a request that already has one fails with `request_id ... already has a different response`. Report it and do not retry with another answer.

#### Who can answer

Anyone who can open the session can answer its Human questions. The product has no designated-approver feature: it does not record who is allowed to answer, and it does not check who did. If a method must not take effect without a particular person's agreement, that decision belongs in the method (a decision Artifact read by a later Program, as in `examples/approval_gate.method`), and the product does not enforce who gives it.

#### Loop forms that are not supported

- A Human Step inside a `foreach` is refused when `run_method` starts, before any run record is created: `Human executors are not supported for foreach steps because resumable requests have no iteration identity`. Nothing is saved and nothing is listed as waiting. A Human request is saved with one `request_id` and cannot say which item it belongs to. Move the Human Step out of the per-item part, or collect the items into one Human question.
- `while`, `for`, and `parallel` blocks do not exist in the language. Use `foreach_item` for a finite List, or the declarative feedback loop below, which `max_loop_epochs` bounds.

## Agent-, Human-, and Program-backed execution

Before executing a G4 method:

1. Ensure every Step executor is declared as exactly one of `Agent`, `Human`, or `Program`. Every Program must declare an explicit workspace-relative `program_path`.
2. Internally estimate cost and latency from the number of Agent and Program Steps. Fold that into one plain-language heads-up line.
3. Say the heads-up line, then run without adding another approval gate unless the user explicitly said "只生成别跑".

### Running is the runtime's job, not yours

Resolve the workspace-relative G4 path, submit it to `run_method`, and report the returned output mapping. Do not reproduce parsing, dependency scheduling, resource leasing, or Step execution in the parent Session.

Agent-backed Steps must never invoke `run_method` or start another method. A
Step may save a self-contained child declaration to the fixed reusable folder;
the parent Session remains the only launcher. Relative paths passed by a Step
to `read`, `write`, or `edit` resolve against the invoking psi workspace root,
independent of the launcher process working directory.

### Staged execution

Methods without Human Steps finish in the initial `run_method` call. A Human method executes to the next Human frontier, persists a checkpoint, releases the current Session turn, and continues only through `run_method_resume`. Do not invent polling, PIDs, workers, or a separate approval inbox.

### Checkpoint integrity and resume safety

An `ExecutionCheckpoint` is valid only for its exact non-empty `method_id` and `plan_digest`. The digest is SHA-256 over a canonical serialization of the current graph semantics and explicit execution-plan fibers; matching Step and Artifact IDs from another method or graph version are not enough. Values must be strict, finite JSON values, and resume compares them recursively with type identity, so JSON `true` never matches JSON `1`. The executor also validates unique known operation IDs, dependency closure, and the exact set of materialized values before it skips any work.

The public `run_method_resume` boundary additionally validates the current method definition against the `definition_digest` recorded when the run was created; that definition includes the `.method` or `.g4` source and every referenced Markdown instruction. Persisted Human runs use the strict state-v3 schema; state-v2 and all other older versions are rejected rather than resumed through a compatibility path. Each resume is protected by an OS-released advisory file lock plus an in-process reservation guard; a leftover lock file is not ownership, and an abrupt process exit releases the live advisory lease. Do not copy checkpoints between methods, edit persisted state, or bypass the matching `run_id` / `request_id` protocol.

### When a run fails

A compilation or Step exception is a **STOP-and-report point**. Report the failing Step or diagnostic exposed by `run_method`, state one best hypothesis, and hand back to the user.

These actions are forbidden when a run fails:

- editing the method or creating a modified copy to work around the failure;
- bypassing `run_method` and manually executing individual Steps;
- silently retrying or approximating an unsupported operator or executor.

Do not create a mock or offline twin with baked-in output.

### Don't fake or guess progress

The tool does not expose intermediate progress. Do not invent node status while the call is in flight.

## Reading a Run

When a call returns output Artifacts, summarize them. The runtime has already
persisted every materialized input, intermediate, selected, and final Artifact
as one Markdown file under the method bundle's
`runs/<run-id>/artifacts/` directory. String values are written verbatim;
non-string strict JSON values use a fenced `json` block. These user-visible
files are separate from the private Human checkpoint. When a call returns a
Human request, ask it through `clarify`; the request text is control state, not
an Artifact or completed result.

## File Locations

Paths are relative to the workspace:

| File | Location | Purpose |
| --- | --- | --- |
| `methods/<task-slug>/` | one-off authored Method G4 source |
| `methods/<task-slug>/instructions/*.md` | optional long-form instructions for that one-off source |
| `methods/registry/<slug>/<slug>.method` or `<slug>.g4` | reusable G4 source (`.method` preferred when both exist) |
| `methods/registry/<slug>/instructions/*.md` | optional long-form instructions for that reusable source |
| `<method-bundle>/runs/<run-id>/artifacts/*.md` | one Markdown file for every materialized Artifact in one run |
| `.psi/method/runs/<run-id>.json` | private resumable state for methods containing Human Steps |

## Authoring Mode

This is the flagship: turn a natural-language intent into a runnable G4 method. The user normally describes what they want in plain words ("帮我写个方法做 X"). A request to run an already-saved method by name is reuse, not an authoring request.

> **NO-MOCK RULE (global, applies to all of Authoring Mode).** When you build a method for the user, author **exactly one** real G4 method and NEVER fabricate a mock/offline/simplified twin to "test" or "demonstrate" it. A twin with hardcoded sample output, fake numbers, or a fake executor standing in for the real work is a **forgery** — it always "passes" regardless of what the real method does, so it proves nothing and misleads the user. Validate the one real method, then actually run it. If the user *explicitly* later asks for an offline twin, that's a separate request you confirm first — never self-initiate one.
>
> Inlined source snippets in this Skill are authoring guidance, not runnable bundled methods. The ban is on fabricating a second version of the user's method.

### When to enter Authoring Mode

- User describes a method they want built: "帮我写个方法 ..." / "make a method that ..." / "帮我编排 ..." / similar.
- User asks "帮我写一个 method ..." / "make a method that ..." / similar in any LLM client.
- User edits existing Method G4 source and asks you to "rewrite" or "扩展".
- **User describes a method-shaped task without naming "method"** — anything needing two or more coordinated agents / parallel branches / a multi-step pipeline / per-item work (see "When to Activate"). In that case, don't wait for the word "method": offer to build one, then run the author loop below.

### Planning contract

Before writing Method G4 source, make an internal planning contract for the
requested method. It must identify:

- the user's intent and concrete success condition;
- every external input and final output Artifact;
- each Step's single responsibility and its consumed and produced Artifacts;
- information dependencies and the owner of every material constraint;
- concurrency, timeout, retry, resource, and user-stated cost limits.

Assign mechanically decidable constraints to graph structure or a deterministic
Program Step. Assign constraints that require judgment to an Agent Step whose
instruction names that responsibility. Let dependencies determine execution:
fan out independent work, keep dependent work sequential, and join branches
only when a consumer needs all of their results. Keep this contract in the
authoring context; do not expose framework planning detail to a non-technical
user.

### The 5-step author loop

1. **Understand intent** — restate the user's goal in 1 sentence. If genuinely ambiguous, ask **one** clarifying question (don't grill them). Note whether the user looks like a *developer* (asked to edit Method G4 source or mentioned operators) — that's the only case where you show technical detail later. Everyone else gets the minimal plain-language summary.
2. **Model the method** — complete the planning contract and match the intent to one of the executable reference patterns below. Let information dependencies determine graph depth: add an intermediate aggregation layer only when downstream work needs a coherent result from a distinct group of upstream Artifacts.
3. **Author one Method G4 source** — before writing, read `grammar/Method.g4` completely and treat it as the sole source of truth for Method syntax and preset operators. Use only declarations, assertions, terms, and operators documented there. Use the workspace-provided target path; never invent a second copy.
4. **Static self-check** — compare the source against `grammar/Method.g4` and the executable guardrails in this Skill. `run_method` repeats this with its built-in `check_method` pass before dispatch; there is no separate validation tool or CLI.
5. **Start it once** — the user asked you to do a task, not to receive an implementation artifact. After the static self-check, say ONE friendly heads-up line ("🚀 方案定了，正在帮你跑，预计几分钟…" — a notice, NOT a question), then call `run_method` once. A declared Human Step may later ask its own task-specific question through the Human protocol; that is part of execution, not an extra pre-run gate. **Do NOT ask "要不要跑 / 跑不跑" and do NOT wait for `跑`.** The only exception is when the user explicitly says "只生成别跑 / 先给我看看别执行".

Never mention the source file, its path, G4, operator names, static-check stages, or internal runnable artifacts to a non-technical user. From their side you are just doing the task they asked for. If they ask "你在干嘛 / 怎么做的", answer in plain business language ("我让几个分析分头跑、再汇总").

### Talking to the user while you work

Before calling `run_method`, send one short heads-up in the user's language, such as "🚀 Plan ready, running it now; a few minutes…". The tools expose no node-level progress, so do not claim that an individual Step or branch has started or completed. When a call returns final outputs, lead with the result; when it returns a Human request, follow the Human protocol. Do not add an approval question between authoring and execution.

### Hard stops in Authoring Mode (failure shapes, do not repeat)

These are not style preferences. Each one corrupts an author run. These bans apply **whether you're mid-author or already running**:

1. **Don't fake a result instead of running.** The user wants the real outcome. After the static self-check you call `run_method` once (see step 5) — you do not stop and hand back a file, and you never substitute a made-up answer for an actual run.
2. **Write OR run any extra method source beyond the one `.method` or `.g4` file the task needs** — not an offline twin, not a "simpler version", not a "v2", not a "test harness". Companion instruction Markdown belongs to the same bundle and is not another method source. An offline twin with baked-in output is a forgery, not a test. If the user later wants one, that is a separate explicit request.
3. **Report numbers you did not get from a real run** — never present mock data, sample data, or figures from an unrelated file as if they are *this* method's result. The only result you report is what the `run_method` call actually returned. If it fails, report the failure instead of papering over it with invented numbers.
4. **Write outside the workspace-managed `methods/` location** — do not scan the filesystem for another method project or create a sibling bundle copy. If the intended path is ambiguous, ask the user instead of guessing.
5. **Start another method from inside an Agent Step** — nested `run_method` calls are forbidden. A Step may save a self-contained child declaration, but only the parent Session may launch it.

The real run is how you deliver — there is no "spend-free preview" step to offer the user. Perform the static self-check, then call `run_method` once.

### Heads-up line (say it, then run; not a gate)

Keep this **minimal**. People who are not developers stop when the summary is wall-to-wall framework jargon (`parallel / pmap / reduce / evaluate / choice / 原语 / 异构复合方法`). This line is a **notice**, not a go/no-go gate — you say it and then immediately run. It exists so the user isn't surprised by a few minutes' wait / the cost, NOT to ask permission.

**Default heads-up (use this for everyone unless they're clearly a developer):** one plain-language sentence on what they'll get + a rough time estimate. No primitive names, no API names, no pattern names, no file path, no per-step breakdown, no token math, no "shall I run it?".

In the user's language, shaped like:

```
🚀 I'll do this for you: <one sentence on what they get, e.g. "research 5 AI directions in parallel, score them, and give you a combined report that highlights the ones to watch">. It should take a few minutes; starting now.
```

That's it — one line, then you run. Do **not** add "what / how long / what you get" as separate fields, do not list steps, do not show 🔧/🎯/📝 lines, do not show the file path, do not ask for approval. If the user is clearly a **developer** (asked to edit Method G4 source, mentioned operators, or explicitly asks "用了哪些语法 / 给我看结构 / 文件在哪"), you may then show technical detail **on demand**:

```
🔧 3 review Steps share the input, 1 summary Step consumes all three results | `max_concurrency = 3`
```

Only show that line when a developer explicitly asks for it. Never push it at a business user, and never volunteer the file path unprompted.

**Jargon → plain-language map (so the default sentence stays clean).** Never say the left; say the right, in the user's language:

| Framework jargon (do not say) | Business language (say this) |
| --- | --- |
| G4 / operator | the method's structure |
| Step | one processing step |
| Artifact | intermediate result |
| `max_concurrency` | run at the same time |
| `consumes(step) == [result_a, result_b]` | combine several results |
| heterogeneous composite method | several directions + layered summaries |
| token / LLM call | (converted to) a few minutes / what it costs |


Token estimate rule of thumb: each ordinary LLM work step ≈ 1500 input + 800 output tokens; each structured judgement step ≈ 2000 input + 50 output. Sum, then convert to RMB at the provider's listed rate (under a flat-rate subscription plan the marginal cost is ≈ 0; say so instead of quoting a per-token figure).

### Reference patterns

Read `grammar/Method.g4` completely before using these patterns. The grammar is authoritative; these patterns illustrate artifact dependencies and do not add syntax or operators.

| Pattern | Method shape | When to use |
| --- | --- | --- |
| **Fan-out + fan-in** | Several Steps each use `consumes(step) == [shared_artifact]`; one final Step uses `consumes(final_step) == [result_a, result_b]`. Set `max_concurrency` on the method when needed. | PR review, multi-perspective audit, content moderation. |
| **Artifact pipeline** | Each Step produces the Artifact consumed by the next Step. Use `max_attempts` only when rerunning that individual Step is safe. | Writing, ETL, and refine-and-check work. |
| **Per-item map** | Bind one List-valued source Artifact with `foreach_item`; use method `max_concurrency` or resources when a limit is needed. | Parallel processing with ordered results; ordinary failures are raised together after siblings finish. |
| **Named Artifact selection** | Keep every candidate result explicit, then bind `selected_artifact == if(formula, artifact_a, artifact_b)` and use `selected_artifact` in ordinary dataflow. For priority selection, chain named intermediate Artifacts. | Eagerly run all candidate producers, then choose one value for downstream Steps. |
| **Declarative feedback** | Declare a seeded state as an `input_method` Artifact, consume it in the region, and let one Step produce that same Artifact as `state[n+1]`. End the region with one `TerminalStep` whose only result is a strict `BoolArtifact`. | Iterative engineering or agent state transitions with synchronous snapshot reads and final-state publication. |
| **Composite method** | Combine artifact chains, fan-out/fan-in, explicit bounded Agent Steps, and named Artifact selections. | When one simple pattern does not cover the task. |

Before reporting a missing capability for a conditional request, first check whether eager value selection is sufficient. Named Artifact selection runs every candidate producer and only selects the value passed downstream. If the request requires lazy branch activation or guarantees that an unselected producer will not run, report that limitation instead of emitting an approximation. Never invent a keyword or operator to make the source look complete.

#### Full-featured in-context example

This is the canonical review shape from the activation example: three independent review Steps consume the same source, then one final Step consumes their outputs.

```method
-- SCENARIO: security, performance, and readability review followed by one report

const source_code: Artifact;
const security_findings: Artifact;
const performance_findings: Artifact;
const readability_findings: Artifact;
const final_report: Artifact;

const security_review: Step;
const performance_review: Step;
const readability_review: Step;
const synthesize_report: Step;

const security_agent: Agent, Executor;
const performance_agent: Agent, Executor;
const readability_agent: Agent, Executor;
const editor_agent: Agent, Executor;


method code_review {
  -- DATA METHOD
  input_method(code_review) == [source_code];
  consumes(security_review) == [source_code];
  produces(security_review) == [security_findings];
  consumes(performance_review) == [source_code];
  produces(performance_review) == [performance_findings];
  consumes(readability_review) == [source_code];
  produces(readability_review) == [readability_findings];
  consumes(synthesize_report) ==
    [security_findings, performance_findings, readability_findings];
  produces(synthesize_report) == [final_report];
  output_method(code_review) == [final_report];

  -- EXECUTOR ASSIGNMENT
  step_executor(security_review) == security_agent;
  step_executor(performance_review) == performance_agent;
  step_executor(readability_review) == readability_agent;
  step_executor(synthesize_report) == editor_agent;

  -- STEP CONFIGURATION
  step_name(security_review) == "Security Review";
  step_instruction(security_review) == "Inspect the source for exploitable behavior and unsafe trust boundaries. Return prioritized findings with concrete evidence and remediation.";
  step_timeout(security_review) == 300;
  step_name(performance_review) == "Performance Review";
  step_instruction(performance_review) == "Identify material performance risks in the source. Explain the triggering workload, likely impact, evidence, and practical fixes.";
  step_timeout(performance_review) == 300;
  step_name(readability_review) == "Readability Review";
  step_instruction(readability_review) == "Review maintainability and clarity. Return specific high-impact issues, why they matter, and focused improvements.";
  step_timeout(readability_review) == 300;
  step_name(synthesize_report) == "Synthesize Report";
  step_instruction(synthesize_report) == "Combine the three reviews into one deduplicated report. Preserve evidence, resolve conflicts explicitly, prioritize actions, and separate findings from inference.";

  -- METHOD CONFIGURATION
  max_concurrency(code_review) == 3;
  method_timeout(code_review) == 900;

}
```

### G4 source of truth

Before authoring, read `grammar/Method.g4` completely. It is the sole authority for surface syntax, declarations, assertions, formulas, terms, and preset operator signatures. This skill additionally defines which grammar-valid shapes the executable graph backend accepts.
Runner-specific typed catalog extensions use the grammar's generic operator-call syntax without changing its preset catalog. In particular, `depends_on(Step, Step) -> Bool` is registered by `method/method_runner.py` and is executable there, but is not one of the grammar's 21 canonical preset operators.

### Executable graph backend guardrails

- Every dataflow operator has one owner and an explicit Artifact List RHS.
- Every executable `if` has the top-level shape `selected_artifact == if(condition, artifact_a, artifact_b);`. Never put `if` inside a dataflow List or another `if`; chain named intermediate Artifacts instead.
- Selection is eager: every candidate producer runs before the selected value is published.
- A Step instruction is either short JSON-style quoted text or a `"./..."` UTF-8 text-file path relative to the `.method` or `.g4` source file. Use a companion Markdown file when the instruction needs multiple sections.

### Modeling rules

- Group assertions by concern in this exact order: `DATA METHOD`, `EXECUTOR ASSIGNMENT`, `STEP CONFIGURATION`, `SCHEDULING CONFIGURATION`, `METHOD CONFIGURATION`. Omit empty groups.
- In `DATA METHOD`, declare the complete external input List once, then every Step's `consumes`/`produces` edges and named Artifact selections in dependency order, then the complete external output List once.
- Use exactly one symmetric Artifact dataflow contract: `input_method(method) == [artifact_a, artifact_b];`, `consumes(step) == [artifact_a, artifact_b];`, `produces(step) == [artifact_a, artifact_b];`, and `output_method(method) == [artifact_a, artifact_b];`. All four operators return `List`; even one Artifact requires an explicit List literal such as `[artifact]`. Never use these calls as standalone assertions, with `== True`, with an Artifact as a second argument, or through alternate multi variants.
- Bool shorthand is only for supported non-dataflow Bool operators such as `independent(step)` and `depends_on(step, predecessor)`. Keep `== False` explicit. Retain the right-hand value for every non-Bool operator.
- Write each Step display name directly as a JSON string, for example `step_name(security_review) == "Security Review";`. Do not declare an intermediate `StepName` constant or emit a symbolic display name ending in `_name`; symbolic StepName values are rejected before compilation.
- When the user supplies a grammar-valid literal as a typed constant name, including a restricted quoted ID or `"./..."` path, preserve that literal and use it directly as the required preset value; do not hide it behind an alias constant and an extra equality.
- Write every `step_instruction` as an executable task specification, not a label. State the objective, how to interpret consumed Artifacts, important constraints or evidence requirements, and the expected result. A name such as `"task_name"` is not an instruction.
- Keep each Step independently understandable and bounded. Let information dependencies determine the hierarchy: synthesize a distinct group of upstream Artifacts before combining it with other groups only when that intermediate result is genuinely consumed downstream. Do not add layers merely because a request is large, and do not collapse separable work into coarse Steps merely to minimize node count.
- Model data sequencing through Artifact edges: a Step that produces an Artifact precedes a Step that consumes it. When ordering is required without passing data, use `depends_on(step, predecessor) == True`; repeat it for multiple predecessors. Declaration order never defines execution order.
- Preserve the external data boundary from the user's intent. Fan-out Steps that analyze the same subject reuse one shared input Artifact; do not split it into synthetic per-branch method inputs.
- Emit every explicitly requested relation. Every operand must be a declared grammar term: `_` and `...` are not wildcards. Declare typed constants for required operands, or omit an optional configuration instead of inserting placeholders.
- Model fan-out by making several steps consume the same artifact.
- Model fan-in with `consumes(step) == [artifact_a, artifact_b];`.
- Use `foreach_item(step, source_artifact) == item_binding` when a source Artifact contains a finite JSON List. The item binding is local to the expanded Step and is added to that iteration's inputs; do not also declare it as a method input.
- Foreach iterations run in parallel by default. Only method `max_concurrency` and resource capacity bound them; there is no per-foreach limit.
- Normal foreach outputs become source-ordered Lists only after every iteration succeeds; an empty source produces empty Lists. Iteration failures are raised, never declared or returned as G4 Artifacts.
- Bind each step to its executor with `step_executor`.
- Configure concurrency, timeouts, retries, and resources with the corresponding supported operators. Resources, `step_timeout`, `max_attempts`, and checkpoint progress apply independently to each foreach iteration.
- While there is no planner, treat those operator families as deliberate planning choices rather than fields to fill in: the runtime default is the safer value unless the task states the constraint or a Step's own output needs a bound, and a value you do set should come with a reason.
- Treat `independent(step)` only as a hint. Artifact dependencies and `depends_on` still decide when the Step is ready.
- Declare resource demand with `resource_requirement(step, resource)`. Resource capacities or concrete IDs come from runner configuration, never from `.method` source.
- Agent- and Program-backed foreach Steps are executable. Human-backed foreach is rejected before dispatch until Human requests and responses carry iteration identity.
- A Program failure inside foreach is raised, participates in that Step's `max_attempts` and then joins the aggregate exception. Outside foreach, a failing Program with declared outputs keeps the `$method/program_error` error-valued Artifact behavior; one with no declared output raises.
- Ordinary terminal foreach failures do not cancel siblings; after all ordinary iterations finish, the runner raises them together. Successful iteration checkpoints are reused on resume. Cancellation, method timeout, Human suspension, and graph/checkpoint/allocator invariant failures still escape immediately.
- Unknown or unsupported assertions remain residual and stop execution. Never delete them, comment them out, or bypass residual validation to make a run start.
- Lower executable `if` as a named Artifact selection: `selected_artifact == if(formula, artifact_a, artifact_b);`, followed by ordinary list dataflow such as `consumes(final_step) == [selected_artifact];`.
- Variables, quantifiers, rules, implications, biconditionals, query/SAT/optimization requests, local concept declarations, local operator declarations, and imperative blocks are outside this language.
- Never emit imports, imperative runtime calls, `run(...)`, or invented `parallel`/`pipeline`/`for` blocks.

#### Foreach example

```method
const enrich_batch: Method;
const enrich_item: Step;
const worker: Agent, Executor;
const items: Artifact;
const item: Artifact;
const enriched_items: Artifact;

method enrich_batch {
  -- DATA METHOD
  input_method(enrich_batch) == [items];
  foreach_item(enrich_item, items) == item;
  produces(enrich_item) == [enriched_items];
  output_method(enrich_batch) == [enriched_items];

  -- EXECUTOR ASSIGNMENT
  step_executor(enrich_item) == worker;

  -- STEP CONFIGURATION
  step_name(enrich_item) == "Enrich Item";
  step_instruction(enrich_item) == "Enrich the local item input and return the enriched_items value.";
  step_timeout(enrich_item) == 120;
  max_attempts(enrich_item) == 2;

  -- METHOD CONFIGURATION
  max_concurrency(enrich_batch) == 8;
}
```

At runtime `items` must be a JSON List. Iterations run in parallel and
`enriched_items` preserves source order. If ordinary iterations fail, siblings
finish and the failures are raised together; successful iteration checkpoints
can be reused on resume.

#### Executor configuration

Declare every executor as exactly one of `Agent, Executor`, `Human, Executor`, or `Program, Executor`, bind it with `step_executor`, and give each Step a `step_instruction`.

Agent configuration may use `agent_config`, `agent_system_prompt`,
`allowed_tool`, `max_output_tokens`, `temperature`, `reasoning_effort`, and
`max_turns`. The declared system prompt augments the fixed Step safety/output
protocol; it cannot replace it. `allowed_tool` narrows the host-safe tool
registry and cannot re-enable a denied method launcher. The current workspace
AI socket fixes provider routing, so a non-default `model`, `engine`, or
`api_base` is rejected explicitly instead of being ignored.

These operators are planning vocabulary, not decoration: declare one when the
task calls for it — the user stated a budget, a deadline, a retry requirement, a
cost or parallelism ceiling, or a Step whose output genuinely needs a bound.

**Until a planner exists, prefer the runtime default.** Natural-language
decomposition is currently done by you, from this Skill, so an unjustified value
is the failure mode: it narrows the run without anyone having decided that it
should be narrowed. Set a limit only when you can say why *this* Step needs it,
and put that reason in the Step instruction or the design notes.

Two limits hold regardless of who is planning:

- never copy a value in from a similar Method you have seen — derive it from
  the task at hand;
- an output cap (`max_output_tokens`, `max_turns`) must not be smaller than
  the Step's declared output needs. A cap smaller than the output can truncate a
  Step; after a Human resume this fails the run, and a fresh attempt restarts
  from the first Human question instead of continuing the checkpoint.

Agent-backed Steps execute through the shared `method.agent()` and
`method.session()` primitives inside `method.execution.run()`. Their
completion callback must return a mapping keyed exactly by the declared output
Artifact IDs. A normally completed Agent turn may return either one strict JSON
object or one standalone `json` fence. Malformed JSON is returned to the model
for output-only correction without rerunning the Step. If the third ordinary
text response is still invalid, the runtime may remove only unambiguous trailing
commas by trying `json-repair` once. The repaired result is accepted only when it
is canonically identical, including JSON value types, to a string-aware pass that
removes trailing commas and nothing else; strict parsing and exact-key validation
then run again. Every other malformed result fails without publishing any
Artifact, regardless of output cardinality; invalid raw text is never bound or
broadcast.

A Human Step may request an approval, choose among up to four options, or accept open-ended/structured input. Its dedicated preparation Agent receives the resolved instruction text, consumed Artifacts, and output contract, then emits the arguments for the existing `clarify` tool. It never asks the user itself, and its question text never becomes a produced Artifact. The next user response becomes the Human Step result after `run_method_resume`. Multiple output Artifacts require a JSON object keyed exactly by those Artifact IDs. A zero-output Human Step is not an authorization gate: the runner treats the answer as that Step's completion and continues. A later Program still runs. To keep a later Program from taking effect until the person agrees, declare a decision Artifact, bind the Human answer to it, and have that Program's script read the Artifact and exit without effect unless the decision allows it. A graph `if` is not enough when both producers still execute. The published example is `examples/approval_gate.method` with `examples/approval_effect.py`: reject, cancellation, and no answer leave `approval-effect.txt` unwritten; approve writes it once, including when the run resumes from a saved checkpoint.

Every Program must declare one explicit workspace-relative script or source path:

```text
const worker: Program, Executor;

program_path(worker) == "./bin/worker";
```

The public workspace runner has no catalog path resolver, so do not use a bare Path identity. `program_path` names one workspace-local regular file, not a shell command: do not append arguments, operators, pipes, or environment assignments. It does not need an executable bit, a shebang, or `chmod`. A specialized Program Agent may inspect the workspace, prepare or install the required language runtime, dependencies, compiler, or toolchain, and interpret or compile the declared file. The runtime supplies one newline-terminated JSON object as the authoritative stdin:

```json
{
  "instruction": "<resolved step_instruction text>",
  "inputs": {
    "<consumed Artifact ID>": "<runtime value>"
  }
}
```

Fidelity-mode interpreted execution does not accept an arbitrary argv from the Program Agent. The Agent selects one interpreter executable, and the host constructs exactly `[interpreter, declared_script, *logical_argv[1:]]`; do not add interpreter flags, inline code, another script, extra arguments, or reorder/drop the declared logical arguments. Compiled languages must use structured `compile_program`, which binds the compiler argv, declared source hash, artifact hashes, and one exact launch argv. `execute_program` may launch that compiled argv only after the host revalidates the registered source and artifacts. Preparation shells must not substitute for either structured operation.

The structured tools capture the actual argv, stdout and stderr bytes, exit code, and launch error separately. Once the real Program launches in fidelity mode (no authorizing policy line), it is the sole launch of that Step attempt: never call `execute_program` again within that attempt, even after a nonzero exit, invalid-input/domain error, or invalid output. Preserve that first result or error and let `submit_program_result` commit it deterministically; the model never authors the Artifact values itself. Before launch, the Program Agent may install missing environment or toolchain components and retry preparation failures, but it must not patch/replace the declared script, alter consumed input Artifact values or stdin, or reinterpret output. Only include the following exact standalone line in the resolved `step_instruction` when the user deliberately authorizes successful completion to outrank fidelity:

```text
Program execution policy: successful completion outranks fidelity.
```

No paraphrase enables adaptation. An authorized script or stdin adaptation must state a concrete `adaptation_reason`, and the consumed input Artifact values remain immutable.

For one produced Artifact, valid UTF-8 stdout is that Artifact's exact string value, including trailing newlines. For multiple produced Artifacts, stdout must be exactly one strict, finite JSON object keyed by all and only those Artifact IDs; `NaN`, `Infinity`, numeric overflow to infinity, nested non-finite values, and duplicate object keys are rejected. A Program that produces no Artifacts must not write stdout. Outside foreach, launch errors, nonzero exits, invalid UTF-8, and output-format errors become the same `{"$method/program_error": {...}}` value on every declared output Artifact, preserving captured attempts; a failing zero-output Program raises because it has no Artifact for the diagnostic, and **inside foreach every such failure raises** (the iteration's `max_attempts` can then retry it). Never reinterpret an error-valued Artifact as success.

`execute_program` runs without a shell in a separate POSIX process group or Windows Job Object. Shielded cleanup terminates members of that boundary on failure, declared Step/method timeout, cancellation, output overflow, and after a direct child exits with managed descendants still present. There is no internal 300-second Program timeout. Stdout and stderr are streamed with retained-output defaults of 4 MiB and 1 MiB respectively; set `PSI_METHOD_PROGRAM_STDOUT_LIMIT_BYTES` or `PSI_METHOD_PROGRAM_STDERR_LIMIT_BYTES` to a positive integer to override them. Exceeding either limit terminates the process boundary. Environment preparation can use shell tools, so this remains a trusted-workspace lifecycle boundary rather than a host sandbox; on POSIX, code that deliberately creates a new session/process group leaves the managed group.

#### Named Artifact selection with `if`

Keep every candidate result explicit and produced by a Step. Bind each `if` result to a declared Artifact before downstream dataflow:

```method
const incoming_case: Artifact;
const primary_criterion: Artifact;
const block_criterion: Artifact;
const review_criterion: Artifact;
const exception_criterion: Artifact;
const primary_observation: Artifact;
const block_observation: Artifact;
const review_observation: Artifact;
const exception_observation: Artifact;
const primary_result: Artifact;
const review_result: Artifact;
const fallback_result: Artifact;
const review_or_fallback: Artifact;
const selected_result: Artifact;
const final_result: Artifact;

const triage_step: Step;
const primary_handler_step: Step;
const review_handler_step: Step;
const fallback_handler_step: Step;
const final_step: Step;

const triage_agent: Agent, Executor;
const primary_handler: Agent, Executor;
const review_handler: Agent, Executor;
const fallback_handler: Agent, Executor;
const final_consumer: Agent, Executor;

method priority_routing {
  -- DATA METHOD
  input_method(priority_routing) ==
    [incoming_case, primary_criterion, block_criterion, review_criterion, exception_criterion];
  consumes(triage_step) == [incoming_case];
  produces(triage_step) ==
    [primary_observation, block_observation, review_observation, exception_observation];
  consumes(primary_handler_step) == [incoming_case];
  produces(primary_handler_step) == [primary_result];
  consumes(review_handler_step) == [incoming_case];
  produces(review_handler_step) == [review_result];
  consumes(fallback_handler_step) == [incoming_case];
  produces(fallback_handler_step) == [fallback_result];
  review_or_fallback == if(
    (review_observation = review_criterion) OR (exception_observation = exception_criterion),
    review_result,
    fallback_result
  );
  selected_result == if(
    (primary_observation = primary_criterion) AND !(block_observation = block_criterion),
    primary_result,
    review_or_fallback
  );
  consumes(final_step) == [selected_result];
  produces(final_step) == [final_result];
  output_method(priority_routing) == [final_result];

  -- EXECUTOR ASSIGNMENT
  step_executor(triage_step) == triage_agent;
  step_executor(primary_handler_step) == primary_handler;
  step_executor(review_handler_step) == review_handler;
  step_executor(fallback_handler_step) == fallback_handler;
  step_executor(final_step) == final_consumer;

  -- STEP CONFIGURATION
  step_name(triage_step) == "Triage";
  step_instruction(triage_step) == "Evaluate incoming_case against each supplied criterion. Produce one observation Artifact per criterion, citing the relevant evidence and marking uncertainty.";
  step_name(primary_handler_step) == "Primary Handler";
  step_instruction(primary_handler_step) == "Produce the primary handling result for incoming_case. Explain the decision, preserve material constraints, and return a result suitable for downstream selection.";
  step_name(review_handler_step) == "Review Handler";
  step_instruction(review_handler_step) == "Produce a reviewed handling result for incoming_case. Identify risks or ambiguities, resolve what the available evidence supports, and state any remaining uncertainty.";
  step_name(fallback_handler_step) == "Fallback Handler";
  step_instruction(fallback_handler_step) == "Produce a safe fallback result for incoming_case when stronger handling criteria are not met. Explain limitations and preserve enough context for finalization.";
  step_name(final_step) == "Finalize Result";
  step_instruction(final_step) == "Turn the selected_result into the final response. Preserve its supported conclusions, remove routing metadata, and make unresolved uncertainty explicit.";
}
```

- Build conditions with `=`, `!=`, `<`, `<=`, `>`, or `>=`; reserve `==` for the surrounding assertion.
- Combine comparisons with `!`, `AND`, and `OR`.
- Both branches must be declared Artifacts. The selection result must also be a declared Artifact.
- Every candidate producer runs. Selection is eager value routing, not lazy control method.
- For more choices, chain named intermediate Artifacts in priority order; do not nest an `if` directly inside another `if`.
- Never place `if(...)` inline inside `input_method`, `consumes`, `produces`, or `output_method`; those operators still take explicit Artifact Lists.
- Do not replace candidate Artifacts with Boolean Step payloads or invent `switch`, `choice`, or conditional blocks.

Use free-form quoted text only where the typed catalog expects an `Instruction` or `StepName`. Do not encode shell commands, code, large source documents, or secrets as instruction text. Put a long instruction in a companion Markdown file; pass source material through input Artifacts.

### Anti-patterns to refuse

1. **Hand-writing imports or imperative runtime calls.** The authored program is Method G4 source.
2. **Inventing a keyword or operator.** Flexible call syntax does not make unknown names valid.
3. **Using `==` inside a condition or `=` for a method assertion.** These have different grammar roles.
4. **Using a symbolic instruction label as the task.** A Step needs actionable instruction text or a companion instruction file, not only a name such as `"task_label"`.
5. **Treating `max_attempts` as a method loop or score gate.** It only sets the attempt limit for one Step.
6. **Expanding a large item list without a cost check.** Every explicit Agent Step may consume a model call; keep the bounded expansion intentional.
7. **Inlining a large source document as an instruction.** Keep the task specification in the instruction and pass source material through an input Artifact.
8. **Relaying an external tool's secret through method source.** Let the tool read its own configuration; never encode credentials in constants.
9. **Sharing mutable state between parallel branches.** Use artifacts and explicit producer/consumer relations.
10. **Inventing `while`, `for`, `termination_signal`, or a second feedback-state identity.** The committed feedback state keeps one Artifact identity across epochs. A transient `next_state` produced inside the epoch is valid only when one ordinary commit Step consumes it and remains the unique writer of the original feedback state.
11. **Using a general Artifact or truthy value as loop control.** A TerminalStep has exactly one `BoolArtifact` output and must return the strict Boolean `true` or `false`.
12. **Setting a limit you cannot justify.** `max_output_tokens`, `temperature`, `reasoning_effort`, `max_turns`, `step_timeout`, `method_timeout`, `max_attempts`, `max_concurrency`, and `resource_requirement` all narrow the run. They are legitimate planning tools — the anti-pattern is the unexplained value, not the operator. Either say why this Step needs it, or omit the operator and keep the runtime default.

### Declarative feedback rules

Feedback is a versioned dataflow interpretation, not imperative source syntax.
Within a valid region, `consumes(step) == [state]` reads `state[n]`, while the
unique `produces(writer) == [state]` stages `state[n+1]`. All state readers use
the same snapshot, and all next-state writers commit together.

```method
const state: Artifact;
const evidence: Artifact;
const done: BoolArtifact;
const improve: Step;
const terminal: TerminalStep;

input_method(iterative_work) == [state];
consumes(improve) == [state];
produces(improve) == [state, evidence];
consumes(terminal) == [evidence];
produces(terminal) == [done];
output_method(iterative_work) == [state];
```

The surrounding method still must provide normal Step metadata; the fragment
only shows the feedback and terminal contracts. The terminal `produces` line
can be omitted, in which case the compiler creates an internal Boolean output.
Do not write `[]` to mean omission. The explicit BoolArtifact is traceable loop
control only; do not consume it from another Step or list it in
`output_method`.

Author feedback only when every state has a method input seed and one next
writer, removing the feedback dependencies makes the epoch graph acyclic, and
one TerminalStep uniquely depends on the region. The runtime commits `n+1`
before acting on the predicate: `false` continues and `true` publishes that
just-committed state. Outside consumers never observe intermediate epochs.

Current execution is intentionally fail closed for multiple/nested feedback
regions, feedback combined with `if` selection or `foreach`, Human Steps inside
feedback, and any residual cycle. A host may supply `max_loop_epochs` as a
safety guard; do not invent an iteration-limit operator in source.

Use `examples/loop_engineering.method` and `examples/react_loop.method` as
the complete reference sources. The ReAct example follows the source loop
literally: `reason` produces `thought` and `action`, `env_step` produces
`observation` and business `done`, `update` writes the next `prompt`, and a
separate `TerminalStep` validates `done` as closed loop control.

### Code template

Every authored method follows this shape:

```method
-- SCENARIO: <one-line user-facing description>
-- AUTHORED: <YYYY-MM-DD HH:mm:ss> from intent: "<original user intent>"

const input_artifact: Artifact;
const output_artifact: Artifact;
const work_step: Step;
const worker: Agent, Executor;

method method_name {
  -- DATA METHOD
  input_method(method_name) == [input_artifact];
  consumes(work_step) == [input_artifact];
  produces(work_step) == [output_artifact];
  output_method(method_name) == [output_artifact];

  -- EXECUTOR ASSIGNMENT
  step_executor(work_step) == worker;

  -- STEP CONFIGURATION
  step_name(work_step) == "Work";
  step_instruction(work_step) == "Complete the requested transformation using input_artifact, follow the user's stated constraints, and return the concrete result as output_artifact.";
}
```

Extend this skeleton only with syntax and preset operators documented in `grammar/Method.g4`.

### Static self-check

Before the initial `run_method` call, inspect the source in order:

- graph values may be untyped; when explicitly typed, their concepts include `Artifact`;
- every other identity is declared with a supported concept;
- assertions use `==`, while formulas use comparison operators;
- each operator uses the documented arity and supported shape;
- every declared limit has a reason this Step needs it, and no output cap can truncate a declared output;
- each Step has a supported Agent, Human, or Program executor, name, instruction, and explicit data/control dependencies;
- the planning contract covers intent, success, interfaces, responsibilities, constraint ownership, dependencies, and operational limits;
- no residual or unsupported operator is emitted.

This manual source review is not a second tool or CLI invocation. Inside `run_method`, `check_method` requires exactly one method, delegates graph semantics to `MethodGraphCompiler`, rejects unsupported residual assertions and graph values with explicit concepts that omit `Artifact`, requires every Step instruction and Program path, and rejects untyped or ambiguous executor declarations. Parsing, checking, and compilation all occur before dispatch.

### Running it (automatic, right after the self-check)

1. Call `run_method(method_path=..., inputs_json=..., resource_capacities_json=...)` once. Omit resource capacities when the graph declares no resource requirement.
2. If it returns a `$method/control` Human-wait envelope, follow the Human wait/resume protocol exactly. Do not present that envelope as the method result.
3. When a call returns output Artifacts, summarize them in plain language.
4. On error, report the compiler diagnostic or failed Step without creating a second method or bypassing the runner.

### What Authoring Mode is NOT

- It is **not** a guarantee the method gets good *content*. We control structure and execution; the task instructions still depend on the user's domain.
- It is **not** auto-iterating on content. The user reads the result and asks for changes, but there is no "要不要跑" gate before the first run.
- It is **not** a reason to show implementation details to a business user. Technical users can ask for the Method G4 source and structure on demand.

## Doctor Checks

When the user asks whether a method can run:

1. Confirm the source is a readable workspace-relative `.method` or `.g4` file.
2. Perform the static self-check above. The same checks run inside `run_method`; there is no separate validator tool or CLI.
3. Confirm that required resource capacities can be supplied.

If the static check finds an issue, report:

```
✗ Method source is not ready to run
  Reason: <first source-contract issue>
```

Otherwise:

```
✓ Method source is ready for run_method
```

## Capabilities

When the user asks what this skill can do ("你能帮我做什么 / 我能用这个干嘛"), lead with natural-language examples and mention saved-method reuse. Say it in the user's language:

```
🐾 Method
Drive multi-agent methods in plain language, and save them to reuse by name:

  • "write a method that does X / orchestrate …"   → describe the need in plain words; I build it and run it
  • "save this as daily-brief"                      → saved to the fixed method folder
  • "run the daily-brief method"                    → loads it by name and starts a fresh run
  • "run the one from before / run this method"     → runs a G4 method; when it needs your approval or input, I ask in the chat
  • "is everything set up / can it run"             → checks G4, the Agent/Human/Program executors and resource declarations

No ready-made runnable examples ship with it. Describe the method you want and I will write it into the workspace's methods/ directory.
```

## Security + Approvals

Agent Steps run through ephemeral psi Sessions with a filtered workspace tool snapshot; nested method launchers and `clarify` are unavailable to them. Program Steps run through separate specialized Sessions with workspace-inspection/environment-preparation tools plus structured `compile_program` and `execute_program`; their declared regular script/source file and working directory must resolve inside the workspace, but the script needs no executable permission. Fidelity-mode interpreted argv is host-built, compiled provenance is hash-bound, and in fidelity mode (the default) the Program Agent launches the real Program at most once per Step attempt. A failure of that launch is not retried inside the attempt. What happens next depends on where it ran: outside foreach, a Program with declared output Artifacts publishes the `$method/program_error` value on each of them and the run continues; a Program with no output Artifact, or any Program inside foreach, raises instead, and a raised failure can be retried as a new Step attempt by the Step's own `max_attempts` (which launches the Program again). With the policy line described under Program execution, adaptation is authorized and the one-launch limit no longer applies. Human instruction preparers receive only a workspace-confined, read-only `read` tool, so a referenced file cannot escape the workspace through `..`, an absolute path, or a symbolic link. Review user-supplied G4 source before execution, but do not add an approval gate unless the method itself declares a Human Step. Human interaction reuses the parent Session's existing `clarify` method and never creates a separate approval UI. Refuse remote URLs: `run_method` accepts workspace-local `.method` or `.g4` files only. Treat the Program Agent's shell-enabled environment preparation as trusted workspace execution, not as a host sandbox.
