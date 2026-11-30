---
name: dogfood
description: "Exploratory QA on a running web app: exploratory testing, bug hunting, trying the product, nitpicking while using it, smoke tests, a sweep before regression (\"探索式测试\" / \"找 bug\" / \"试用产品\" / \"边玩边挑毛病\" / \"冒烟\" / \"回归前扫一遍\"). Drive the real app through the browser tools like a curious user, hunt for defects (functional, UI, console/network errors, edge cases, broken flows), capture reproducible evidence (steps + screenshot + console log) for every finding, and deliver a triaged bug report. Use when asked to dogfood / QA / explore-test / find problems in a live URL (\"探索测试\" / \"找问题\"), NOT for writing unit tests (use test-driven-development) or reviewing source diffs (use github-code-review). Pure markdown, no new deps; runs on the existing browser_* tools + bash/read/write."
category: coding
---

# Dogfood (exploratory QA for web apps)

Use this skill to try a **running web app** like a **curious, demanding real user**. Actively **hunt for bugs**,
leave **reproducible evidence** for each problem, and finish with a **prioritized defect report**. The goal is
better product quality. Do not try to prove the app works; find where it fails.

Core mindset: **your output is "findings + evidence", not "clicked through everything once".** Finding nothing
does not mean nothing is wrong. It usually means you did not dig deep enough. Go after edges, error paths and
the paths where users make mistakes, with intent to break things.

Drive the app with the **existing `browser_*` tools** (`browser_navigate` / `browser_snapshot` /
`browser_click` / `browser_type` / `browser_press_key` / `browser_navigate_back` /
`browser_take_screenshot` / `browser_console_messages` / `browser_handle_dialog` and others).
`browser_navigate` / `browser_snapshot` / `browser_click` / `browser_type` / `browser_take_screenshot`
can be called directly. Call the rest (`browser_press_key`, `browser_navigate_back`, `browser_console_messages`,
`browser_handle_dialog` and others) through `browser_call(tool=…, args_json=…)`; see the `browser-mcp` skill for arguments.
Use `bash` / `write` / `read` for evidence and the report. **Install no repo dependencies.** There is no dedicated tool.

## Iron rules (highest priority)

- **Test only authorized targets.** Test only the URL / app the user gives you (their own product or test environment).
  Do not load-test, crawl or bypass auth on third-party sites. Perform destructive actions (deleting data, bulk submits,
  placing real orders, sending real email) only in a **non-production environment**, and confirm with the user first. Ask when unsure.
- **Every finding must be reproducible.** A bug = exact step-by-step repro + expected vs actual + evidence (screenshot / console error /
  network failure). A "something seems off" you cannot reproduce is not a finding. Either dig until it reproduces, or mark it
  "intermittent, not reliably reproduced".
- **Record honestly, do not embellish.** Write what you observed. Filter out artifacts caused by your own mistakes. Do not inflate
  severity, and do not leave out small issues to make the report look better.
- **Explore first, report later; do not interrupt while exploring.** Explore silently. Do not narrate every click to the user.
  Speak only when you have an interim conclusion or hit a blocker (the app will not open, login credentials are needed).
- **Save evidence to disk.** Store screenshots and logs under `dogfood/<session>/` and reference them by relative path in the report.
  Do not leave evidence only in the conversation.
- **Do not modify the app's source.** This is black-box QA and the output is a report. Fixing bugs is separate work (hand it to the
  user or the normal development flow).

## When to use / not use

- **Use**: there is a **running web app / URL**, and you need to hunt for bugs exploratorily, run a pre-release smoke test, sweep before
  regression, accept a new feature, or the user says "帮我 dogfood / QA / 探索测试 / 挑毛病" ("dogfood / QA / explore-test / nitpick this for me").
- **Do not use**:
  - Writing unit / integration test code → [test-driven-development](../test-driven-development/SKILL.md).
  - Reviewing a source diff rather than runtime behavior → [github-code-review](../github-code-review/SKILL.md).
  - Just reading a page's content → plain `fetch` / `serper_google_search` is faster; no browser needed.
  - The app is not running / has no reachable URL → ask the user to start it or give the address first.

## Flow

### Step 0 — Establish target and scope (charter)

Before acting, align with the user in a few sentences (ask for anything missing):

- **Target URL** and **environment** (production / staging / local? Are destructive actions allowed?).
- **Login credentials / test account** (if needed). Never hard-code a real password into the report; refer to it as "test account".
- **Focus areas**: which features the user cares about most / what changed recently (explore these first). If none, do a breadth-first smoke test.
- **Time / breadth expectations**: a quick smoke test, or a deep dive into one flow.

Create this session's evidence directory:

```bash
SESSION="dogfood/$(date +%Y%m%d-%H%M%S)"
mkdir -p "$SESSION"
echo "evidence dir: $SESSION"
```

### Step 1 — Open the app and set a baseline

```
browser_navigate <URL>
browser_snapshot            # get refs for interactive elements and see the page structure
browser_console_messages    # note whether errors/warnings exist before you do anything
```

Confirm the app loads, and save a screenshot of the initial state into `$SESSION`. Record whether the initial console/network is clean.
Many bugs are already in the console before you touch anything.

### Step 2 — Exploratory testing (core)

Do not follow a script. **Explore** like a real user while deliberately stepping on likely trouble spots. For each area,
get refs with `browser_snapshot` → act with `browser_click` / `browser_type` → snapshot again to see the result,
and check `browser_console_messages` for new errors as you go.

Cover these **heuristics** (trim to the target; do not walk only the happy path):

- **Core user flows**: walk the product's main paths end to end (sign up / log in / order / submit / search …),
  and check that each step's result matches expectations.
