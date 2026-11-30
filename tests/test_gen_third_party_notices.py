"""`scripts/gen_third_party_notices.py`: `--check` on the real tree, and the rules on a built tree.

The built tree is a temporary root holding the four inputs (two uv.lock files, the
npm lockfile, the asset register), so each rule can be shown failing without
touching the repository. The installed-metadata resolver is replaced by a fake;
nothing here goes to the network.

The script lives under `scripts/` and is not a package, so it is loaded by path.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = REPO_ROOT / "scripts" / "gen_third_party_notices.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("gen_third_party_notices", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


gen = _load()

_ROOT_LOCK = """\
version = 1

[[package]]
name = "demo"
source = {{ editable = "." }}
dependencies = [{deps}]

[package.optional-dependencies]
tray = [{{ name = "trayish" }}]

[package.dev-dependencies]
dev = [{{ name = "devtool" }}]
{extra}
[[package]]
name = "alpha"
version = "1.0"
source = {{ registry = "https://pypi.org/simple" }}

[[package]]
name = "trayish"
version = "0.1"
source = {{ registry = "https://pypi.org/simple" }}

[[package]]
name = "devtool"
version = "2.0"
source = {{ registry = "https://pypi.org/simple" }}
"""

_DESKTOP_LOCK = """\
version = 1

[[package]]
name = "demo-desktop"
source = { virtual = "." }
dependencies = [{ name = "alpha" }]

[[package]]
name = "alpha"
version = "1.0"
source = { registry = "https://pypi.org/simple" }
"""

_LICENSES = {
    ("alpha", "1.0"): ("MIT", "License-Expression"),
    ("trayish", "0.1"): ("LGPLv3", "License"),
    ("devtool", "2.0"): ("Apache-2.0", "classifier"),
    ("beta", "3.0"): ("BSD-3-Clause", "License-Expression"),
}


def _fake_installed(name: str, version: str) -> tuple[str, str] | None:
    return _LICENSES.get((name, version))


def _tree(tmp_path: Path, *, with_beta: bool = False) -> Path:
    extra = ""
    deps = '{ name = "alpha" }'
    if with_beta:
        deps += ', { name = "beta" }'
        extra = '\n[[package]]\nname = "beta"\nversion = "3.0"\nsource = { registry = "https://pypi.org/simple" }\n'
    (tmp_path / "uv.lock").write_text(_ROOT_LOCK.format(deps=deps, extra=extra), encoding="utf-8")
    (tmp_path / "agents" / "desktop").mkdir(parents=True)
    (tmp_path / "agents" / "desktop" / "uv.lock").write_text(_DESKTOP_LOCK, encoding="utf-8")
    npm = tmp_path / gen.NPM_LOCK
    npm.parent.mkdir(parents=True)
    npm.write_text(
        json.dumps(
            {
                "packages": {
                    "": {"name": "spa"},
                    "node_modules/react": {"version": "19.0.0", "license": "MIT"},
                    "node_modules/nolicense": {"version": "1.0.0"},
                    "node_modules/vite": {"version": "8.0.0", "license": "MIT", "dev": True},
                }
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "packaging").mkdir()
    (tmp_path / gen.ASSETS_TOML).write_text(
        '[[asset]]\npath = "logo.png"\nkind = "image"\nsource = "drawn here"\nlicense = "MIT"\n', encoding="utf-8"
    )
    return tmp_path


def _generate(root: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(gen, "_installed_license", _fake_installed)
    assert gen.main(["--offline"], root=root) == 0
    return (root / gen.OUTPUT).read_text(encoding="utf-8")


# ------------------------------------------------------------- the real tree


def test_checked_in_notices_are_current() -> None:
    """The checked-in THIRD_PARTY_NOTICES.md matches the lockfiles and asset register."""
    assert gen.main(["--check"]) == 0


# ------------------------------------------------------------- rules on a built tree


def test_generate_then_check_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _tree(tmp_path)
    _generate(root, monkeypatch)
    assert gen.main(["--check"], root=root) == 0


def test_check_fails_when_a_dependency_is_added_without_regenerating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Add a package to uv.lock, do not regenerate, --check fails."""
    root = _tree(tmp_path)
    _generate(root, monkeypatch)
    (root / "uv.lock").write_text(
        _ROOT_LOCK.format(
            deps='{ name = "alpha" }, { name = "beta" }',
            extra='\n[[package]]\nname = "beta"\nversion = "3.0"\nsource = { registry = "https://pypi.org/simple" }\n',
        ),
        encoding="utf-8",
    )
    assert gen.main(["--check"], root=root) == 1


def test_check_fails_when_the_asset_register_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _tree(tmp_path)
    _generate(root, monkeypatch)
    with (root / gen.ASSETS_TOML).open("a", encoding="utf-8") as f:
        f.write('\n[[asset]]\npath = "hero.jpg"\nkind = "image"\nsource = "?"\nlicense = "unknown"\n')
    assert gen.main(["--check"], root=root) == 1


