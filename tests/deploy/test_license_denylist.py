"""Gate the third-party license list: no AGPL / GPL / SSPL, no unknown license.

Same idea as ``test_pdf_license.py`` (PyMuPDF must not come back), generalized to
every entry in THIRD_PARTY_NOTICES.md. An entry that matches the denylist, or whose
license is unknown, fails unless ``packaging/license-exceptions.toml`` registers it
with a reason.

LGPL is not on the denylist: the spec names AGPL / GPL / SSPL. Whether the LGPL
packages are acceptable for redistribution is a legal question for the publisher
(docs/redistribution.md), not something a test decides.

The exception's ``license`` must equal the current value, so a dependency that
changes license falls out of its old exception. Exceptions that no longer match
any entry fail too, so the file cannot fill up with dead approvals.
"""

from __future__ import annotations

import importlib.util
import sys
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import check_license_exceptions
from _license_policy import (
    EXCEPTIONS,
    NOTICES,
    ExceptionsError,
    entries,
    load_exceptions,
    validate_exceptions,
    violations,
)
from _tracked_files import NoFilesFoundError
from _tracked_files import tracked_files as _list_files

REPO_ROOT = Path(__file__).resolve().parents[2]

ASSETS = REPO_ROOT / "packaging" / "assets-licenses.toml"
_SCRIPT = REPO_ROOT / "scripts" / "gen_third_party_notices.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("gen_third_party_notices", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gen = _load()


def _exceptions() -> list[dict[str, str]]:
    return load_exceptions(EXCEPTIONS)


def _notices(*rows: tuple[str, str, str]) -> Any:
    python = tuple(
        gen.PythonRow(n, "1.0", lic, "License", gen.SCOPE_RUNTIME, "uv.lock") for s, n, lic in rows if s == "python"
    )
    npm = tuple(gen.NpmRow(n, "1.0", lic) for s, n, lic in rows if s == "npm")
    assets = tuple(gen.AssetRow(n, "", "", lic) for s, n, lic in rows if s == "asset")
    return gen.Notices(python=python, npm=npm, assets=assets)


# ------------------------------------------------------------- the real repository


def test_repository_has_no_unregistered_denied_license() -> None:
    notices = gen.parse(NOTICES.read_text(encoding="utf-8"))
    assert notices.python and notices.npm and notices.assets, "THIRD_PARTY_NOTICES.md parsed to an empty table"
    unregistered, stale = violations(entries(notices), _exceptions())
    assert not unregistered, "denied or unknown licenses without an exception:\n" + "\n".join(map(str, unregistered))
    assert not stale, "exceptions that match no current entry:\n" + "\n".join(map(str, stale))


def test_pending_exceptions_stay_visible(capsys: pytest.CaptureFixture[str]) -> None:
    """Pending entries are not approvals: the CLI exits 3 for them and names each one.

    The publisher has ruled on every current entry, so there is none pending and the
    CLI must not exit 3. The 0 / 3 / 1 cases themselves are in
    ``tests/test_check_license_exceptions.py``.
    """
    code = check_license_exceptions.main([])
    out = capsys.readouterr().out
    assert code != 3, out
    assert out.count("PENDING  exceptions#") == 0, out


def _tracked_files() -> set[str]:
    # Via the shared helper (git ls-files, or the inventory's files in an unpacked
    # sdist), so this runs in an unpacked sdist too: there is no .git there, and
    # an sdist is exactly the artifact this gate exists to clear.
    # Not skipped when git is absent — a release gate that goes quiet on the
    # release artifact is no gate. The helper raises if it finds no files at all,
    # which keeps the reverse control below honest: were it to return an empty
    # set, "a made-up path is not tracked" would pass for the wrong reason.
    return set(_list_files(REPO_ROOT))


def test_an_empty_tree_raises_instead_of_reporting_no_tracked_files(tmp_path: Path) -> None:
    """The file list must never come back empty and silently pass this gate.

    Were it to return an empty set, ``test_asset_register_check_rejects_an_untracked_path``
    below would pass for the wrong reason (every path is absent from an empty set)
    and ``test_every_asset_entry_is_a_published_file`` would fail confusingly
    rather than saying the inventory is broken.
    """
    with pytest.raises(NoFilesFoundError):
        _list_files(tmp_path)


def test_every_asset_entry_is_a_published_file() -> None:
    """Each registered asset is a tracked file of this repository."""
    tracked = _tracked_files()
    assets = tomllib.loads(ASSETS.read_text(encoding="utf-8"))["asset"]
    assert assets
    missing = [a["path"] for a in assets if a["path"] not in tracked]
    assert not missing, f"assets-licenses.toml entries that are not tracked files: {missing}"


def test_asset_register_check_rejects_an_untracked_path() -> None:
    """Reverse control for the asset-register check: a made-up path is not in the tracked set."""
    assert "docs/assets/no-such-image.png" not in _tracked_files()


# ------------------------------------------------------------- the rule itself


@pytest.mark.parametrize(
    "license_text",
    [
        "AGPL-3.0-only",
        "GPL-3.0-or-later",
        "(MIT OR GPL-3.0-or-later)",
        "GNU Affero General Public License v3",
        "GNU General Public License v2 (GPLv2)",
        "SSPL-1.0",
        "unknown",
        "GPLv3",
        "GPLv2+",
        "AGPLv3",
        "SSPLv1",
        "gpl-3.0",
        "GNU GENERAL PUBLIC LICENSE",
    ],
)
def test_denied_license_without_exception_fails(license_text: str) -> None:
    """AGPL, GPL, SSPL and unknown fail when not registered."""
    unregistered, _ = violations(entries(_notices(("python", "bad", license_text))), [])
    assert [e.name for e in unregistered] == ["bad"]


@pytest.mark.parametrize(
    "license_text",
    [
        "MIT",
        "Apache-2.0",
        "LGPL-3.0-only",
        "LGPLv2+",
        "lgplv3",
        "GNU Lesser General Public License v3 (LGPLv3)",
        "MPL-2.0",
    ],
)
def test_allowed_license_passes(license_text: str) -> None:
    """Reverse control: the pattern must not catch MIT/Apache, nor LGPL (outside the denylist)."""
    unregistered, _ = violations(entries(_notices(("python", "ok", license_text))), [])
    assert unregistered == []


def test_registered_exception_passes() -> None:
    """The same AGPL entry passes once registered with a reason."""
    found = entries(_notices(("npm", "bad", "AGPL-3.0-only")))
    exc = [{"section": "npm", "name": "bad", "license": "AGPL-3.0-only", "reason": "approved by the publisher"}]
    assert violations(found, exc) == ([], [])


def test_exception_for_a_different_license_does_not_apply() -> None:
    """A package re-licensed from GPL to AGPL must not ride on the old exception."""
    found = entries(_notices(("npm", "bad", "AGPL-3.0-only")))
    exc = [{"section": "npm", "name": "bad", "license": "GPL-3.0-only", "reason": "approved for GPL"}]
    unregistered, stale = violations(found, exc)
    assert [e.name for e in unregistered] == ["bad"]
    assert stale == exc


def test_exception_without_reason_is_rejected() -> None:
    """The reason is checked when the file is loaded, before any record is compared."""
    with pytest.raises(ExceptionsError, match="'reason' is missing"):
        validate_exceptions([{"section": "npm", "name": "bad", "license": "AGPL-3.0-only", "reason": " "}])


def test_stale_exception_is_reported() -> None:
    exc = [{"section": "python", "name": "gone", "license": "unknown", "reason": "x"}]
    assert violations(entries(_notices(("python", "ok", "MIT"))), exc) == ([], exc)
