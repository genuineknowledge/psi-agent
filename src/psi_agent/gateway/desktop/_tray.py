"""System tray icon for Gateway. Left-click opens browser or restores webview; right-click shows menu."""

from __future__ import annotations

import contextlib
import threading
import webbrowser
from typing import Any

from loguru import logger

from psi_agent._extras import require
from psi_agent.gateway.desktop._attention import _make_highlight_image, pulse_tray_icon
from psi_agent.gateway.desktop._console_focus import activate_existing_console
from psi_agent.gateway.desktop._spa_shell import DEFAULT_APP_NAME
from psi_agent.i18n import DEFAULT_LANGUAGE, normalize_language, t


def _tray_labels(app_name: str, language: str) -> tuple[str, str]:
    """Return the (open, quit) menu labels for *language*."""
    return t("tray.open", language, app=app_name), t("tray.quit", language)


class GatewayTray:
    """System tray icon that provides quick access to Gateway Web Console.

    The menu and notification language is fixed when the tray is built. There is no
    live relabel (deliberate): pystray 0.19.5 updates the menu on the calling thread
    (macOS ``setMenu_``, Win32 ``DestroyMenu`` plus a new handle that the tray loop
    also reads), with no documented thread-safe dispatch, so a switch made in the app
    shows in the tray after a restart.
    """

    def __init__(
        self,
        url: str,
        icon_path: str,
        app_name: str = DEFAULT_APP_NAME,
        on_open: Any = None,
        language: str = DEFAULT_LANGUAGE,
    ) -> None:
        self._url = url
        self._icon_path = icon_path
        self._app_name = app_name
        self._on_open = on_open if on_open is not None else self._open_browser
        self._language = normalize_language(language)
        self._stop_event = threading.Event()
        self._icon: Any = None
        self._thread: threading.Thread | None = None
        self._normal_image: Any = None
        self._highlight_image: Any = None

    def start(self) -> None:
        """Start the system tray icon in a background daemon thread."""
        if self._thread is not None:
            raise RuntimeError("GatewayTray already started")

        pystray = require("pystray", "tray")
        Image = require("PIL.Image", "tray")  # noqa: N806

        try:
            image = Image.open(self._icon_path)
            self._normal_image = image
            self._highlight_image = _make_highlight_image(image)
        except Exception as e:
            logger.warning(f"Failed to load tray icon from {self._icon_path!r}: {e!r}")
            return

        try:
            open_label, quit_label = _tray_labels(self._app_name, self._language)
            menu = pystray.Menu(
                pystray.MenuItem(open_label, self._on_open, default=True),
                pystray.MenuItem(quit_label, self._quit),
            )
            self._icon = pystray.Icon("psi-agent", image, self._app_name, menu)
        except Exception as e:
            logger.warning(f"Failed to create tray icon: {e!r}")
            self._icon = None
            return

        self._thread = threading.Thread(target=self._icon.run, daemon=True)
        self._thread.start()
        logger.info("Gateway system tray icon started")

    def stop(self) -> None:
        """Stop the tray icon and wait for its thread to finish."""
        if self._icon is not None:
            with contextlib.suppress(Exception):
                self._icon.stop()
            self._icon = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2)
            self._thread = None
        logger.info("Gateway system tray icon stopped")

    def is_running(self) -> bool:
        """True if the tray icon thread is alive."""
        return self._thread is not None and self._thread.is_alive()

    def wait_stop(self) -> None:
        """Block (in a worker thread) until the user requests quit via the tray menu."""
        self._stop_event.wait()

    def request_attention(self) -> None:
        """Pulse tray icon (+ Windows balloon) to draw attention (best-effort)."""
        if self._icon is None or self._normal_image is None or self._highlight_image is None:
            return
        logger.info("Tray attention pulse starting")
        with contextlib.suppress(Exception):
            # Visible even when icon swap is hard to notice on Windows.
            self._icon.notify(t("tray.done", self._language), self._app_name)
        pulse_tray_icon(self._icon, self._normal_image, self._highlight_image)

    def _open_browser(self, icon: Any = None) -> None:
        # Prefer activating the live tab (same rule as haitun.exe second click).
        if activate_existing_console(self._app_name):
            return
        webbrowser.open(self._url)

    def _quit(self, icon: Any = None) -> None:
        self._stop_event.set()
