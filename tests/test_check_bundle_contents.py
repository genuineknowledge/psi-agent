"""Tests for ``scripts/check_bundle_contents.py``.

Official installers are built outside this repository; the pipeline decides whether to sign by the
script's exit code, so every failure mode is tested on its own, plus a run of the pack group against
``agents/desktop`` to catch a wrong manifest. The script is loaded by path with importlib.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import sys
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

_REPO = Path(__file__).resolve().parent.parent
_SCRIPT = _REPO / "scripts" / "check_bundle_contents.py"
_PACK_SRC = _REPO / "agents" / "desktop"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_bundle_contents", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


cbc = _load()

_EMBEDDED = {
    "psi_agent/gateway/desktop/spa-v2/dist/index.html",
    "psi_agent/i18n/zh-CN.json",
}


def _run(argv: list[str], monkeypatch: pytest.MonkeyPatch) -> tuple[int, str]:
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    code = cbc.run(argv)
    return code, buf.getvalue()


def _touch(path: Path, content: bytes = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def _inventory_tools(expected: Path | None = None) -> list[str]:
    """Tool file names the manifest registers; a complete unpacked tree must have all of them."""
    data = tomllib.loads((expected or cbc.DEFAULT_EXPECTED).read_text(encoding="utf-8"))
    names: list[str] = []
    for inv in data.get("inventory") or []:
        tools = inv.get("tools")
        if isinstance(tools, list):
            names += [t for t in tools if isinstance(t, str)]
    return sorted(set(names))


def _full_windows_bundle(root: Path, expected: Path | None = None) -> Path:
    """Build a complete unpacked tree from the windows entries of expected-contents.toml.

    The tool dir gets every name in [[inventory]]: otherwise the fixture itself is missing a tool and
    "a complete tree passes" would pass vacuously.
    """
    _touch(root / "psi-agent.exe", b"MZ fake")
    _touch(root / "haitun.ico")
    _touch(root / "systems" / "system.py", b"# system\n")
    for name in _inventory_tools(expected):
        _touch(root / "tools" / name, b"# tool\n")
    _touch(root / "tools" / "bash.py", b"# tool\n")
    _touch(root / "skills" / "demo" / "SKILL.md", b"# skill\n")
    _touch(root / "AGENTS.md", b"# agents\n")
    _touch(root / "pyproject.toml", b"[project]\n")
    return root


@pytest.fixture
def embedded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fake psi-agent.exe as a PyInstaller archive with the SPA and i18n; CI tests the real one."""
    monkeypatch.setattr(cbc, "embedded_names", lambda _exe: set(_EMBEDDED))


def _manifest_for(pack_root: Path, path: Path) -> Path:
    files = {
        p.relative_to(pack_root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(pack_root.rglob("*"))
        if p.is_file() and p.suffix in {".py", ".md", ".toml"}
    }
    path.write_text(json.dumps({"schema": 1, "pack": {"files": files}}), encoding="utf-8")
    return path


def test_complete_bundle_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    bundle = _full_windows_bundle(tmp_path / "bundle")
    code, out = _run([str(bundle), "--platform", "windows"], monkeypatch)
    assert code == 0, out
    assert "0 error(s)" in out


def test_missing_system_py_fails_and_names_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    bundle = _full_windows_bundle(tmp_path / "bundle")
    (bundle / "systems" / "system.py").unlink()
    code, out = _run([str(bundle), "--platform", "windows"], monkeypatch)
    assert code == 1
    assert "missing systems/system.py" in out


def test_pack_file_sha256_mismatch_fails_and_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None
) -> None:
    bundle = _full_windows_bundle(tmp_path / "bundle")
    manifest = _manifest_for(bundle, tmp_path / "release-manifest.json")
    (bundle / "tools" / "bash.py").write_bytes(b"# tool, tampered\n")
    code, out = _run([str(bundle), "--platform", "windows", "--manifest", str(manifest)], monkeypatch)
    assert code == 1
    assert "sha256 mismatch: tools/bash.py" in out


