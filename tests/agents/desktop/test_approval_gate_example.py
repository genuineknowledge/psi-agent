"""The published approval_gate example under reject, cancellation, no answer and restart.

The protected Program writes ``approval-effect.txt`` only when the ``decision`` Artifact is
``approve``. Every test asserts on that file, not on the runner's return value: the property
being pinned is "no effect without an approval, exactly one effect with it".

The Method source and Program are the shipped files, unchanged (see ``approval_gate_harness``).
Only the step agent is scripted. The restart tests run the first half and the second half in
different Python processes over the same workspace, so nothing in memory carries across.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import anyio
import pytest

from tests.agents.desktop import approval_gate_harness as h

pytestmark = pytest.mark.anyio


@pytest.fixture
async def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PSI_APPDATA", str(tmp_path / "appdata"))
    root = tmp_path / "ws"
    await anyio.Path(root).mkdir()
    await h.prepare_workspace(root)
    return root


def _effect(root: Path) -> anyio.Path:
    return anyio.Path(root) / h.EFFECT_FILE


def _lf(text: str) -> str:
    """Compare artifact text independent of the platform's line ending (CRLF on Windows)."""
    return text.replace("\r\n", "\n")


def _status(value: dict[str, Any]) -> dict[str, Any]:
    """The method output with its ``effect_status`` text normalised to LF."""
    return {key: _lf(item) if isinstance(item, str) else item for key, item in value.items()}


def _control(initial: dict[str, Any]) -> dict[str, Any]:
    control = initial.get("$method/control")
    assert isinstance(control, dict), initial
    return control


def _run_file(root: Path, run_id: str) -> anyio.Path:
    return anyio.Path(root) / ".psi" / "method" / "runs" / f"{run_id}.json"


# -- no effect without an approval --------------------------------------------------------


async def test_start_alone_writes_nothing_and_waits(workspace: Path) -> None:
    """Not answering: the run parks at the Human Step and the Program never runs."""
    script = h.Script()
    initial = await h.start(workspace, script)

    _control(initial)
    assert script.program_calls == 0
    assert not await _effect(workspace).exists()


async def test_reject_leaves_the_effect_unwritten(workspace: Path) -> None:
    script = h.Script()
    control = _control(await h.start(workspace, script))

    resumed = json.loads(await h.resume(workspace, script, control, "reject"))

    assert _status(resumed) == {"effect_status": "withheld\n"}
    assert script.program_calls == 1, "the Program ran but must have withheld"
    assert not await _effect(workspace).exists()


@pytest.mark.parametrize("answer", ["maybe later", "cancel", "取消", "approved", "APPROVE", " approve"])
async def test_any_answer_other_than_exactly_approve_withholds(workspace: Path, answer: str) -> None:
    """Only the literal string ``approve`` opens the gate; lookalikes and cancel words do not."""
    script = h.Script()
    control = _control(await h.start(workspace, script))

    await h.resume(workspace, script, control, answer)

    assert not await _effect(workspace).exists(), f"answer {answer!r} must not apply the effect"


async def test_deleting_the_waiting_request_blocks_the_resume(workspace: Path) -> None:
    """The saved request is gone: an approve answer finds nothing to resume and no effect appears."""
    script = h.Script()
    control = _control(await h.start(workspace, script))
    await _run_file(workspace, control["run_id"]).unlink()

    with pytest.raises(Exception, match=r"(?i)not found|no such|does not exist|unknown"):
        await h.resume(workspace, script, control, "approve")

    assert script.program_calls == 0
    assert not await _effect(workspace).exists()


async def test_answering_a_request_id_that_is_not_active_is_refused(workspace: Path) -> None:
    """A well-formed but different request id is refused by the active-request check.

    The id is built from the real one by flipping every hex digit, so it passes the opaque-id
    format validation in the job store; a malformed id would be rejected there instead and
    never reach the check this test is about.
    """
    script = h.Script()
    control = _control(await h.start(workspace, script))
    real = control["request"]["request_id"]
    other = "".join("0" if ch != "0" else "1" for ch in real)
    assert other != real and len(other) == len(real)
    wrong = {"run_id": control["run_id"], "request": {"request_id": other}}

    with pytest.raises(ValueError, match="does not match the active Human request"):
        await h.resume(workspace, script, wrong, "approve")

    assert script.program_calls == 0
    assert not await _effect(workspace).exists()
    # The rejected attempt recorded nothing: the real request can still be answered, once.
    resumed = json.loads(await h.resume(workspace, script, control, "approve"))
    assert _status(resumed) == {"effect_status": "applied\n"}
    assert script.program_calls == 1


# -- cancellation --------------------------------------------------------------------------


