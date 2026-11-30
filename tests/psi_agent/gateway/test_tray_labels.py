"""The tray menu follows the configured UI language.

No real tray is started: the menu-construction path is driven with a fake
``pystray`` module, and ``entry.py`` with a fake ``GatewayTray``.
"""

from __future__ import annotations

import json
import sys
import threading
import types
from pathlib import Path
from typing import Any, ClassVar, cast
from unittest import mock

import anyio
import anyio.to_thread
import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from PIL import Image as PILImage

from psi_agent.gateway._core_entry import CoreContext
from psi_agent.gateway.desktop import _routes, _tray, entry
from psi_agent.gateway.desktop._attention import AttentionHub
from psi_agent.gateway.desktop._ui_prefs import UIPrefs


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("zh-CN", ("打开 Haitun", "退出")),
        ("zh-TW", ("打開 Haitun", "退出")),
        ("en-US", ("Open Haitun", "Quit")),
        ("fr-FR", ("打开 Haitun", "退出")),
        ("", ("打开 Haitun", "退出")),
    ],
)
def test_tray_labels_per_language(language: str, expected: tuple[str, str]) -> None:
    assert _tray._tray_labels("Haitun", language) == expected


def test_english_tray_labels_have_no_cjk() -> None:
    open_label, quit_label = _tray._tray_labels("Haitun", "en-US")
    assert not any("\u4e00" <= ch <= "\u9fff" for ch in open_label + quit_label)


def test_default_language_is_zh_cn(tmp_path: Path) -> None:
    tray = _tray.GatewayTray("http://127.0.0.1:1", str(tmp_path / "icon.png"))
    assert tray._language == "zh-CN"


class _FakePystray(types.ModuleType):
    """Records the menu items instead of showing a tray."""

    def __init__(self) -> None:
        super().__init__("pystray")
        self.items: list[str] = []
        outer = self

        class MenuItem:
            def __init__(self, text: str, action: Any, default: bool = False) -> None:
                outer.items.append(text)

        class Menu:
            def __init__(self, *items: Any) -> None:
                self.items = items

        class Icon:
            def __init__(self, name: str, image: Any, title: str, menu: Any) -> None:
                self.title = title

            def run(self) -> None:
                return None

            def stop(self) -> None:
                return None

        self.MenuItem = MenuItem
        self.Menu = Menu
        self.Icon = Icon


@pytest.fixture
def icon_file(tmp_path: Path) -> str:
    path = str(tmp_path / "icon.png")
    PILImage.new("RGBA", (16, 16), (41, 98, 255, 255)).save(path, "PNG")
    return path


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("zh-CN", ["打开 Haitun", "退出"]),
        ("zh-TW", ["打開 Haitun", "退出"]),
        ("en-US", ["Open Haitun", "Quit"]),
    ],
)
def test_start_builds_menu_in_configured_language(
    monkeypatch: pytest.MonkeyPatch, icon_file: str, language: str, expected: list[str]
) -> None:
    fake = _FakePystray()
    monkeypatch.setitem(sys.modules, "pystray", fake)
    tray = _tray.GatewayTray("http://127.0.0.1:1", icon_file, app_name="Haitun", language=language)
    try:
        tray.start()
    finally:
        tray.stop()
    assert fake.items == expected


@pytest.mark.parametrize(
    ("language", "needle_ok"),
    [("zh-CN", True), ("zh-TW", True), ("en-US", False)],
)
def test_attention_notification_follows_language(
    monkeypatch: pytest.MonkeyPatch, icon_file: str, language: str, needle_ok: bool
) -> None:
    sent: list[tuple[str, str]] = []

    class _Icon:
        def notify(self, message: str, title: str) -> None:
            sent.append((message, title))

    monkeypatch.setattr(_tray, "pulse_tray_icon", lambda *args, **kwargs: None)
    tray = _tray.GatewayTray("http://127.0.0.1:1", icon_file, app_name="Haitun", language=language)
    tray._icon = _Icon()
    tray._normal_image = object()
    tray._highlight_image = object()
    tray.request_attention()
    assert len(sent) == 1
    message, title = sent[0]
    assert title == "Haitun"
    has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in message)
    assert has_cjk is needle_ok


