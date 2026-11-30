"""The suite must never reach the user's OS keychain.

The guard lives in the repository-root ``conftest.py`` and runs at import time, before any
test module is collected. These tests pin what it promises: the backend is already the fail
backend **at collection** (recorded below, before any test body or fixture ran, and before
any credential call), it raises on use, the environment variable reaches subprocesses, and an
injected fake keyring still works.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import anyio
import keyring
import keyring.backends.fail
import keyring.errors
import pytest

from conftest import FAIL_KEYRING_BACKEND, KEYRING_BACKEND_ENV
from psi_agent.gateway._secret_store import PROTECTION_FILE_OWNER_ONLY, PROTECTION_OS_KEYSTORE, SecretStore

# Recorded while this module is imported, i.e. during collection: no test body, no fixture
# and no credential call has run yet. If the guard only started at the first test, these
# would hold the platform backend.
BACKEND_AT_COLLECTION = type(keyring.get_keyring()).__module__
ENV_AT_COLLECTION = os.environ.get(KEYRING_BACKEND_ENV)


def _assert_fail_backend_before_touching_keyring() -> None:
    """Call this immediately before any statement that would use the real keyring library.

    The collection-time record proves the guard started early; this proves it is *still* in
    force at the moment of use. If something replaced the backend in between (another fixture,
    a test that forgot to restore it), the test fails here, before a credential call can reach
    a real keychain, instead of finding out from the call.
    """
    backend = keyring.get_keyring()
    assert isinstance(backend, keyring.backends.fail.Keyring), type(backend)
    assert os.environ.get(KEYRING_BACKEND_ENV) == FAIL_KEYRING_BACKEND


def test_backend_was_already_the_fail_backend_at_collection() -> None:
    assert BACKEND_AT_COLLECTION == "keyring.backends.fail"
    assert ENV_AT_COLLECTION == FAIL_KEYRING_BACKEND


def test_active_backend_is_the_fail_backend() -> None:
    assert isinstance(keyring.get_keyring(), keyring.backends.fail.Keyring)


def test_using_the_real_library_raises_instead_of_touching_a_keychain() -> None:
    _assert_fail_backend_before_touching_keyring()
    with pytest.raises(keyring.errors.NoKeyringError):
        keyring.get_password("psi-agent-guard-test", "nobody")
    _assert_fail_backend_before_touching_keyring()
    with pytest.raises(keyring.errors.NoKeyringError):
        keyring.set_password("psi-agent-guard-test", "nobody", "x")


def test_environment_variable_is_set_for_subprocesses() -> None:
    assert os.environ[KEYRING_BACKEND_ENV] == FAIL_KEYRING_BACKEND


@pytest.mark.anyio
async def test_a_subprocess_also_gets_the_fail_backend() -> None:
    """A fresh interpreter, started the way the suite starts ``psi-agent``, picks the fail backend."""
    _assert_fail_backend_before_touching_keyring()
    result = await anyio.run_process(
        [sys.executable, "-c", "import keyring; print(type(keyring.get_keyring()).__module__)"],
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert result.stdout.decode().strip() == "keyring.backends.fail"


@pytest.mark.anyio
async def test_an_injected_fake_keyring_still_works(tmp_path: Path) -> None:
    class _Fake:
        def __init__(self) -> None:
            self.data: dict[tuple[str, str], str] = {}

        def get_password(self, service: str, username: str) -> str | None:
            return self.data.get((service, username))

        def set_password(self, service: str, username: str, value: str) -> None:
            self.data[(service, username)] = value

        def delete_password(self, service: str, username: str) -> None:
            self.data.pop((service, username), None)

    fake = _Fake()
    _assert_fail_backend_before_touching_keyring()
    store = await SecretStore.from_appdata(str(tmp_path), keyring_mod=fake)

    assert await store.set_secret("ref", "value") is True
    assert await store.get_secret("ref") == "value"
    assert store.protection == PROTECTION_OS_KEYSTORE
    assert fake.data, "the value went to the injected fake, not to any real backend"


@pytest.mark.anyio
async def test_unconfigured_secret_store_cannot_reach_a_real_keychain(tmp_path: Path) -> None:
    """``keyring_mod=None`` means "use the library". Under the guard that degrades to the sidecar."""
    _assert_fail_backend_before_touching_keyring()
    store = await SecretStore.from_appdata(str(tmp_path))

    _assert_fail_backend_before_touching_keyring()
    assert await store.set_secret("ref", "value") is True
    assert store.protection == PROTECTION_FILE_OWNER_ONLY, "the library raised, so the sidecar was used"
