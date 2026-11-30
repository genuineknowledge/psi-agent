"""Private helper: the environment handed to external Node helpers.

The browser and canvas tools launch third-party npm packages (Playwright MCP,
the Excalidraw MCP server). Inheriting ``dict(os.environ)`` whole would also
hand them every model API key, the cloud login token and the
``PSI_*`` paths of this process. A helper needs none of that.

:func:`helper_env` copies only what a Node child needs to start and reach the
network, plus each helper's own knobs. Anything else stays in this process.

The allowlist covers the keys whose loss broke helpers on Windows before
(``PATH`` and the npm / proxy configuration; see ``_canvas_impl.build_env``).
"""

from __future__ import annotations

import os
from collections.abc import Mapping

# Needed for any child process (and for node/npm to find their own files).
_PROCESS_KEYS = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "TMPDIR",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMDATA",
        "LANG",
        "LC_ALL",
        "TZ",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XDG_RUNTIME_DIR",
    }
)

# Network reachability: proxies and corporate CA bundles.
_NETWORK_KEYS = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "NODE_EXTRA_CA_CERTS"})

# Prefixes: npm configuration, and the helpers' own settings.
# ``NPM_CONFIG_`` may carry a registry URL. Tokens and auth material are
# install credentials and stay in this process: they are filtered below.
_PREFIXES = ("NPM_CONFIG_", "PLAYWRIGHT_", "EXCALIDRAW_")
_NPM_SECRET_MARKERS = ("TOKEN", "PASSWORD", "SECRET", "AUTH", "KEY")

# Individual helper settings that have no common prefix.
_HELPER_KEYS = frozenset({"EXPRESS_SERVER_URL", "ENABLE_CANVAS_SYNC", "PORT", "HOST"})


def _npm_credential(key: str) -> bool:
    """True for npm config that carries a credential rather than a registry URL."""
    upper = key.upper()
    if not upper.startswith("NPM_CONFIG_"):
        return False
    tail = upper.removeprefix("NPM_CONFIG_")
    return any(marker in tail for marker in _NPM_SECRET_MARKERS)


def _allowed(key: str) -> bool:
    # Windows env keys are case-insensitive and proxy variables are commonly
    # lower-case on POSIX, so compare upper-cased.
    upper = key.upper()
    if _npm_credential(key):
        return False
    return upper in _PROCESS_KEYS or upper in _NETWORK_KEYS or upper in _HELPER_KEYS or upper.startswith(_PREFIXES)


def helper_env(extra: Mapping[str, str] | None = None, *, source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the child environment for an external helper.

    Copies the allowlisted keys from *source* (default: this process's
    environment), then applies *extra* on top. *extra* is how a caller sets a
    helper knob; it wins over the inherited value.
    """
    parent = os.environ if source is None else source
    env = {key: value for key, value in parent.items() if _allowed(key)}
    if extra:
        env.update(extra)
    return env