class _FakeTray:
    """Stands in for ``GatewayTray`` in ``entry``; records what it was built with."""

    instances: ClassVar[list[_FakeTray]] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.args = args
        self.kwargs = kwargs
        _FakeTray.instances.append(self)

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def is_running(self) -> bool:
        return True

    def wait_stop(self) -> None:
        return None


class _FakeInstallerListener:
    """Never touches the real Windows named event."""

    def __init__(self, on_activate: Any) -> None:
        self.started = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        return None


@pytest.fixture
def fake_shell(monkeypatch: pytest.MonkeyPatch) -> type[_FakeTray]:
    _FakeTray.instances = []
    monkeypatch.setattr(entry, "GatewayTray", _FakeTray)
    monkeypatch.setattr(entry, "InstallerActivateListener", _FakeInstallerListener)
    return _FakeTray


def _ctx(tmp_path: Path, language: str) -> CoreContext:
    return cast(
        CoreContext,
        types.SimpleNamespace(addr="http://127.0.0.1:1", language=language, appdata_root=str(tmp_path)),
    )


@pytest.mark.parametrize("language", ["zh-CN", "zh-TW", "en-US"])
async def test_entry_passes_core_language_to_tray(
    fake_shell: type[_FakeTray], icon_file: str, tmp_path: Path, language: str
) -> None:
    gateway = entry.DesktopGateway(tray=True, icon=icon_file, app_name="Haitun")
    await gateway._serve_desktop_shell(_ctx(tmp_path, language), attention=AttentionHub())
    assert fake_shell.instances[0].kwargs["language"] == language


async def test_saved_preference_beats_startup_language_for_tray(
    fake_shell: type[_FakeTray], icon_file: str, tmp_path: Path
) -> None:
    """Saved zh-TW + ``--language en-US``: the tray matches what the SPA shows."""
    prefs = await UIPrefs.from_appdata(str(tmp_path))
    await prefs.set_language("zh-TW")
    gateway = entry.DesktopGateway(tray=True, icon=icon_file, app_name="Haitun")
    await gateway._serve_desktop_shell(_ctx(tmp_path, "en-US"), attention=AttentionHub())
    assert fake_shell.instances[0].kwargs["language"] == "zh-TW"


async def test_effective_language_is_one_rule_for_spa_and_tray(tmp_path: Path) -> None:
    """The route and the tray resolve through the same ``UIPrefs.effective_language``."""
    prefs = await UIPrefs.from_appdata(str(tmp_path))
    assert await prefs.effective_language("en-US") == "en-US"  # nothing saved: startup language
    assert await prefs.effective_language("") == "zh-CN"  # nothing at all: built-in default
    await prefs.set_language("zh-TW")
    assert await prefs.effective_language("en-US") == "zh-TW"  # saved preference wins

    app = web.Application()
    app["uiprefs"] = prefs
    app["language"] = "en-US"
    request = make_mocked_request("GET", "/ui/prefs/language", app=app)
    response = await _routes._get_language_pref(request)
    assert json.loads(response.text or "{}")["language"] == await prefs.effective_language("en-US")


async def test_saving_the_preference_does_not_touch_the_tray(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Live relabelling was removed on purpose: pystray has no thread-safe menu update.

    The tray language is fixed at startup, so the POST that stores the in-app language
    must not call into the tray at all, on this thread or on a worker thread.
    """
    monkeypatch.setenv("HAITUN_LANG", "zh-CN")
    hub = AttentionHub()
    tray = mock.MagicMock()
    hub.bind(tray=cast(Any, tray))
    app = web.Application()
    app["uiprefs"] = await UIPrefs.from_appdata(str(tmp_path))
    app["attention"] = hub

    async def _json(self: web.Request) -> dict[str, str]:
        return {"language": "en_US"}

    monkeypatch.setattr(web.Request, "json", _json)
    request = make_mocked_request("POST", "/ui/prefs/language", app=app)
    response = await _routes._set_language_pref(request)
    assert json.loads(response.text or "{}")["language"] == "en-US"
    # A worker thread, if the route spawned one, has to be done before we look.
    for thread in threading.enumerate():
        if thread.name.startswith("ui-"):
            await anyio.to_thread.run_sync(thread.join, 5)
    assert tray.mock_calls == []