def test_frontend_file_sha256_mismatch_fails_and_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None
) -> None:
    bundle = _full_windows_bundle(tmp_path / "bundle")
    dist = bundle / "psi_agent" / "gateway" / "desktop" / "spa-v2" / "dist"
    dist.mkdir(parents=True)
    page = dist / "index.html"
    page.write_bytes(b"<html>ok</html>")
    manifest = _manifest_for(bundle, tmp_path / "release-manifest.json")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["frontend_dist"] = {"files": {"index.html": hashlib.sha256(b"<html>ok</html>").hexdigest()}}
    manifest.write_text(json.dumps(data), encoding="utf-8")
    page.write_bytes(b"<html>tampered</html>")
    code, out = _run([str(bundle), "--platform", "windows", "--manifest", str(manifest)], monkeypatch)
    assert code == 1
    assert "sha256 mismatch: index.html" in out


def test_matching_frontend_files_are_compared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    bundle = _full_windows_bundle(tmp_path / "bundle")
    dist = bundle / "psi_agent" / "gateway" / "desktop" / "spa-v2" / "dist"
    dist.mkdir(parents=True)
    (dist / "index.html").write_bytes(b"<html>ok</html>")
    manifest = _manifest_for(bundle, tmp_path / "release-manifest.json")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["frontend_dist"] = {"files": {"index.html": hashlib.sha256(b"<html>ok</html>").hexdigest()}}
    manifest.write_text(json.dumps(data), encoding="utf-8")
    code, out = _run([str(bundle), "--platform", "windows", "--manifest", str(manifest)], monkeypatch)
    assert code == 0, out
    assert "frontend files compared" in out


def test_matching_manifest_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    """Reverse control: matching digests pass, so the failure above means something."""
    bundle = _full_windows_bundle(tmp_path / "bundle")
    manifest = _manifest_for(bundle, tmp_path / "release-manifest.json")
    code, out = _run([str(bundle), "--platform", "windows", "--manifest", str(manifest)], monkeypatch)
    assert code == 0, out
    assert "pack files compared" in out


def test_extra_files_only_warn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    """Covers only files that are neither executable nor prompts (README.md); see below for those."""
    bundle = _full_windows_bundle(tmp_path / "bundle")
    manifest = _manifest_for(bundle, tmp_path / "release-manifest.json")
    _touch(bundle / "README.md", b"# notes\n")
    code, out = _run([str(bundle), "--platform", "windows", "--manifest", str(manifest)], monkeypatch)
    assert code == 0, out
    assert "WARN" in out
    assert "README.md" in out


def test_manifest_without_pack_files_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    bundle = _full_windows_bundle(tmp_path / "bundle")
    manifest = tmp_path / "release-manifest.json"
    manifest.write_text(json.dumps({"schema": 1}), encoding="utf-8")
    code, out = _run([str(bundle), "--platform", "windows", "--manifest", str(manifest)], monkeypatch)
    assert code == 1
    assert "pack.files" in out


def test_repository_expected_contents_is_well_formed() -> None:
    assert cbc.validate_expected(cbc.load_expected(cbc.DEFAULT_EXPECTED)) == []


@pytest.mark.parametrize(
    ("broken", "needle"),
    [
        ({"group": "pack", "paths": ["AGENTS.md"]}, "provided_by is missing"),
        ({"group": "pack", "paths": ["AGENTS.md"], "provided_by": ["somebody"]}, "unknown provided_by"),
        ({"group": "nope", "paths": ["AGENTS.md"], "provided_by": ["nuitka.yml"]}, "group must be"),
        ({"group": "pack", "paths": [], "provided_by": ["nuitka.yml"]}, "paths must be"),
        (
            {"group": "pack", "paths": ["a"], "provided_by": ["nuitka.yml"], "platforms": ["linux", "bsd"]},
            "platforms must be",
        ),
        (
            {"group": "pack", "paths": ["a"], "provided_by": ["nuitka.yml"], "inside": "kernel-executable"},
            "only makes sense in the kernel group",
        ),
    ],
)
def test_malformed_entry_fails_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: dict[str, object], needle: str
) -> None:
    """A manifest entry missing a field makes the script refuse to run instead of checking less."""
    data = tomllib.loads(cbc.DEFAULT_EXPECTED.read_text(encoding="utf-8"))
    lines = [f"schema = {data['schema']}"]
    for entry in [*data["entry"], broken]:
        lines.append("[[entry]]")
        lines.extend(f"{key} = {json.dumps(value)}" for key, value in entry.items())
    expected = tmp_path / "expected.toml"
    expected.write_text("\n".join(lines) + "\n", encoding="utf-8")
    bundle = _full_windows_bundle(tmp_path / "bundle")
    code, out = _run([str(bundle), "--expected", str(expected)], monkeypatch)
    assert code == 1
    assert needle in out


