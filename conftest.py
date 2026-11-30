"""Repo-root pytest guard: the test suites must never reach the user's OS keychain.

This file is at the repository root on purpose. Pytest's rootdir is this directory
(``pyproject.toml`` carries the pytest section), so a conftest here is loaded for **both**
test trees, ``tests/`` and ``agents/desktop/tests/``, and it is imported before any test
module is collected. A session-scoped fixture is too late: a test module that touches
``keyring`` at import time (or a fixture that runs first) would already have used the real
backend.

Code under test may load the real ``keyring`` library (``SecretStore`` / ``AuthStore`` do
whenever no fake is injected). On a developer machine that is the user's own Keychain or
Credential Manager, so a test that reaches it can read or overwrite a real credential, or
hang on an access prompt. The guard installs the fail backend in this process and exports
``PYTHON_KEYRING_BACKEND`` so every subprocess a test starts picks it too. ``fail.Keyring``
raises on every call. Tests that inject their own fake keyring are unaffected: an injected
object never goes through the library.

``tests/test_keyring_guard.py`` and ``agents/desktop/tests/test_keyring_guard_applies.py``
record the backend at *collection* time, which is what proves the ordering.
"""

from __future__ import annotations

import os

import keyring
import keyring.backends.fail
import keyring.core
import pytest
from loguru import logger

import psi_agent  # noqa: F401  # imported first so the enable below is not undone by its disable

KEYRING_BACKEND_ENV = "PYTHON_KEYRING_BACKEND"
FAIL_KEYRING_BACKEND = "keyring.backends.fail.Keyring"

_previous_env = os.environ.get(KEYRING_BACKEND_ENV)
_previous_backend = keyring.core._keyring_backend

os.environ[KEYRING_BACKEND_ENV] = FAIL_KEYRING_BACKEND
keyring.set_keyring(keyring.backends.fail.Keyring())


# The package disables its own logging for library users; tests assert on log lines.
logger.enable("psi_agent")


def pytest_unconfigure(config: pytest.Config) -> None:
    """Put the previous backend and variable back when the run ends."""
    del config
    if _previous_env is None:
        os.environ.pop(KEYRING_BACKEND_ENV, None)
    else:
        os.environ[KEYRING_BACKEND_ENV] = _previous_env
    keyring.core._keyring_backend = _previous_backend