async def test_cancelled_resume_writes_nothing_and_can_be_resumed_once(workspace: Path) -> None:
    """Cancel the run after the approval was recorded but before the Program started.

    No effect exists afterwards. The run stays resumable (``running``), and resuming it with the
    same answer applies the effect exactly once.
    """
    first = h.Script(hang_before_program=True)
    control = _control(await h.start(workspace, first))

    async with anyio.create_task_group() as tg:

        async def resume_then_hang() -> None:
            await h.resume(workspace, first, control, "approve")

        tg.start_soon(resume_then_hang)
        with anyio.fail_after(30):
            await first.reached_program.wait()
        tg.cancel_scope.cancel()

    assert first.program_calls == 0
    assert not await _effect(workspace).exists(), "cancelled before the Program: no effect"
    saved = json.loads(await _run_file(workspace, control["run_id"]).read_text(encoding="utf-8"))
    assert saved["status"] == "running", "a cancelled run stays resumable, not failed"

    second = h.Script()
    resumed = json.loads(await h.resume(workspace, second, control, "approve"))

    assert _status(resumed) == {"effect_status": "applied\n"}
    assert second.program_calls == 1
    assert _lf(await _effect(workspace).read_text(encoding="utf-8")) == "applied\n"


async def test_cancelled_resume_does_not_apply_a_different_answer_later(workspace: Path) -> None:
    """After a cancelled approve, answering reject is refused: the recorded answer is not rewritten."""
    first = h.Script(hang_before_program=True)
    control = _control(await h.start(workspace, first))
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.resume, workspace, first, control, "approve")
        with anyio.fail_after(30):
            await first.reached_program.wait()
        tg.cancel_scope.cancel()

    with pytest.raises(ValueError, match="already has a different response"):
        await h.resume(workspace, h.Script(), control, "reject")

    assert not await _effect(workspace).exists()


# -- approve, and approve across a restart -------------------------------------------------


async def test_approve_applies_the_effect_once_and_a_repeat_does_not_reapply(workspace: Path) -> None:
    script = h.Script()
    control = _control(await h.start(workspace, script))

    first = await h.resume(workspace, script, control, "approve")
    stamp = (await _effect(workspace).stat()).st_mtime_ns
    repeated = await h.resume(workspace, script, control, "approve")

    assert _status(json.loads(first)) == {"effect_status": "applied\n"}
    assert repeated == first
    assert script.program_calls == 1, "the Program must not run a second time"
    assert _lf(await _effect(workspace).read_text(encoding="utf-8")) == "applied\n"
    assert (await _effect(workspace).stat()).st_mtime_ns == stamp


async def _subprocess(root: Path, *args: str) -> dict[str, Any]:
    """Run one harness step in a fresh interpreter over *root*; returns its decoded RESULT line."""
    env = dict(os.environ)
    result = await anyio.run_process(
        [sys.executable, "-m", "tests.agents.desktop.approval_gate_harness", *args],
        cwd=str(h.REPO),
        env=env,
        check=False,
    )
    out = result.stdout.decode("utf-8", errors="replace")
    assert result.returncode == 0, f"{args[0]} failed:\n{out}\n{result.stderr.decode('utf-8', errors='replace')}"
    lines = [line for line in out.splitlines() if line.startswith("RESULT ")]
    assert lines, out
    decoded = json.loads(lines[-1].removeprefix("RESULT "))
    assert isinstance(decoded, dict)
    return decoded


async def test_restart_before_approval_resumes_from_the_saved_request_once(workspace: Path) -> None:
    """Process A parks the run and exits. Process B, new interpreter, same workspace, approves it."""
    started = await _subprocess(workspace, "start", str(workspace))
    control = _control(started["value"])
    assert not await _effect(workspace).exists(), "nothing before the answer"

    resumed = await _subprocess(
        workspace, "resume", str(workspace), control["run_id"], control["request"]["request_id"], "approve"
    )
    assert resumed["pid"] != started["pid"], "the resume must run in a different process"
    assert _status(resumed["value"]) == {"effect_status": "applied\n"}
    assert _lf(await _effect(workspace).read_text(encoding="utf-8")) == "applied\n"
    stamp = (await _effect(workspace).stat()).st_mtime_ns

    # A third process repeating the same answer neither fails nor re-applies.
    again = await _subprocess(
        workspace, "resume", str(workspace), control["run_id"], control["request"]["request_id"], "approve"
    )
    assert _status(again["value"]) == _status(resumed["value"])
    assert (await _effect(workspace).stat()).st_mtime_ns == stamp


async def test_restart_then_reject_leaves_the_effect_unwritten(workspace: Path) -> None:
    started = await _subprocess(workspace, "start", str(workspace))
    control = _control(started["value"])

    resumed = await _subprocess(
        workspace, "resume", str(workspace), control["run_id"], control["request"]["request_id"], "reject"
    )

    assert _status(resumed["value"]) == {"effect_status": "withheld\n"}
    assert not await _effect(workspace).exists()
