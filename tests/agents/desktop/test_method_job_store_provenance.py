"""Run files record when and where they started, and a rewrite cannot change either.

``created_at`` orders the pending-question list. The file mtime cannot: it moves whenever a
run is rewritten, so a flow that answered its first Human Step and waits at a second one
would sort after flows that started later. ``origin_session_id``
lets the client send an answer back to the Session that started the run, instead of
guessing among Sessions that share a workspace.

Files written before these fields existed must still load, and must keep ordering by mtime.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import anyio
import method.method_runner as method_runner
import pytest
from anyio.to_thread import run_sync as run_sync_in_worker_thread
from method.job_store import HumanRequestSpec, InvalidRunStateError, JobStore
from method.method_execution import create_execution_checkpoint, generate_plan
from method.method_runner import compile_method

from psi_agent.runtime._session_manager import method_attentions

DIGEST = "0" * 64
HANDOFF = """\
const log_items: Artifact;
const owner: Artifact;
const ask: Step;
const reviewer: Human, Executor;
method handoff {
  input_method(handoff) == [log_items];
  consumes(ask) == [log_items];
  produces(ask) == [owner];
  step_executor(ask) == reviewer;
  step_name(ask) == "Assign";
  step_instruction(ask) == "Ask the reviewer for the owner.";
  output_method(handoff) == [owner];
}
"""
HUMAN_FOREACH = """\
const batch: Method;
const ask_item: Step;
const reviewer: Human, Executor;
const items: Artifact;
const item: Artifact;
const answers: Artifact;
method batch {
  input_method(batch) == [items];
  foreach_item(ask_item, items) == item;
  produces(ask_item) == [answers];
  output_method(batch) == [answers];
  step_executor(ask_item) == reviewer;
  step_name(ask_item) == "Ask per item";
  step_instruction(ask_item) == "Ask the reviewer about the item.";
}
"""


def _checkpoint():
    compiled = compile_method(HANDOFF)
    return create_execution_checkpoint(generate_plan(compiled.graph), compiled.graph, values={"log_items": []})


async def _create(store: JobStore, origin_session_id: str | None = None, origin_agent: str | None = None):
    return await store.create(
        method_path="methods/handoff.method",
        definition_digest=DIGEST,
        inputs={"log_items": []},
        checkpoint=_checkpoint(),
        origin_session_id=origin_session_id,
        origin_agent=origin_agent,
    )


# The run-file keys the previous release's reader accepts (its ``_RUN_KEYS``, plus the one
# optional older shape without ``max_loop_epochs``). A document rewritten by this code must
# validate against this when the run has no provenance.
PREVIOUS_RELEASE_KEYS = frozenset(
    {
        "version",
        "run_id",
        "status",
        "method_path",
        "definition_digest",
        "inputs",
        "resource_capacities",
        "max_loop_epochs",
        "checkpoint",
        "prepared_request",
        "human_responses",
        "outputs",
        "error",
    }
)


@pytest.mark.anyio
async def test_create_stamps_created_at_and_origin(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "runs")
    run = await _create(store, origin_session_id="session-a")
    assert run.origin_session_id == "session-a"
    assert run.created_at is not None
    assert datetime.fromisoformat(run.created_at).tzinfo is not None
    on_disk = json.loads(await anyio.Path(tmp_path / "runs" / f"{run.run_id}.json").read_text(encoding="utf-8"))
    assert on_disk["created_at"] == run.created_at
    assert on_disk["origin_session_id"] == "session-a"
    assert (await store.load(run.run_id)).created_at == run.created_at


@pytest.mark.anyio
async def test_rewrite_keeps_created_at_and_origin(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "runs")
    run = await _create(store, origin_session_id="session-a")
    waiting = replace(
        run,
        status="waiting_for_human",
        prepared_request=HumanRequestSpec.create(step_id="ask", question="Who?", output_artifact_ids=["owner"]),
    )
    await store.save(waiting)
    # A caller that rebuilds the run without provenance cannot erase it.
    bare = replace(waiting, created_at=None, origin_session_id=None)
    await store.save(bare)
    loaded = await store.load(run.run_id)
    assert (loaded.created_at, loaded.origin_session_id) == (run.created_at, "session-a")


@pytest.mark.anyio
async def test_rewrite_that_changes_provenance_is_refused(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "runs")
    run = await _create(store, origin_session_id="session-a")
    with pytest.raises(ValueError, match="immutable"):
        await store.save(replace(run, origin_session_id="session-b"))
    with pytest.raises(ValueError, match="immutable"):
        await store.save(replace(run, created_at="2001-01-01T00:00:00+00:00"))
    assert (await store.load(run.run_id)).origin_session_id == "session-a"


@pytest.mark.anyio
async def test_legacy_file_without_provenance_loads_and_stays_without_it(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "runs")
    run = await _create(store)
    path = anyio.Path(tmp_path / "runs" / f"{run.run_id}.json")
    payload = json.loads(await path.read_text(encoding="utf-8"))
    # ``create`` stamps ``created_at``; a run with no origin writes no ``origin_*`` key at all.
    assert "origin_session_id" not in payload
    del payload["created_at"]
    await path.write_text(json.dumps(payload), encoding="utf-8")

    legacy = await store.load(run.run_id)
    assert (legacy.created_at, legacy.origin_session_id, legacy.origin_agent) == (None, None, None)
    await store.save(replace(legacy, status="failed", error="x"))
    assert (await store.load(run.run_id)).created_at is None, "no invented timestamp for an old run"


@pytest.mark.anyio
async def test_origin_agent_is_recorded_kept_and_immutable(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "runs")
    run = await _create(store, origin_session_id="session-a", origin_agent="/packs/a")
    assert (await store.load(run.run_id)).origin_agent == "/packs/a"
    await store.save(replace(run, origin_agent=None, status="failed", error="x"))
    assert (await store.load(run.run_id)).origin_agent == "/packs/a"
    with pytest.raises(ValueError, match="immutable"):
        await store.save(replace(run, origin_agent="/packs/z"))


@pytest.mark.anyio
async def test_run_without_provenance_writes_none_of_the_new_keys(tmp_path: Path) -> None:
    """A run that never had provenance is written in the previous release's document shape."""
    store = JobStore(tmp_path / "runs")
    run = await _create(store)
    path = anyio.Path(tmp_path / "runs" / f"{run.run_id}.json")
    # ``create`` always stamps ``created_at``; strip it to stand for a run from before the field.
    payload = json.loads(await path.read_text(encoding="utf-8"))
    for key in ("created_at", "origin_session_id", "origin_agent"):
        payload.pop(key, None)
    await path.write_text(json.dumps(payload), encoding="utf-8")

    legacy = await store.load(run.run_id)
    await store.save(replace(legacy, status="failed", error="stopped"))
    rewritten = json.loads(await path.read_text(encoding="utf-8"))
    assert set(rewritten) == PREVIOUS_RELEASE_KEYS, "no new key may appear on a legacy run"
    assert rewritten["status"] == "failed"


