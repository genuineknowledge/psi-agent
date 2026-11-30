"""Installer second-click activate Event (Windows haitun.exe)."""

from __future__ import annotations

import ctypes
import sys
import time

import pytest

from psi_agent.gateway.desktop._installer_activate import (
    ACTIVATE_EVENT_NAME,
    InstallerActivateListener,
)


@pytest.mark.skipif(sys.platform != "win32", reason="named Event is Windows-only")
def test_activate_listener_invokes_callback() -> None:
    hits: list[int] = []
    listener = InstallerActivateListener(lambda: hits.append(1))
    listener.start()
    try:
        assert listener._event is not None
        windll = getattr(ctypes, "windll", None)
        assert windll is not None
        kernel32 = windll.kernel32
        # Open the same named Event the listener created, then signal it.
        handle = kernel32.OpenEventW(0x0002, False, ACTIVATE_EVENT_NAME)  # EVENT_MODIFY_STATE
        assert handle
        try:
            kernel32.SetEvent(handle)
        finally:
            kernel32.CloseHandle(handle)
        deadline = time.monotonic() + 2.0
        while not hits and time.monotonic() < deadline:
            time.sleep(0.05)
        assert hits == [1]
    finally:
        listener.stop()