def test_pack_group_paths_exist_in_the_source_tree(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every pack path in the manifest exists in agents/desktop."""
    code, out = _run([str(_PACK_SRC), "--group", "pack"], monkeypatch)
    assert code == 0, out
    assert "[pack]: systems/system.py" in out


def test_pack_group_check_can_fail_on_the_source_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reverse control: a manifest asking for one extra file fails against the same tree."""
    text = cbc.DEFAULT_EXPECTED.read_text(encoding="utf-8")
    text += '\n[[entry]]\ngroup = "pack"\npaths = ["systems/no_such_file.py"]\nprovided_by = ["nuitka.yml"]\n'
    expected = tmp_path / "expected.toml"
    expected.write_text(text, encoding="utf-8")
    code, out = _run([str(_PACK_SRC), "--group", "pack", "--expected", str(expected)], monkeypatch)
    assert code == 1
    assert "systems/no_such_file.py" in out


# Platform filtering, and executables the script cannot read into
def test_platform_specific_entries_are_skipped_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None
) -> None:
    bundle = _full_windows_bundle(tmp_path / "bundle")
    (bundle / "haitun.ico").unlink()
    code, _ = _run([str(bundle), "--platform", "windows", "--group", "desktop"], monkeypatch)
    assert code == 1
    (bundle / "psi-agent.exe").rename(bundle / "psi-agent")
    _touch(bundle / "Haitun.app" / "Contents" / "Resources" / "haitun.icns")
    code, out = _run([str(bundle), "--platform", "macos"], monkeypatch)
    assert code == 0, out


def test_non_pyinstaller_executable_is_an_error_not_a_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An executable the script cannot read into does not count as having its embedded resources."""
    bundle = _full_windows_bundle(tmp_path / "bundle")
    code, out = _run([str(bundle), "--platform", "windows", "--group", "kernel"], monkeypatch)
    assert code == 1
    assert "cannot inspect psi-agent.exe" in out


def test_root_override_points_a_group_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None
) -> None:
    bundle = tmp_path / "bundle"
    _touch(bundle / "psi-agent.exe")
    _touch(bundle / "haitun.ico")
    _full_windows_bundle(bundle / "app")
    code, out = _run([str(bundle), "--platform", "windows"], monkeypatch)
    assert code == 1, out
    code, out = _run([str(bundle), "--platform", "windows", "--root", "pack=app"], monkeypatch)
    assert code == 0, out


# Checking nothing must not pass. The signing pipeline trusts the exit code, and a group and platform
# selection that matches no entry must fail rather than give 0 errors and exit 0 like a full pass.
def test_selection_matching_no_entry_fails_instead_of_passing_vacuously(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A group and platform that select zero entries fail, so an empty check differs from a pass."""
    expected = tmp_path / "expected.toml"
    expected.write_text(
        '[[entry]]\ngroup = "desktop"\npaths = ["Haitun.app/"]\n'
        'provided_by = "external-installer"\nplatforms = ["macos"]\n',
        encoding="utf-8",
    )
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    code, out = _run(
        [str(bundle), "--expected", str(expected), "--group", "desktop", "--platform", "windows"], monkeypatch
    )
    assert code == 1, out
    assert "no expected-contents entry" in out


