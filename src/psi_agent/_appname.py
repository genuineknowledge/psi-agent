"""Directory name of the default AppData root under the OS user-data directory."""

from __future__ import annotations

import os

APP_NAME_ENV = "PSI_APP_NAME"
DEFAULT_APP_NAME = "Haitun"


def appdata_dirname() -> str:
    """``PSI_APP_NAME`` if set, else ``DEFAULT_APP_NAME`` (kept for existing installs)."""
    return os.environ.get(APP_NAME_ENV, "").strip() or DEFAULT_APP_NAME
