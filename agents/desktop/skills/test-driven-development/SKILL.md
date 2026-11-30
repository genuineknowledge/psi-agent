---
name: test-driven-development
description: "Enforce the TDD red-green-refactor loop: write a failing test before implementing any behavior. Use for quality improvements, bug fixes, new features, or when the user says \"TDD\" / \"先写测试\" (write tests first) / \"红绿重构\" (red-green-refactor) / \"test-first\". The iron rule is that every step is test-driven: red (write a failing test and watch it fail) → green (write the minimal implementation that passes) → refactor (clean up while tests stay green). No dedicated tool; uses the existing read / edit / write / bash plus the project's own pytest / pytest-asyncio / ruff. No extra dependencies."
category: coding
---

# Test-Driven Development (red-green-refactor)

Use this skill to **write tests before any production code**: fixing bugs, adding features, improving quality, or when the user explicitly says
"TDD" / "先写测试" (write tests first) / "红绿重构" (red-green-refactor) / "test-first". The core is the three-step loop **red → green → refactor**.
Each round advances one small behavior, and you may write the implementation only **after seeing the test fail**.

There is no dedicated tool. Use the existing `read` / `edit` / `write` / `find_files` / `search_content` / `bash`,
plus the project's own test stack (psi-agent uses `pytest` + `pytest-asyncio`, `asyncio_mode = "auto"`, with `ruff`).
**No extra dependencies**: the test infrastructure is ready, so there is no need to touch `pyproject.toml`, and therefore no need to change nuitka / pyinstaller.

## Iron rules (highest priority)

- **Test first, then implement.** In every round, the first step is always writing a new test that fails.
- **You must see red yourself.** After writing the test, **run it once and confirm it fails because the feature is not implemented yet**
  (not because of a syntax error, an import error, or a mistake in the test itself). A test you never saw red does not count; it may always pass and test nothing.
- **Write only the minimal code that turns the current test green.** Do not implement branches the test does not cover, do not abstract early, do not "leave extension points".
  Extra behavior you think of → write it down and drive it with a new test next round.
- **Refactor only when green.** Tests must be green before and after the refactor, and no test expectation may change. Changing an expectation = a new requirement = back to red.
- **One behavior at a time.** One round is one small increment of one observable behavior. Do not pack several unrelated assertions into one test.
- **Do not commit or push** (unless the user explicitly asks). The output is tests + implementation in the working tree; committing is a separate step the user starts,
  following the safety rules in [git-workflow](../git-workflow/SKILL.md).

## When to use / not use

- **Use** for: new features, bug fixes (open with a failing test that reproduces the bug), adding a safety net to existing untested logic,
  and quality improvements whose behavior a test can state clearly.
- **Do not use** for: pure exploration or spikes (find the direction first, then do it properly with TDD); changes no automated test can observe (pure visual / CSS layout;
  accept these with a passing `build` + explicit manual review); pure cleanup or dedup with unchanged behavior (that is not a TDD case; a behavior-preserving refactor happens under existing green tests).

## The loop: red → green → refactor

### 🔴 Red — write a failing test

1. State the "next smallest behavior" as one sentence (for example: "return an empty list for empty input").
2. Find or create the test file. psi-agent workspace tests live in `examples/<workspace>/tests/test_<name>.py`,
   source-level tests in `tests/psi_agent/...`. **Copy the naming, fixtures and style of existing tests in the same directory.**
3. Write the test: explicit input → assert the expected output or side effect. For async code write `async def test_...` directly (`asyncio_mode="auto"` takes over;
   no `@pytest.mark.asyncio` needed). Mock or fake external IO (network, subprocess, files) or write files under `tmp_path`; never hit real services.
4. **Run it and confirm red**, for the right reason (missing implementation, not a typo):

```bash
# Single file/case, bypassing the root pyproject's --cov: fast, clean output
pytest examples/<workspace>/tests/test_<name>.py::test_<case> -o addopts="" -p no:cov -p no:cacheprovider -q
```

Only `FAILED` (an `AssertionError`, or a `NameError`/`AttributeError` pointing at the unimplemented target) counts as a valid red.
If it is a `SyntaxError`, an import error or a missing fixture → fix the test itself first, then confirm red again.

### 🟢 Green — write the minimal implementation that passes

1. Write implementation code that is **just enough to pass this test**. It can be ugly; get to green first.
2. Rerun the same case and confirm it is green.
3. Then run **all** related tests in that file or module to confirm no other case turned red (no regressions).

### 🔧 Refactor — clean up under green

1. Now (and only now) you may dedup, rename, extract functions, flatten nesting, add type annotations.
2. **Do not touch any test expectation.** Rerun the tests after every small step to stay green.
3. Finish with lint/format:

```bash
ruff check <changed files> && ruff format --check <changed files>
```

`<changed files>` means "the changed files".

> Note: psi-agent CI runs both `ruff check` and `ruff format --check`; both must pass (quote normalization differences fail format).

### Repeat

Return to 🔴 and drive the next behavior with a new failing test. Repeat until every behavior of the feature or fix is covered by tests and fully implemented.

## Final verification (critical)

When the feature is done, run the **full** tests for the relevant scope as the final acceptance:

```bash
pytest examples/<workspace>/tests/test_<name>.py -o addopts="" -p no:cov -p no:cacheprovider -q
# If several modules changed, widen to the relevant directories; a full root-level pytest can be slow due to --cov, so narrow as needed
```

- Done only when all green + `ruff check` / `ruff format --check` pass.
- Remove any temporary or probe files.
- **Do not commit.** Ask the user whether to commit; if yes, follow [git-workflow](../git-workflow/SKILL.md).

## Anti-patterns

| Wrong | Right |
|------|------|
| Implement first, add tests afterwards | Always test first and see red first |
| Assume a freshly written test is correct without running it | Run every new test once to confirm it is red for the right reason |
| Count a test that fails on an import or syntax error as red | That is a broken test; fix it first, then see the real red |
| Implement a pile of branches the test does not cover in one go | Write only the minimal code that turns the current test green; the rest goes to the next round |
| Change the test expectation to make it pass | Changing an expectation = a new requirement; go back to red for a new round |
| Refactor while red | Refactor only when green, green before and after |
| Pack several unrelated behaviors into one test | One behavior per round, focused assertions |
| Add a dependency or edit pyproject just to run tests | Use the ready pytest stack; if a dependency is truly needed, agree with the user first and sync nuitka/pyinstaller |
| Commit or push on your own | Leave the output in the working tree; the user starts the commit |

## Self-check

- [ ] Every behavior was driven by a test that **failed first**, and you saw the red yourself (red because the implementation was missing)
- [ ] The implementation is the **minimal** code that turns the current test green; no uncovered branches were implemented early
- [ ] Refactoring happened only under green, and no test expectation changed
- [ ] Async cases follow `asyncio_mode="auto"`; external IO is mocked or uses tmp_path
- [ ] The final full test run is all green + `ruff check` / `ruff format --check` pass
- [ ] No new dependency (the existing pytest stack is reused); no commit / push on your own
