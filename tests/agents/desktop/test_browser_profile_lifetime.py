"""Shutting the shared browser down deletes only the profile it created to throw away.

The stable profile holds the user's logins and cookies, and ``BROWSER_PROFILE_DIR`` can name any
directory the user chose. Exiting the Gateway must leave both in place; only the evaluation's fresh
temporary profile is removed.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

import pytest

TOOLS = Path(__file__).resolve().parents[3] / "agents" / "desktop" / "tools"
RECORD = "HAITUN_EVAL_RECORD_SEND"


class _FakeProc:
    pid = 0

    def poll(self) -> int:
        return 0


def _shared(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(TOOLS))
    shared = importlib.import_module("_browser_shared")
    monkeypatch.setattr(shared, "_find_browser", lambda: "browser")
    monkeypatch.setattr(shared.subprocess, "Popen", lambda *a, **k: _FakeProc())
    monkeypatch.setattr(shared, "_http_alive", lambda origin: True)
    monkeypatch.setattr(shared.atexit, "register", lambda fn: None)
    monkeypatch.setattr(shared, "_reclaim_profile", lambda path: True)
    return shared


def test_a_profile_the_user_chose_survives_shutdown(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(RECORD, raising=False)
    shared = _shared(monkeypatch)
    chosen = tmp_path / "my-profile"
    chosen.mkdir()
    (chosen / "Cookies").write_text("keep", encoding="utf-8")
    monkeypatch.setattr(shared, "_PROFILE_DIR", str(chosen))

    shared._launch()
    shared._shutdown()

    assert (chosen / "Cookies").read_text(encoding="utf-8") == "keep"


def test_the_stable_profile_survives_shutdown(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(RECORD, raising=False)
    shared = _shared(monkeypatch)
    monkeypatch.setattr(shared, "_PROFILE_DIR", "")
    monkeypatch.setattr(shared.platformdirs, "user_cache_dir", lambda name: str(tmp_path / "cache"))

    shared._launch()
    profile = tmp_path / "cache" / "browser-profile"
    (profile / "Cookies").write_text("keep", encoding="utf-8")
    shared._shutdown()

    assert (profile / "Cookies").read_text(encoding="utf-8") == "keep"


def test_the_evaluation_profile_is_removed_on_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(RECORD, "1")
    shared = _shared(monkeypatch)

    shared._launch()
    profile = Path(shared._profile)
    assert profile.is_dir()
    shared._shutdown()

    assert not profile.exists()