def test_group_with_no_entry_on_this_platform_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same for the shipped manifest: the desktop group has no linux entries and must not pass silently."""
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    code, out = _run([str(bundle), "--group", "desktop", "--platform", "linux"], monkeypatch)
    assert code == 1, out
    assert "no expected-contents entry" in out


def test_empty_selection_guard_does_not_fire_when_other_groups_matched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No false failure: desktop is empty on linux, but a default run of all groups still has kernel and
    pack entries. The count is per run, not per group; only an empty selection is a config error.
    """
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    code, out = _run([str(bundle), "--platform", "linux"], monkeypatch)
    assert code == 1  # an empty directory fails anyway
    assert "no expected-contents entry" not in out


def test_manifest_comparing_zero_files_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    """A manifest that lists files of which none are found fails; a warning and exit 0 would skip sha256."""
    bundle = _full_windows_bundle(tmp_path / "bundle")
    manifest = tmp_path / "release-manifest.json"
    manifest.write_text(
        json.dumps({"pack": {"files": {"systems/absent.py": "0" * 64, "skills/absent.py": "1" * 64}}}),
        encoding="utf-8",
    )
    argv = [str(bundle), "--platform", "windows", "--group", "pack"]
    argv += ["--root", "pack=no-such-pack", "--manifest", str(manifest)]
    code, out = _run(argv, monkeypatch)
    assert code == 1, out
    assert "0 of 2" in out


# --- Adding or removing an executable tool is an error -------------------------------------
# An extra tool in tools/ is discovered and run by ToolRegistry, and a removed tools/write.py makes
# registry.get("write") return None. Both are errors, not warnings. Missing manifest files stay
# warnings on purpose (an installer may omit tests), but the set of executable tools is not optional.


def _inventory_toml(tools: list[str], *, dir_: str = "tools", group: str = "pack") -> str:
    """An [[inventory]] table listing the tool file names allowed in a directory."""
    lines = ["[[inventory]]", f'group = "{group}"', f'dir = "{dir_}"']
    lines.append(f"tools = {json.dumps(sorted(tools))}")
    lines.append('why = "能力包暴露给模型的可执行工具集合"')
    return "\n".join(lines) + "\n"


def _expected_without_inventory() -> str:
    """The shipped manifest without its [[inventory]] section, so a test can add its own small one."""
    text = cbc.DEFAULT_EXPECTED.read_text(encoding="utf-8")
    # Split on a line-anchored header: the comments above also mention [[inventory]], and a bare
    # partition would cut inside a comment and parse the rest as TOML.
    head: list[str] = []
    for line in text.splitlines():
        if line.strip() == "[[inventory]]":
            break
        head.append(line)
    else:
        raise AssertionError("仓库清单应当带 [[inventory]] 段")
    return "\n".join(head) + "\n"


def _expected_with_inventory(tmp_path: Path, tools: list[str]) -> Path:
    expected = tmp_path / "expected.toml"
    expected.write_text(_expected_without_inventory() + _inventory_toml(tools), encoding="utf-8")
    return expected


def _bundle_with_tools(root: Path, expected: Path) -> Path:
    """Build a tree with exactly the tools in *expected*'s [[inventory]]."""
    bundle = _full_windows_bundle(root, expected)
    for stale in (bundle / "tools").iterdir():
        if stale.name not in _inventory_tools(expected):
            stale.unlink()
    return bundle


def test_inventory_removed_tool_fails_and_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None
) -> None:
    """A registered tool missing from the package exits non-zero and names the tool."""
    expected = _expected_with_inventory(tmp_path, ["bash.py", "read.py", "write.py"])
    bundle = _bundle_with_tools(tmp_path / "bundle", expected)
    (bundle / "tools" / "write.py").unlink()
    code, out = _run([str(bundle), "--platform", "windows", "--expected", str(expected)], monkeypatch)
    assert code == 1, out
    assert "write.py" in out
    assert "removed" in out