def test_check_fails_on_a_hand_edit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _tree(tmp_path)
    text = _generate(root, monkeypatch)
    (root / gen.OUTPUT).write_text(
        text.replace("| react | 19.0.0 | MIT |", "| react | 19.0.0 | GPL |"), encoding="utf-8"
    )
    assert gen.main(["--check"], root=root) == 1


def test_check_tolerates_crlf_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """core.autocrlf=true on Windows turns the checked-in LF into CRLF; that is not staleness."""
    root = _tree(tmp_path)
    text = _generate(root, monkeypatch)
    (root / gen.OUTPUT).write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
    assert gen.main(["--check"], root=root) == 0


def test_missing_license_is_unknown_not_guessed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A package with no license data (and no network) is written as unknown."""
    root = _tree(tmp_path, with_beta=True)
    monkeypatch.setattr(gen, "_installed_license", lambda n, v: None if n == "beta" else _fake_installed(n, v))
    assert gen.main(["--offline"], root=root) == 0
    notices = gen.parse((root / gen.OUTPUT).read_text(encoding="utf-8"))
    beta = next(r for r in notices.python if r.name == "beta")
    assert (beta.license, beta.basis) == (gen.UNKNOWN, "-")
    nolicense = next(r for r in notices.npm if r.name == "nolicense")
    assert nolicense.license == gen.UNKNOWN


@pytest.mark.parametrize(
    ("expression", "field", "classifiers", "expected"),
    [
        ("MIT", "Apache-2.0", [], ("MIT", "License-Expression")),
        (None, "BSD-3-Clause", ["License :: OSI Approved :: MIT License"], ("BSD-3-Clause", "License")),
        (None, "UNKNOWN", ["License :: OSI Approved :: MIT License"], ("MIT License", "classifier")),
        (
            None,
            "BSD 3-Clause License\n\nCopyright (c) ...",
            ["License :: OSI Approved :: BSD License"],
            ("BSD License", "classifier"),
        ),
        (None, "UNKNOWN", [], (gen.UNKNOWN, "-")),
        (None, "", [], (gen.UNKNOWN, "-")),
        ("  ", None, [], (gen.UNKNOWN, "-")),
    ],
)
def test_pick_license_priority(
    expression: str | None, field: str | None, classifiers: list[str], expected: tuple[str, str]
) -> None:
    """The field order: expression > short License field > classifier > unknown."""
    assert gen.pick_license(expression, field, classifiers) == expected


def test_scope_separates_runtime_from_dev_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Extras are runtime (they ship with the extra); dev groups are dev-only."""
    notices = gen.parse(_generate(_tree(tmp_path), monkeypatch))
    scopes = {r.name: r.scope for r in notices.python}
    assert scopes == {"alpha": gen.SCOPE_RUNTIME, "trayish": gen.SCOPE_RUNTIME, "devtool": gen.SCOPE_DEV}
    locks = {r.name: r.locks for r in notices.python}
    assert locks["alpha"] == "uv.lock, agents/desktop/uv.lock"


def test_npm_dev_dependencies_are_excluded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    notices = gen.parse(_generate(_tree(tmp_path), monkeypatch))
    assert {r.name for r in notices.npm} == {"react", "nolicense"}


