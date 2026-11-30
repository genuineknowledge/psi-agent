"""The appdata root set by `psi-agent run` must receive the metrics jsonl.

The assertion is on the file location, not on an environment variable being set.
The failure pinned here: `config.yml` has
`appdata: <dir>` and histories land there, but `{appdata}/metrics/` stays empty, so reports say "not measured" and
total spend is only a lower bound.

Root cause: `metrics.record()` calls `resolve_appdata_root()` with no arguments (metrics is cross-component and has
no Session handle), so it ignores `appdata:` from `config.yml` and falls back to platformdirs. Processes started
through the Gateway were fine because `Gateway._run_with_appdata` already exports the root; a direct
`psi-agent run` does not go through the Gateway.

So the assertion must be that the JSON row appears under the configured directory. Asserting
`os.environ["PSI_APPDATA"]` would describe the fix, not the user-visible failure, and would stay green if
`metrics.py` went back to building platformdirs paths itself. Histories are not asserted: they were never broken.

A real Session is not started: `Session.run()` connects to the AI socket and never returns. The test runs only
to the point where the appdata root is resolved, cancels, then calls the real `metrics.record()`, which goes
through the real `_jsonl_sink`.
"""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

import anyio
import pytest

import psi_agent.metrics as metrics
from psi_agent.session import Session


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _clean_metrics_module_state(monkeypatch: pytest.MonkeyPatch) -> object:
    """Reset metrics module state and `PSI_APPDATA`.

    `_purged_day` and `_sink` are module-level and would leak between tests. `PSI_APPDATA` is deleted rather
    than set: the test must prove `appdata:` from `config.yml` works even without it in the environment.
    """
    monkeypatch.delenv("PSI_APPDATA", raising=False)
    monkeypatch.delenv("PSI_METRICS", raising=False)
    default_sink = metrics._jsonl_sink
    metrics._purged_day = None
    yield
    metrics.set_sink(default_sink)
    metrics._purged_day = None


async def _start_session_until_appdata_resolved(session: Session) -> None:
    """Run `Session.run()` until appdata is resolved, then cancel.

    Cancelling is required because `serve_session` at the end of `run()` never returns. `move_on_after` rather
    than `start_soon` + sleep keeps slow machines slow instead of flaky.
    """
    # Failing to reach the AI socket or build the channel socket does not matter: both happen after appdata is
    # resolved. Swallow them so the test does not become a socket connectivity test.
    #
    # Catch only `Exception`, not `contextlib.suppress`: `suppress(BaseException)` would also swallow `CancelledError`,
    # and the `move_on_after` above ends by cancellation; swallowing it makes anyio retry delivery forever (100% busy
    # loop, no logs).
    with anyio.move_on_after(5):
        try:
            await session.run()
        except Exception as exc:
            del exc


@pytest.mark.anyio
async def test_metrics_jsonl_lands_under_the_configured_appdata_root(tmp_path: Path) -> None:
    """The metrics jsonl for today must appear in whatever `appdata:` configures.

    Before the fix this file landed under the platformdirs fallback root while the configured directory held
    only `histories/`.
    """
    workspace = tmp_path / "ws"
    appdata = tmp_path / "configured-appdata"
    await anyio.Path(workspace).mkdir()
    await anyio.Path(appdata).mkdir()

    session = Session(
        workspace=str(workspace),
        appdata=str(appdata),
        channel_socket=str(tmp_path / "c.sock"),
        ai_socket=str(tmp_path / "a.sock"),
    )
    await _start_session_until_appdata_resolved(session)

    # The real `record()` and real `_jsonl_sink`: metrics decides the location; the test does not interfere.
    await metrics.record("turn", 喵数=3)

    landed = appdata / "metrics" / f"{date.today().isoformat()}.jsonl"
    assert landed.is_file(), (
        f"metrics jsonl 没落进配置的 appdata 根。实际 PSI_APPDATA={os.environ.get('PSI_APPDATA')!r}, "
        f"配置值={str(appdata)!r} —— 这正是下游报表一直报「未测到」的形状"
    )
    rows = [json.loads(line) for line in landed.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    assert rows[0]["喵数"] == 3


@pytest.mark.anyio
async def test_platformdirs_fallback_root_stays_empty_when_appdata_is_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With `appdata:` set, nothing may be written to the platformdirs fallback root.

    Not redundant with the previous test: that one only proves the configured directory has the file, and an
    implementation writing to both roots would pass it. This one pins that the fallback root is untouched.

    The fallback root is built with the real `appdata_dirname()` under a temporary HOME, not a hard-coded Linux
    path, which would make the check vacuous on Windows.
    """
    workspace = tmp_path / "ws"
    appdata = tmp_path / "configured-appdata"
    fallback_home = tmp_path / "fallback-home"
    await anyio.Path(workspace).mkdir()
    await anyio.Path(appdata).mkdir()
    await anyio.Path(fallback_home).mkdir()

    # Point the platformdirs user-data root at an empty directory: anything appearing there means a write bypassed
    # the configured root. Set the variable for all three platforms.
    # Use monkeypatch, not os.environ: leaking HOME / APPDATA would make later tests look for user data in a temp
    # directory, and the symptom would appear far from the cause.
    for var in ("XDG_DATA_HOME", "APPDATA", "LOCALAPPDATA", "HOME", "USERPROFILE"):
        monkeypatch.setenv(var, str(fallback_home))

    session = Session(
        workspace=str(workspace),
        appdata=str(appdata),
        channel_socket=str(tmp_path / "c.sock"),
        ai_socket=str(tmp_path / "a.sock"),
    )
    await _start_session_until_appdata_resolved(session)
    await metrics.record("turn", 喵数=1)

    strays = list(fallback_home.rglob("*.jsonl"))
    assert strays == [], f"有 metrics 落到了 platformdirs 兜底根: {strays}"
    assert (appdata / "metrics" / f"{date.today().isoformat()}.jsonl").is_file()