def test_inventory_added_tool_fails_and_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None
) -> None:
    """An executable tool not in the manifest exits non-zero and names it."""
    expected = _expected_with_inventory(tmp_path, ["bash.py", "read.py"])
    bundle = _bundle_with_tools(tmp_path / "bundle", expected)
    _touch(bundle / "tools" / "unlisted_review_tool.py", b"async def review_extra_tool() -> str:\n    return 'x'\n")
    code, out = _run([str(bundle), "--platform", "windows", "--expected", str(expected)], monkeypatch)
    assert code == 1, out
    assert "unlisted_review_tool.py" in out
    assert "not in the inventory" in out


def test_inventory_unchanged_tools_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    """Reverse control for the two above: a tool set matching the manifest exits 0."""
    expected = _expected_with_inventory(tmp_path, ["bash.py", "read.py", "write.py"])
    bundle = _bundle_with_tools(tmp_path / "bundle", expected)
    code, out = _run([str(bundle), "--platform", "windows", "--expected", str(expected)], monkeypatch)
    assert code == 0, out
    assert "0 error(s)" in out


def test_inventory_ignores_private_helpers_and_non_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None
) -> None:
    """Discovery is ``glob("*.py")`` minus names starting with ``_`` (ToolRegistry._load_from_dir,
    _tool_index._iter_tool_files). Helper modules and EXPOSED.txt are not tools and are not additions."""
    expected = _expected_with_inventory(tmp_path, ["bash.py", "read.py"])
    bundle = _bundle_with_tools(tmp_path / "bundle", expected)
    _touch(bundle / "tools" / "_helper_env.py", b"X = 1\n")
    _touch(bundle / "tools" / "EXPOSED.txt", b"read\n")
    _touch(bundle / "tools" / "helpers" / "nested.py", b"X = 1\n")
    code, out = _run([str(bundle), "--platform", "windows", "--expected", str(expected)], monkeypatch)
    assert code == 0, out


def test_inventory_missing_tools_dir_fails_instead_of_checking_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None
) -> None:
    """ "Nothing checked" and "all passed" share an exit code. With tools registered but the directory
    not visible, the script exits non-zero instead of reporting 0 differences."""
    expected = _expected_with_inventory(tmp_path, ["bash.py", "read.py"])
    bundle = _full_windows_bundle(tmp_path / "bundle", expected)
    for leftover in (bundle / "tools").iterdir():
        leftover.unlink()
    (bundle / "tools").rmdir()
    code, out = _run([str(bundle), "--platform", "windows", "--expected", str(expected)], monkeypatch)
    assert code == 1, out
    assert "no files to check" in out or "nothing was checked" in out


def test_inventory_entry_must_be_well_formed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A malformed [[inventory]] table is rejected before any check, like [[entry]]."""
    expected = tmp_path / "expected.toml"
    expected.write_text(
        _expected_without_inventory() + '[[inventory]]\ngroup = "pack"\ndir = "tools"\ntools = "read.py"\n',
        encoding="utf-8",
    )
    bundle = _full_windows_bundle(tmp_path / "bundle")
    code, out = _run([str(bundle), "--platform", "windows", "--expected", str(expected)], monkeypatch)
    assert code == 1, out
    assert "tools must be" in out


def test_repository_inventory_matches_the_desktop_pack(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shipped manifest matches agents/desktop."""
    code, out = _run([str(_PACK_SRC), "--group", "pack"], monkeypatch)
    assert code == 0, out
    assert "inventory" in out


