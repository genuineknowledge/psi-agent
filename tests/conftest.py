"""Suite-wide fixtures: short, unique socket locations and the deselection record.

Why ``sock_dir`` instead of ``tmp_path / "x.sock"``: AF_UNIX caps a socket path at
104 bytes on macOS (108 on Linux). ``tmp_path`` on macOS lives under
``/private/var/folders/<hash>/T/pytest-of-<user>/pytest-<n>/<test name>/``, which
is already past the limit for most test names, so binding fails with
``AF_UNIX path too long`` before the test reaches what it means to test. A
``mkdtemp`` under ``/tmp`` stays around 15 bytes no matter how long the test name is.

The keyring guard (never reach the user's OS keychain) is in the repository-root ``conftest.py``,
not here: that file also covers ``agents/desktop/tests`` and runs before collection.

Why ``sock_prefix``: ``runtime._manager._socket_path`` builds
``/tmp/{prefix}/{kind}/{id}.sock``. A fixed prefix makes every test (and every
``-n`` worker) share one directory; a random suffix gives each test its own.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tomllib
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests._socket_dir import short_socket_dir

# Environment variable naming a file that receives the node ids pytest deselected
# in this run (JSON list). CI sets it so ``scripts/coverage_report.py`` can report
# what each OS did not run: junit XML has no record of deselected items.
DESELECTED_REPORT_ENV = "PSI_DESELECTED_REPORT"

_deselected: list[str] = []

# Known per-platform failures, deselected here rather than by --deselect flags in
# ci.yml, so CI and a local `uv run pytest` skip exactly the same ids.
PLATFORM_EXCLUSIONS = Path(__file__).with_name("platform_exclusions.toml")
# Set to 1 to run the excluded ids anyway (e.g. to check whether one is fixed).
INCLUDE_EXCLUDED_ENV = "PSI_INCLUDE_PLATFORM_EXCLUSIONS"


def current_platform() -> str:
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    return "linux"


def platform_exclusions(platform: str, path: Path = PLATFORM_EXCLUSIONS) -> set[str]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return {entry["id"] for entry in data.get("exclusion", []) if entry["platform"] == platform}


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if os.environ.get(INCLUDE_EXCLUDED_ENV) == "1":
        return
    excluded = platform_exclusions(current_platform())
    if not excluded:
        return
    keep: list[pytest.Item] = []
    dropped: list[pytest.Item] = []
    for item in items:
        (dropped if item.nodeid in excluded else keep).append(item)
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = keep


def pytest_deselected(items: list[pytest.Item]) -> None:
    _deselected.extend(item.nodeid for item in items)


def pytest_sessionfinish(session: pytest.Session) -> None:
    target = os.environ.get(DESELECTED_REPORT_ENV)
    if not target:
        return
    with open(target, "w", encoding="utf-8") as fh:
        json.dump(sorted(set(_deselected)), fh, indent=0)


@pytest.fixture
def sock_dir() -> Iterator[str]:
    """A short, per-test location for socket addresses.

    POSIX: a fresh directory under ``/tmp``, removed after the test even if the
    test raised. Windows: a named-pipe prefix ``\\\\.\\pipe\\psi-<random>``.
    Build addresses with ``tests._socket_dir.socket_in``.
    """
    with short_socket_dir() as path:
        yield path


@pytest.fixture
def sock_prefix() -> Iterator[str]:
    """A per-test ``_prefix`` for the runtime managers' ``_socket_path``.

    On POSIX the managers create ``/tmp/{prefix}/...``; that tree is removed
    after the test.
    """
    prefix = f"psi-t-{uuid.uuid4().hex[:8]}"
    try:
        yield prefix
    finally:
        if sys.platform != "win32":
            shutil.rmtree(f"/tmp/{prefix}", ignore_errors=True)
