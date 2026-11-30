"""The repository-root keyring guard also covers ``agents/desktop/tests``.

There is no conftest in this tree; the guard sits in the repository-root ``conftest.py``
(pytest's rootdir), which is loaded for every test tree. Recorded at collection, before any
credential call.
"""

from __future__ import annotations

import os

import keyring

BACKEND_AT_COLLECTION = type(keyring.get_keyring()).__module__
ENV_AT_COLLECTION = os.environ.get("PYTHON_KEYRING_BACKEND")


def test_the_fail_keyring_backend_is_active_for_the_desktop_pack_tests() -> None:
    assert BACKEND_AT_COLLECTION == "keyring.backends.fail"
    assert ENV_AT_COLLECTION == "keyring.backends.fail.Keyring"
