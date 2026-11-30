---
name: spike
description: "Run a time-boxed, throwaway experiment to answer ONE concrete technical unknown before real development. Triggers include \"技术预研\" / technical pre-research, \"摸底\" / scoping out, \"验证可行性\" / feasibility check, \"选型对比\" / comparing options, \"第三方 API 或库能不能做到 X\" / can a third-party API or library do X, \"性能够不够\" / is performance good enough. Use when there's a real technical risk to de-risk first, NOT when the requirement is already clear (then just build it) or a doc lookup would answer it. The output is the CONCLUSION; the code is disposable and never ships. Isolate work in spikes/<topic>/, try libraries in a throwaway env (uv run --with) without touching pyproject, no tests, no quality bar. Pure markdown, no new deps; runs on existing bash/read/write/edit/find_files."
category: coding
---

# Spike (throwaway technical pre-research)

Use this skill **before real development** to run a **time-boxed, throwaway experiment** that answers **one** concrete technical unknown:
"Can this library/API/approach do X?" "Is performance good enough?" "Which of these two options is feasible?"

Core mindset: **the code is garbage; the conclusion is the output.** When the spike ends, you take away "does it work + why + recommendation"
and discard the code. A spike is the opposite of a real implementation. Real development aims for quality, writes tests and merges to main.
A spike **writes no tests, does no error handling and has no quality bar**. Stop as soon as it answers the question.

There is no dedicated tool, and you **install no repository dependencies**. Use only the existing `bash` / `read` / `write` / `edit` /
`find_files` / `search_content`. To try a third-party library, use a **throwaway isolated environment** (see Step 2) and leave `pyproject.toml` alone.

## Iron rules (highest priority)

- **One clear question + a decidable criterion.** Before starting, write one sentence stating what you will answer and "what counts as success / failure".
  If the question is too broad ("try this framework"), narrow it to something decidable ("can it read field X in under 20 lines").
