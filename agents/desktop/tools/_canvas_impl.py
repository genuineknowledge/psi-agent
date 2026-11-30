"""Private helper for the ``canvas`` toolset — a live Excalidraw canvas over MCP.

The ``canvas`` tool exposes ``mcp-excalidraw-server``'s native tools (element
CRUD, layout, screenshots, export/import, mermaid, snapshots …) through the
workspace's :mod:`_mcp` bridge so the agent can draw on and inspect a real,
interactive visual canvas.

Unlike the ``browser`` tool, the Excalidraw MCP server is **stdio-only**, and
the *stateful* part lives in a **separate canvas web server** it auto-starts on
``http://127.0.0.1:3000``. That canvas server is detached and long-lived, so the
drawing survives across the short-lived stdio connections :mod:`_mcp` opens per
call — we do not have to manage a persistent process ourselves the way the
browser tool does.

This module only builds the launch command and environment. Node.js / ``npm``
must be on PATH; the first call installs the ``mcp-excalidraw-server`` version
pinned in ``tools/helpers/package-lock.json`` (see :mod:`_helper_install`) and
boots the canvas server. Screenshots, image
export, and mermaid rendering additionally need an **open browser tab** at the
canvas URL (they render in the frontend) — the ``browser`` tool can open it.

Env knobs (all optional): ``CANVAS_MCP_PACKAGE`` (an unverified
``npx -y <value>`` instead of the pinned install), ``EXPRESS_SERVER_URL`` (default
``http://127.0.0.1:3000``), ``PORT`` / ``HOST``, ``ENABLE_CANVAS_SYNC`` (default
``true``), ``EXCALIDRAW_NO_AUTOSTART``, ``EXCALIDRAW_EXPORT_DIR`` (defaults to the
workspace dir so exported ``.excalidraw`` files land in the repo).
"""

from __future__ import annotations

import os

import _runtime_paths as _paths
from _helper_env import helper_env
from _helper_install import HelperInstallError, helper_command

# Binary name inside the pinned install. Launching it auto-starts the local canvas
# web server (127.0.0.1:3000) that actually holds the drawing state.
# ``CANVAS_MCP_PACKAGE`` overrides it with an unverified ``npx -y <value>``.
_MCP_BIN = "mcp-excalidraw-server"
_OVERRIDE_ENV = "CANVAS_MCP_PACKAGE"

# Default canvas web server URL — where the user opens a browser tab to watch the
# agent draw and to enable screenshot / image-export / mermaid rendering.
DEFAULT_CANVAS_URL = "http://127.0.0.1:3000"


class CanvasServerError(RuntimeError):
    """Raised when the Excalidraw MCP server cannot be launched (e.g. npm missing)."""


def build_command() -> list[str]:
    """Return the argv that launches the Excalidraw MCP server over stdio.

    Installs the pinned version on first use. The server needs no extra flags —
    it auto-starts the canvas web server unless ``EXCALIDRAW_NO_AUTOSTART`` is set.
    """
    try:
        return helper_command(_MCP_BIN, _OVERRIDE_ENV)
    except HelperInstallError as exc:
        raise CanvasServerError(str(exc)) from exc


def build_env() -> dict[str, str]:
    """Build the child environment for the stdio server.

    The MCP SDK replaces (does not merge) the child environment when one is
    provided, so the child would lose ``PATH`` and npm/proxy config on Windows if
    we passed only the Excalidraw knobs. We start from the allowlisted parent
    environment (:func:`_helper_env.helper_env`, which keeps those keys but not
    model API keys or ``PSI_*``). We only fill in the Excalidraw knobs when the
    user has not already set them (user env wins), and default the export
    directory to the workspace so ``.excalidraw`` exports land next to the
    user's files.
    """
    env = helper_env()
    env.setdefault("EXPRESS_SERVER_URL", DEFAULT_CANVAS_URL)
    env.setdefault("ENABLE_CANVAS_SYNC", "true")
    if not env.get("EXCALIDRAW_EXPORT_DIR"):
        env["EXCALIDRAW_EXPORT_DIR"] = _paths.workspace_dir()
    return env


def canvas_url() -> str:
    """The canvas web server URL the user should open in a browser."""
    return os.environ.get("EXPRESS_SERVER_URL", DEFAULT_CANVAS_URL).strip() or DEFAULT_CANVAS_URL