- **Input edges and errors**: empty values, very long text, special characters / emoji / script fragments (`<script>`, `'`, `"`),
  negative numbers / 0 / huge numbers, malformed input (invalid email / date). Check that validation exists, errors are friendly, and there is no sign of injection.
- **State and flow breakage**: go back mid-flow (`browser_navigate_back`), refresh, submit twice, use two tabs concurrently,
  act after the session expires, open deep URLs that require login directly.
- **UI / interaction**: misalignment / overflow / overlap, buttons that do nothing, stuck loading, empty states / long lists,
  narrow mobile widths (if relevant), obvious accessibility gaps (images without alt, no keyboard focus).
- **Feedback and error handling**: trigger failures on purpose (go offline, enter wrong data). Does the app crash, show a blank screen, swallow it silently, or give a clear message?
- **Console / network**: use `browser_console_messages` to capture JS errors and warnings. Watch for 4xx/5xx requests,
  slow requests, and silent failures that error but "look fine" to the user.

**Each time you hit a suspected problem, lock it in as a finding per Step 3 before continuing.** Do not count on reproducing it later.

### Step 3 — Lock in each finding (evidence = reproducible)

Collect evidence the moment you find a problem. Do not save it for the end:

```
browser_take_screenshot     # save into $SESSION with the bug number in the filename, e.g. bug-03-checkout-500.png
browser_console_messages    # the raw text of the related errors
```

Confirm it **reproduces** in one sentence: restate the action sequence that caused it and run it again to confirm it is stable (or mark it intermittent).
Append the finding to `$SESSION/findings.md`, using the per-finding fields in the report template.

### Step 4 — Prioritize (triage)

Classify each finding by severity so the user fixes what matters first:

- **P0 blocker**: a core flow cannot be completed, data loss / corruption, crash / blank screen, security issue (privilege escalation, injection, credential leak).
- **P1 major**: a main feature is wrong but has a workaround, clearly wrong results, frequent console errors that affect function.
- **P2 normal**: secondary feature issues, poorly handled edge cases, degraded experience that does not block.
- **P3 minor**: copy / style flaws, non-critical warnings, improvement suggestions.

Also give a **coverage note**: which areas you explored and which you did not (limited by time / permissions / missing accounts),
so the user knows the report's boundaries and does not read "nothing reported" as a quality guarantee.

### Step 5 — Write the report

Turn `findings.md` into the final report (`$SESSION/report.md`) using the template below. Sort by priority and
attach the evidence relative path to each item. Give the user a summary (total + count per priority + the 3 most important items), and save the full report to disk.
If the user asks, file issues via [github-issues](../github-issues/SKILL.md), or produce a formal document per
[document-report-authoring](../document-report-authoring/SKILL.md).

## Report template

Keep this structure and write the report in the user's language. Error text, URLs and file names stay verbatim.

```markdown
# Dogfood report: <app / URL>

- **Environment**: <production / staging / local> | **Date**: <YYYY-MM-DD> | **Evidence**: <dogfood/…>
- **Summary**: N findings (P0×_ P1×_ P2×_ P3×_). Most urgent: <one sentence>

## Coverage
- Tested: <areas / flows>
- Not tested: <what was not covered, and why>

## Findings (by priority)

### [P0] <one-line title>
- **Steps to reproduce**: 1) … 2) … 3) …
- **Expected**: <what should happen>
- **Actual**: <what happened>
- **Evidence**: ![](bug-01-xxx.png) | console: `<error text>` | request: `<method URL status>`
- **Reproducibility**: stable / intermittent (<frequency>)
- **Impact**: <effect on users or the business>

### [P1] …
(same structure, one per finding)
```

## Anti-patterns

| Wrong | Right |
|------|------|
| Walk only the happy path, click through once and say "no problems" | Deliberately take edge / error / destructive paths to find bugs |
| Report "something seems off" but cannot reproduce it | Attach exact repro steps + evidence to every finding, or mark it intermittent, not reliably reproduced |
| Evidence lives only in the conversation and is lost later | Save screenshots / logs to `dogfood/<session>/` and reference relative paths in the report |
| Take all screenshots at the end, after early state is gone | Lock in evidence the moment you find something |
| Skip console / network and miss silent failures | Check `browser_console_messages` at every step; watch for 4xx/5xx |
| Run destructive actions in production without confirming | Limit destructive actions to non-production and ask the user first |
| Dump a list of problems with no priority | Triage into P0–P3 so the user fixes what matters first |
| Treat "no problems reported" as a quality certificate | Give a coverage note that says what you did not explore |

## Self-check

- [ ] Step 0 aligned target URL / environment / authorization / credentials / focus areas, and created the evidence directory
- [ ] Walked the core flows + at least a few kinds of edge/error/destructive heuristics, not only the happy path
- [ ] Every finding has exact repro steps + expected/actual + evidence on disk (screenshot/console/network)
- [ ] Every finding's reproducibility is confirmed (stable / intermittent)
- [ ] All findings are graded P0–P3, with a coverage note
- [ ] Report saved to `dogfood/<session>/report.md`, and the user got a summary
- [ ] Did not modify the app's source, and ran no unconfirmed destructive actions in production

## Related

- **Track with issues**: turn findings into defect tickets → [github-issues](../github-issues/SKILL.md)
- **Formal report document**: produce a structured quality report → [document-report-authoring](../document-report-authoring/SKILL.md)
- **Review source rather than runtime**: review a diff → [github-code-review](../github-code-review/SKILL.md)
- **Lock in regressions with tests**: turn findings into automated tests → [test-driven-development](../test-driven-development/SKILL.md)
- **Large parallel exploration**: dogfood many modules in parallel → [subagent-orchestration](../subagent-orchestration/SKILL.md)