def test_recorded_value_wins_for_packages_not_installed_here(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The recorded value keeps output stable across platforms: it is used when this exact
    name==version is not installed here, so --check does not flip.

    An installed package at the locked version always wins over the recorded value; otherwise a hand
    edit to THIRD_PARTY_NOTICES.md would survive --check.
    """
    root = _tree(tmp_path)
    _generate(root, monkeypatch)
    monkeypatch.setattr(gen, "_installed_license", lambda n, v: None)
    assert gen.main(["--check"], root=root) == 0


# A hand-edited Python row must fail --check. The recorded value is only a fallback for packages not
# installed at the locked version; trusting it first would let someone relabel an AGPL package as MIT
# and pass both this check and tests/deploy/test_license_denylist.py.
def test_check_fails_on_a_hand_edited_python_license(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """--check fails after a Python row's license is edited by hand (package installed at the locked version)."""
    root = _tree(tmp_path)
    monkeypatch.setattr(gen, "_installed_license", _fake_installed)
    assert gen.main(["--offline"], root=root) == 0
    text = (root / gen.OUTPUT).read_text(encoding="utf-8")
    recorded = "| alpha | 1.0 | MIT | License-Expression |"
    assert recorded in text, text
    (root / gen.OUTPUT).write_text(
        text.replace(recorded, "| alpha | 1.0 | WTFPL | License-Expression |"), encoding="utf-8"
    )
    assert gen.main(["--check"], root=root) == 1


def test_render_parse_round_trip_with_pipe(tmp_path: Path) -> None:
    row = gen.PythonRow("p", "1", "MIT | Apache", "License", gen.SCOPE_RUNTIME, "uv.lock")
    notices = gen.Notices(python=(row,), npm=(), assets=())
    assert gen.parse(gen.render(notices)).python == (row,)


# ------------------------------------------------------------- every license value has a reviewable basis
# `evidence` is a `;`-separated list. Each part is one of:
#   - an https:// link,
#   - a file in this repository (a LICENSE, a generating script, a README, a decision record),
#   - `publisher-confirmed YYYY-MM-DD`, a dated publisher decision.
# A value other than unknown must rest on at least one link or file; a bare publisher confirmation only
# backs an entry whose license is unknown (the publisher accepted it, the repository cannot show more).

_PUBLISHER = re.compile(r"^publisher-confirmed \d{4}-\d{2}-\d{2}$")


def _evidence_problems(entry: dict[str, object], root: Path) -> list[str]:
    name = str(entry.get("path", "?"))
    raw = entry.get("evidence")
    if not isinstance(raw, str) or not raw.strip():
        return [f"{name}: evidence is missing or empty"]
    problems: list[str] = []
    checkable = 0
    for part in (p.strip() for p in raw.split(";")):
        if not part:
            problems.append(f"{name}: evidence has an empty item")
        elif part.startswith("https://") and len(part) > len("https://") and " " not in part:
            checkable += 1
        elif _PUBLISHER.match(part):
            continue
        elif (root / part).is_file():
            checkable += 1
        else:
            problems.append(
                f"{name}: evidence item {part!r} is not a link, a repository file or a dated publisher decision"
            )
    if str(entry.get("license", "")) != gen.UNKNOWN and not checkable:
        problems.append(f"{name}: license {entry.get('license')!r} rests on no link or repository file")
    return problems


def _register(root: Path = REPO_ROOT) -> list[dict[str, object]]:
    return tomllib.loads((root / gen.ASSETS_TOML).read_text(encoding="utf-8"))["asset"]


def test_every_asset_license_has_evidence() -> None:
    """Each entry in packaging/assets-licenses.toml names what its license value rests on."""
    entries = _register()
    assert entries, "the register must not be empty"
    problems = [problem for entry in entries for problem in _evidence_problems(entry, REPO_ROOT)]
    assert not problems, "\n".join(problems)


_GOOD = {"path": "x", "license": "MIT", "evidence": "LICENSE.md"}


@pytest.mark.parametrize(
    ("entry", "needle"),
    [
        ({"path": "x", "license": "MIT"}, "missing or empty"),
        ({"path": "x", "license": "MIT", "evidence": ""}, "missing or empty"),
        ({"path": "x", "license": "MIT", "evidence": "   "}, "missing or empty"),
        ({"path": "x", "license": "MIT", "evidence": 7}, "missing or empty"),
        ({"path": "x", "license": "MIT", "evidence": "docs/no/such/file.md"}, "not a link"),
        ({"path": "x", "license": "MIT", "evidence": "LICENSE.md;;"}, "empty item"),
        ({"path": "x", "license": "MIT", "evidence": "https://"}, "not a link"),
        ({"path": "x", "license": "unknown", "evidence": "publisher-confirmed"}, "not a link"),
        ({"path": "x", "license": "unknown", "evidence": "publisher-confirmed 2026-11"}, "not a link"),
        ({"path": "x", "license": "MIT", "evidence": "publisher-confirmed 2026-11-12"}, "rests on no link"),
    ],
    ids=[
        "no-field",
        "empty",
        "blank",
        "not-a-string",
        "missing-file",
        "empty-item",
        "bare-scheme",
        "publisher-without-date",
        "publisher-partial-date",
        "known-license-on-confirmation-only",
    ],
)
def test_evidence_check_rejects_bad_entries(entry: dict[str, object], needle: str) -> None:
    """Reverse control: the same check that passes the real register fails each way an entry can be hollow."""
    problems = _evidence_problems(entry, REPO_ROOT)
    assert problems
    assert any(needle in problem for problem in problems), problems


@pytest.mark.parametrize(
    "entry",
    [
        _GOOD,
        {"path": "x", "license": "MIT", "evidence": "https://example.org/LICENSE"},
        {"path": "x", "license": "unknown", "evidence": "publisher-confirmed 2026-11-12"},
        {
            "path": "x",
            "license": "unknown",
            "evidence": "publisher-confirmed 2026-11-12; packaging/license-exceptions.toml",
        },
    ],
    ids=["repo-file", "link", "unknown-confirmed", "unknown-confirmed-with-record"],
)
def test_evidence_check_accepts_each_valid_form(entry: dict[str, object]) -> None:
    assert _evidence_problems(entry, REPO_ROOT) == []


def test_every_register_entry_is_still_listed_in_the_notices() -> None:
    """The evidence field must not change what THIRD_PARTY_NOTICES.md shows: the check stays green."""
    assert gen.main(["--check"]) == 0