- **Time box.** Set a limit (use the user's if given, otherwise default to 30–60 min). **When time is up, stop and decide.**
  No endless "just one more tweak". Running out of time is itself a conclusion (this path is harder than expected).
- **Isolate; never pollute production.** Put all spike code in `spikes/<topic>/`. Change no production source, config or dependency manifest.
- **Try libraries in a throwaway env, never in pyproject.** For example `uv run --with <pkg> python spikes/<topic>/probe.py`
  or a temporary venv. **Never** write experiment dependencies into `pyproject.toml` / lock / packaging config. That belongs to real development.
- **No quality bar.** No tests, no exception handling, no abstraction, no care for naming or coverage. Hard-coding and print debugging are fine.
- **Always end with a conclusion.** Finish with a "conclusion document" (Step 5 template): feasibility + findings + recommendations for the real implementation.
- **Spike code never goes straight into the real implementation.** To ship it, **rewrite** it in the real workflow (tdd / normal development). The spike only feeds the conclusion.

## When to use / not use

- **Use**: there is a **real technical risk** to rule out first: an unfamiliar library/API, uncertain performance, an unclear integration approach,
  or two or three options to compare quickly for feasibility. The goal is to **reduce risk**, not deliver a feature.
- **Do not use**:
  - The requirement is clear and has no technical unknowns → go straight to the real implementation (don't use a spike to stall).
  - Docs, source code or one `WebSearch` would answer it → just look it up; write no code.
  - The goal is a working feature → that is real development; use tdd / the normal workflow, not a spike.
  - Broad pre-research needs several independent probes in parallel → dispatch with [subagent-orchestration](../subagent-orchestration/SKILL.md), one spike per branch.

## Process

### Step 0 — Define the question and criterion

Write down (in `spikes/<topic>/QUESTION.md`, or tell the user directly):

- **Question**: one sentence, concrete and closed. Example: "Can httpx parse SSE incrementally on a streaming response, and reconnect automatically after a disconnect?"
- **Criterion**: what counts as answered. Example: "Receive chunked events + reconnect within 5 s after cutting the network → feasible; otherwise infeasible / needs more probing."

If the criterion is not decidable, do not start. Narrow the question first.

### Step 1 — Set the time box

State the limit (default 30–60 min, or the user's). Tell the user this is a time-boxed experiment and you will give a conclusion when time is up.

### Step 2 — Build the smallest prototype in an isolated env

```bash
mkdir -p spikes/<topic>
# trying a third-party library: a temporary environment, not added to pyproject
uv run --with <pkg1> --with <pkg2> python spikes/<topic>/probe.py
# or a temporary venv: python -m venv .spike-venv && ... (delete it afterwards)
```

Write only **the minimum code needed to answer the question**. Hard-code, skip error handling, print everything. That is a feature, not a defect.

### Step 3 — Run the experiment and record honestly

Run it, observe the real behavior, and **record findings as they are** (successes, failures, surprises, errors, timings). Do not polish them,
and do not tune parameters to hide problems so the conclusion looks better.

### Step 4 — Decide when time is up

When the time box ends (or you have a definite answer earlier), stop and pick one of three:

- **Feasible**: the criterion is met → give recommendations for the real implementation (which library, which pitfalls).
- **Infeasible**: the criterion is not met → explain where and why it got stuck, and whether there is an alternative direction.
- **Needs more probing**: the problem is more complex than expected → narrow it to a smaller question and run another short time box (do not extend the current one indefinitely).

### Step 5 — Write the conclusion + handle the code

Write the conclusion document (template below), then handle the spike code: **discard** it (`rm -rf spikes/<topic>` or don't commit it),
or **archive** it under `spikes/` and mark it clearly in the document as "experiment code, not reusable; the real implementation must rewrite it".
Delete the throwaway environment (`.spike-venv` etc.). **Never commit spike code into a production path.**

## Conclusion document template

Keep this structure and write the document in the user's language.

```markdown
# Spike conclusion: <the question, in one sentence>

- **Criterion**: <what counts as success or failure>
- **Time box**: <limit / time actually spent>

## What was tried
<what the minimal prototype tried, and which throwaway dependencies and versions it used>

## Findings
- <observation 1: real behavior / errors / timings, as observed>
- <observation 2>

## Conclusion
Feasible / not feasible / needs more work: <one-sentence verdict>

## Recommendations for the real implementation
- <choice of library / architecture / pitfalls to avoid; spike code is not reusable and must be rewritten>
```

## Anti-patterns

| Wrong | Right |
|------|------|
| Spike code sneaks into main as the real implementation | Feed only the conclusion; rewrite in the real workflow |
| No time box, endless "one more tweak" | Set a limit, stop and decide when it is up (a timeout is also a conclusion) |
| Experiment deps written into pyproject / lock / packaging config | `uv run --with` throwaway env, discarded after use |
| Writing tests, abstractions or chasing coverage for a spike | Stop once it answers the question; no quality bar |
| Question too broad ("try framework X") to decide | Narrow it to a closed, decidable one-sentence question |
| Only code left after validation, no conclusion | Always produce the conclusion document (feasibility + findings + recommendations) |
| Using a spike to stall when the requirement is already clear | With no technical unknown, go straight to the real implementation |

## Self-check

- [ ] Step 0 wrote down one closed question + a decidable criterion
- [ ] A time box was set, and a one-of-three decision was made when it ended
- [ ] Code is isolated in `spikes/<topic>/`; no production source or dependency was touched
- [ ] Libraries were tried in a throwaway env; `pyproject.toml` / packaging config unchanged
- [ ] A conclusion document was produced (feasibility + findings + recommendations)
- [ ] Spike code is discarded or clearly marked not reusable; the throwaway env is cleaned up
- [ ] Spike code was not committed into a production path as the real implementation

## Related

- **Execution checklist**: breaking down real development after feasibility is confirmed → [task-planning](../task-planning/SKILL.md)
- **Parallel probes**: broad pre-research split into independent spikes → [subagent-orchestration](../subagent-orchestration/SKILL.md)
- **Cleanup after shipping**: behavior-preserving cleanup once the real implementation is done → [simplify-code](../simplify-code/SKILL.md)