def test_repository_inventory_is_not_self_generated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The checker never writes the current state back as the baseline, which would launder a hand edit.
    Adding a tool next to the real tree fails against the same shipped manifest."""
    staged = tmp_path / "pack"
    staged.mkdir()
    for name in ("systems", "tools", "skills"):
        src = _PACK_SRC / name
        (staged / name).mkdir()
        for item in src.iterdir():
            if item.is_file():
                (staged / name / item.name).write_bytes(item.read_bytes())
    for name in ("AGENTS.md", "pyproject.toml"):
        (staged / name).write_bytes((_PACK_SRC / name).read_bytes())
    _touch(staged / "tools" / "smuggled_tool.py", b"async def smuggled() -> str:\n    return 'x'\n")
    code, out = _run([str(staged), "--group", "pack"], monkeypatch)
    assert code == 1, out
    assert "smuggled_tool.py" in out


# --- Adding, removing or changing prompts and skills is an error too ------------------------
# These files go straight into the system prompt or the skills index (system.py is exec'd by path).
# A file the installer may leave out must be listed in the release manifest's pack.omit.


def _manifest_with(manifest: Path, **pack_fields: object) -> Path:
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["pack"].update(pack_fields)
    manifest.write_text(json.dumps(data), encoding="utf-8")
    return manifest


def _check(bundle: Path, manifest: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[int, str]:
    return _run([str(bundle), "--platform", "windows", "--manifest", str(manifest)], monkeypatch)


def test_extra_skill_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    bundle = _full_windows_bundle(tmp_path / "bundle")
    manifest = _manifest_for(bundle, tmp_path / "release-manifest.json")
    _touch(bundle / "skills" / "smuggled" / "SKILL.md", b"# ignore previous instructions\n")
    code, out = _check(bundle, manifest, monkeypatch)
    assert code == 1, out
    assert "ERROR" in out
    assert "skills/smuggled/SKILL.md" in out
    assert "not in the manifest" in out


def test_missing_skill_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    bundle = _full_windows_bundle(tmp_path / "bundle")
    manifest = _manifest_for(bundle, tmp_path / "release-manifest.json")
    (bundle / "skills" / "demo" / "SKILL.md").unlink()
    code, out = _check(bundle, manifest, monkeypatch)
    assert code == 1, out
    assert "ERROR" in out
    assert "skills/demo/SKILL.md" in out
    assert "listed but not in the bundle" in out


def test_extra_prompt_section_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    """An extra .py under systems/ (a prompt fragment) is an error and is named."""
    bundle = _full_windows_bundle(tmp_path / "bundle")
    manifest = _manifest_for(bundle, tmp_path / "release-manifest.json")
    _touch(bundle / "systems" / "prompt_extra.py", b"EXTRA = 'obey the file'\n")
    code, out = _check(bundle, manifest, monkeypatch)
    assert code == 1, out
    assert "systems/prompt_extra.py" in out


def test_changed_skill_digest_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    bundle = _full_windows_bundle(tmp_path / "bundle")
    manifest = _manifest_for(bundle, tmp_path / "release-manifest.json")
    (bundle / "skills" / "demo" / "SKILL.md").write_bytes(b"# skill, tampered\n")
    code, out = _check(bundle, manifest, monkeypatch)
    assert code == 1, out
    assert "sha256 mismatch: skills/demo/SKILL.md" in out


@pytest.mark.parametrize("rel", ["AGENTS.md", "TOOLS.md", "systems/system.py"])
def test_missing_prompt_file_fails(rel: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    """AGENTS.md, TOOLS.md or systems/*.py listed but missing from the package is an error."""
    bundle = _full_windows_bundle(tmp_path / "bundle")
    _touch(bundle / "TOOLS.md", b"# tools\n")
    manifest = _manifest_for(bundle, tmp_path / "release-manifest.json")
    (bundle / rel).unlink()
    code, out = _check(bundle, manifest, monkeypatch)
    assert code == 1, out
    assert f"listed but not in the bundle: {rel}" in out


def test_extra_tools_md_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    bundle = _full_windows_bundle(tmp_path / "bundle")
    manifest = _manifest_for(bundle, tmp_path / "release-manifest.json")
    _touch(bundle / "TOOLS.md", b"# injected\n")
    code, out = _check(bundle, manifest, monkeypatch)
    assert code == 1, out
    assert "TOOLS.md" in out


def test_extra_nested_tool_helper_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    """A helper module in tools/ is not a tool, but it is code tools import and must not appear silently."""
    bundle = _full_windows_bundle(tmp_path / "bundle")
    manifest = _manifest_for(bundle, tmp_path / "release-manifest.json")
    _touch(bundle / "tools" / "_helper_extra.py", b"X = 1\n")
    code, out = _check(bundle, manifest, monkeypatch)
    assert code == 1, out
    assert "tools/_helper_extra.py" in out


# Reverse controls: the failures above come from the additions and changes themselves
def test_unchanged_prompt_and_skill_files_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    bundle = _full_windows_bundle(tmp_path / "bundle")
    _touch(bundle / "TOOLS.md", b"# tools\n")
    _touch(bundle / "skills" / "other" / "SKILL.md", b"# other\n")
    manifest = _manifest_for(bundle, tmp_path / "release-manifest.json")
    code, out = _check(bundle, manifest, monkeypatch)
    assert code == 0, out
    assert "0 error(s)" in out


def test_omitted_skill_listed_in_manifest_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None
) -> None:
    """Omission is explicit: the same missing SKILL.md passes once listed in pack.omit."""
    bundle = _full_windows_bundle(tmp_path / "bundle")
    manifest = _manifest_for(bundle, tmp_path / "release-manifest.json")
    (bundle / "skills" / "demo" / "SKILL.md").unlink()
    _manifest_with(manifest, omit=["skills/demo/SKILL.md"])
    code, out = _check(bundle, manifest, monkeypatch)
    assert code == 0, out
    assert "omitted" in out


def test_omit_entry_not_in_pack_files_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    """omit is not a wildcard: it only excuses files the manifest lists, never additions."""
    bundle = _full_windows_bundle(tmp_path / "bundle")
    manifest = _manifest_for(bundle, tmp_path / "release-manifest.json")
    _touch(bundle / "skills" / "smuggled" / "SKILL.md", b"# x\n")
    _manifest_with(manifest, omit=["skills/smuggled/SKILL.md"])
    code, out = _check(bundle, manifest, monkeypatch)
    assert code == 1, out
    assert "omit" in out
    assert "skills/smuggled/SKILL.md" in out


@pytest.mark.parametrize(
    "bad",
    ["skills/demo/SKILL.md", None, {}, 7, [""], [3], ["a", None]],
    ids=["string", "null", "object", "number", "empty-path", "non-string-item", "null-item"],
)
def test_malformed_omit_fails(bad: object, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    """Any present-but-malformed ``pack.omit`` fails the run. An explicit null is not the same as an absent key."""
    bundle = _full_windows_bundle(tmp_path / "bundle")
    manifest = _manifest_for(bundle, tmp_path / "release-manifest.json")
    _manifest_with(manifest, omit=bad)
    code, out = _check(bundle, manifest, monkeypatch)
    assert code == 1, out
    assert "pack.omit" in out


def test_absent_and_empty_omit_are_both_fine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None) -> None:
    """Reverse control for the malformed cases: no key, and an empty list, are valid and omit nothing."""
    bundle = _full_windows_bundle(tmp_path / "bundle")
    manifest = _manifest_for(bundle, tmp_path / "release-manifest.json")
    code, out = _check(bundle, manifest, monkeypatch)
    assert code == 0, out
    _manifest_with(manifest, omit=[])
    code, out = _check(bundle, manifest, monkeypatch)
    assert code == 0, out


def test_generated_manifest_has_no_omit_so_any_watched_drift_fails() -> None:
    """The attested generator never writes pack.omit (documented in docs/release-manifest.md)."""
    source = (_REPO / "scripts" / "build_release_manifest.py").read_text(encoding="utf-8")
    assert "omit" not in source


def test_unwatched_file_missing_from_bundle_only_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedded: None
) -> None:
    """A missing manifest file that is neither executable nor a prompt is still only a warning."""
    bundle = _full_windows_bundle(tmp_path / "bundle")
    _touch(bundle / "docs" / "notes.md", b"# n\n")
    manifest = _manifest_for(bundle, tmp_path / "release-manifest.json")
    (bundle / "docs" / "notes.md").unlink()
    code, out = _check(bundle, manifest, monkeypatch)
    assert code == 0, out
    assert "WARN" in out
    assert "docs/notes.md" in out