@pytest.mark.anyio
async def test_only_keys_with_values_are_written(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "runs")
    run = await _create(store, origin_session_id="session-a")  # no pack recorded
    on_disk = json.loads(await anyio.Path(tmp_path / "runs" / f"{run.run_id}.json").read_text(encoding="utf-8"))
    assert set(on_disk) == PREVIOUS_RELEASE_KEYS | {"created_at", "origin_session_id"}
    assert "origin_agent" not in on_disk


@pytest.mark.anyio
async def test_previous_release_reader_accepts_a_rewritten_legacy_file(tmp_path: Path) -> None:
    """The previous release's reader accepts exactly ``_RUN_KEYS`` or ``_RUN_KEYS`` minus
    ``max_loop_epochs`` (``frozenset(payload) in {_RUN_KEYS, _LEGACY_RUN_KEYS}``). A legacy
    file this code rewrites must still satisfy that check, for both older shapes."""
    previous_accepts = {PREVIOUS_RELEASE_KEYS, PREVIOUS_RELEASE_KEYS - {"max_loop_epochs"}}
    store = JobStore(tmp_path / "runs")
    for drop_max_loop_epochs in (False, True):
        run = await _create(store)
        path = anyio.Path(tmp_path / "runs" / f"{run.run_id}.json")
        payload = json.loads(await path.read_text(encoding="utf-8"))
        for key in ("created_at", "origin_session_id", "origin_agent"):
            payload.pop(key, None)
        if drop_max_loop_epochs:
            payload.pop("max_loop_epochs")
        await path.write_text(json.dumps(payload), encoding="utf-8")
        assert frozenset(json.loads(await path.read_text(encoding="utf-8"))) in previous_accepts

        await store.save(replace(await store.load(run.run_id), status="failed", error="stopped"))
        rewritten = json.loads(await path.read_text(encoding="utf-8"))
        assert frozenset(rewritten) in previous_accepts, sorted(set(rewritten) ^ PREVIOUS_RELEASE_KEYS)


@pytest.mark.anyio
async def test_unknown_key_is_still_rejected(tmp_path: Path) -> None:
    store = JobStore(tmp_path / "runs")
    run = await _create(store)
    path = anyio.Path(tmp_path / "runs" / f"{run.run_id}.json")
    payload = json.loads(await path.read_text(encoding="utf-8"))
    payload["surprise"] = 1
    await path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(InvalidRunStateError):
        await store.load(run.run_id)


@pytest.mark.anyio
async def test_waiting_list_order_survives_a_checkpoint_rewrite(tmp_path: Path) -> None:
    """The reader orders by ``created_at``; rewriting the older run must not move it."""
    workspace = tmp_path / "ws"
    store = JobStore(workspace / ".psi" / "method" / "runs")
    first = await _create(store, origin_session_id="session-a")
    await anyio.sleep(0.01)
    second = await _create(store, origin_session_id="session-a")

    def waiting(run, question: str):
        return replace(
            run,
            status="waiting_for_human",
            prepared_request=HumanRequestSpec.create(step_id="ask", question=question, output_artifact_ids=["owner"]),
        )

    await store.save(waiting(second, "second question"))
    await store.save(waiting(first, "first question"))
    # Rewrite the OLDER run last, so its mtime is now the newest of the two.
    await run_sync_in_worker_thread(os.utime, str(workspace / ".psi/method/runs" / f"{first.run_id}.json"), None)
    await store.save(waiting(await store.load(first.run_id), "first question, asked again"))

    listed = await method_attentions(str(workspace))
    assert [item["run_id"] for item in listed] == [first.run_id, second.run_id]
    assert listed[0]["origin_session_id"] == "session-a"


def test_human_in_foreach_is_refused_by_the_shared_check() -> None:
    with pytest.raises(ValueError, match="Human executors are not supported for foreach steps"):
        method_runner.reject_human_foreach(compile_method(HUMAN_FOREACH))
    method_runner.reject_human_foreach(compile_method(HANDOFF))  # an ordinary Human Step is fine
