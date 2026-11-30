"""scripts/check_wheel_matches_source.py and scripts/build_release_manifest.py.

Both run in the publish job, which holds the PyPI token, so they cannot be tried
on a real tag here. These tests build a throwaway git repository with a temp tag
and craft wheels against it. The scripts are not in a package, so they are
loaded by path.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[1]


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


cwm = _load("check_wheel_matches_source")
brm = _load("build_release_manifest")

PYPROJECT = """[tool.hatch.build.targets.wheel]
packages = ["src/psi_agent"]
exclude = [
    "src/psi_agent/**/AGENTS.md",
    "src/psi_agent/gateway/desktop/spa-v2",
]
"""

SOURCE = {
    "pyproject.toml": PYPROJECT,
    "uv.lock": "root lock\n",
    "src/psi_agent/__init__.py": "VERSION = 1\n",
    "src/psi_agent/cli.py": "def main():\n    return 0\n",
    "src/psi_agent/AGENTS.md": "not shipped\n",
    "src/psi_agent/_official_defaults.json": "{}\n",
    "src/psi_agent/gateway/desktop/spa-v2/package.json": "{}\n",
    "src/psi_agent/gateway/desktop/spa-v2/package-lock.json": '{"lock": 1}\n',
    "agents/desktop/systems/system.py": "SYSTEM = 1\n",
    "agents/desktop/tools/bash.py": "TOOL = 1\n",
    "agents/desktop/uv.lock": "pack lock\n",
}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.autocrlf=false", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for rel, text in SOURCE.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "release")
    _git(root, "tag", "v9.9.9")
    dist = root / "src/psi_agent/gateway/desktop/spa-v2/dist"
    (dist / "index.html").parent.mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_bytes(b"<html></html>")
    (dist / "assets").mkdir()
    (dist / "assets/app.js").write_bytes(b"console.log(1)\n")
    return root


def _wheel(path: Path, files: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
        zf.writestr("psi_agent-9.9.9.dist-info/METADATA", b"Name: psi-agent\n")
    return path


def _good_files() -> dict[str, bytes]:
    return {
        "psi_agent/__init__.py": SOURCE["src/psi_agent/__init__.py"].encode(),
        "psi_agent/cli.py": SOURCE["src/psi_agent/cli.py"].encode(),
        # Generated at build time: different bytes from the committed `{}` are fine.
        "psi_agent/_official_defaults.json": b'{"cloud_origin": "https://cloud.example"}\n',
        "psi_agent/gateway/desktop/spa-v2/dist/index.html": b"<html></html>\n",
    }


# --- check_wheel_matches_source ----------------------------------------------


def test_matching_wheel_passes(repo: Path, tmp_path: Path) -> None:
    wheel = _wheel(tmp_path / "ok.whl", _good_files())
    assert cwm.check(wheel, "v9.9.9", repo) == []
    assert cwm.main([str(wheel), "--ref", "v9.9.9", "--repo", str(repo)]) == 0


def test_one_byte_difference_fails_and_names_the_file(repo: Path, tmp_path: Path) -> None:
    files = _good_files()
    files["psi_agent/cli.py"] += b"#"
    problems = cwm.check(_wheel(tmp_path / "w.whl", files), "v9.9.9", repo)
    assert problems == ["differs from v9.9.9: psi_agent/cli.py"]


def test_crlf_build_is_a_difference(repo: Path, tmp_path: Path) -> None:
    # A wheel built from an autocrlf checkout is not the tagged source.
    files = _good_files()
    files["psi_agent/cli.py"] = files["psi_agent/cli.py"].replace(b"\n", b"\r\n")
    assert cwm.check(_wheel(tmp_path / "w.whl", files), "v9.9.9", repo) == ["differs from v9.9.9: psi_agent/cli.py"]


def test_missing_module_fails(repo: Path, tmp_path: Path) -> None:
    files = _good_files()
    del files["psi_agent/cli.py"]
    assert cwm.check(_wheel(tmp_path / "w.whl", files), "v9.9.9", repo) == ["missing from the wheel: psi_agent/cli.py"]


def test_file_not_in_source_and_not_generated_fails(repo: Path, tmp_path: Path) -> None:
    files = _good_files() | {"psi_agent/backdoor.py": b"x = 1\n"}
    problems = cwm.check(_wheel(tmp_path / "w.whl", files), "v9.9.9", repo)
    assert problems == ["not in v9.9.9 and not a known generated file: psi_agent/backdoor.py"]


def test_excluded_files_are_not_required(repo: Path, tmp_path: Path) -> None:
    # AGENTS.md and spa-v2 sources are excluded by pyproject: absent from the wheel is correct.
    assert cwm.check(_wheel(tmp_path / "w.whl", _good_files()), "v9.9.9", repo) == []


def test_generated_files_are_listed_with_their_producer() -> None:
    assert cwm.GENERATED
    assert all(producer for producer in cwm.GENERATED.values())


def test_unknown_ref_is_an_error(repo: Path, tmp_path: Path) -> None:
    wheel = _wheel(tmp_path / "w.whl", _good_files())
    assert cwm.main([str(wheel), "--ref", "v0.0.0-nope", "--repo", str(repo)]) == 1


def test_real_wheel_target_excludes_are_read() -> None:
    # Parsing only, on the working-tree text: an unpacked sdist has no git history to
    # ``git show`` from. The production path (``wheel_excludes``, tag bytes) is covered
    # by the throwaway-repository tests above and is deliberately not changed.
    text = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    assert "src/psi_agent/gateway/desktop/spa-v2" in cwm.parse_wheel_excludes(text)


def test_wheel_excludes_reads_the_committed_bytes_not_the_working_tree(repo: Path) -> None:
    """Reverse control: the production path must keep reading ``git show <ref>``."""
    committed = cwm.wheel_excludes(repo, "v9.9.9")
    (repo / "pyproject.toml").write_text('[tool.hatch.build.targets.wheel]\nexclude = ["only-in-worktree"]\n')
    assert cwm.wheel_excludes(repo, "v9.9.9") == committed
    assert "only-in-worktree" not in committed


# --- build_release_manifest --------------------------------------------------


def _dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "psi_agent-9.9.9-py3-none-any.whl").write_bytes(b"wheel bytes")
    (dist / "psi_agent-9.9.9.tar.gz").write_bytes(b"sdist bytes")
    return dist


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_manifest_records_tag_artifacts_locks_and_pack(repo: Path, tmp_path: Path) -> None:
    manifest = brm.build(_dist(tmp_path), "v9.9.9", repo)
    commit = subprocess.run(["git", "rev-parse", "v9.9.9"], cwd=repo, capture_output=True, text=True).stdout.strip()
    assert manifest["schema"] == 1
    assert manifest["tag"] == "v9.9.9"
    assert manifest["commit"] == commit
    assert manifest["artifacts"] == {
        "psi_agent-9.9.9-py3-none-any.whl": _sha(b"wheel bytes"),
        "psi_agent-9.9.9.tar.gz": _sha(b"sdist bytes"),
    }
    assert manifest["lockfiles"]["agents/desktop/uv.lock"] == _sha(b"pack lock\n")
    assert manifest["pack"] == {
        "root": "agents/desktop",
        "files": {
            "systems/system.py": _sha(b"SYSTEM = 1\n"),
            "tools/bash.py": _sha(b"TOOL = 1\n"),
            "uv.lock": _sha(b"pack lock\n"),
        },
    }
    assert manifest["frontend_dist"]["root"] == "src/psi_agent/gateway/desktop/spa-v2/dist"
    built = repo / manifest["frontend_dist"]["root"]
    assert manifest["frontend_dist"]["files"] == brm.frontend_dist_files(built)
    assert manifest["frontend_dist"]["files"]["index.html"] == _sha(b"<html></html>")
    assert manifest["frontend_dist"]["digest"] == brm.frontend_dist_digest(built)


def test_manifest_hashes_committed_bytes_not_the_checkout(repo: Path, tmp_path: Path) -> None:
    (repo / "agents/desktop/tools/bash.py").write_bytes(b"TOOL = 1\r\n")
    manifest = brm.build(_dist(tmp_path), "v9.9.9", repo)
    assert manifest["pack"]["files"]["tools/bash.py"] == _sha(b"TOOL = 1\n")


def test_manifest_embeds_test_record(repo: Path, tmp_path: Path) -> None:
    record = tmp_path / "coverage.json"
    record.write_text(json.dumps({"windows": {"passed": 1}, "macos": {"passed": 2}}), encoding="utf-8")
    manifest = brm.build(_dist(tmp_path), "v9.9.9", repo, record)
    assert manifest["tests"] == {"windows": {"passed": 1}, "macos": {"passed": 2}}


def test_frontend_dist_digest_is_stable_and_sees_a_byte_change(tmp_path: Path) -> None:
    first = tmp_path / "a"
    second = tmp_path / "b"
    for root in (first, second):
        (root / "assets").mkdir(parents=True)
        (root / "index.html").write_bytes(b"<html></html>")
        (root / "assets/app.js").write_bytes(b"console.log(1)\n")
    assert brm.frontend_dist_files(first) == brm.frontend_dist_files(second)
    assert brm.frontend_dist_digest(first) == brm.frontend_dist_digest(second)
    (second / "assets/app.js").write_bytes(b"console.log(2)\n")
    assert brm.frontend_dist_digest(first) != brm.frontend_dist_digest(second)


def test_missing_frontend_dist_fails(repo: Path, tmp_path: Path) -> None:
    built = repo / "src/psi_agent/gateway/desktop/spa-v2/dist"
    for path in sorted(built.rglob("*"), reverse=True):
        if path.is_file():
            path.unlink()
        else:
            path.rmdir()
    built.rmdir()
    assert (
        brm.main(
            ["--dist", str(_dist(tmp_path)), "--ref", "v9.9.9", "--repo", str(repo), "-o", str(tmp_path / "m.json")]
        )
        == 1
    )
    empty = tmp_path / "empty"
    empty.mkdir()
    assert brm.main(["--dist", str(empty), "--ref", "v9.9.9", "--repo", str(repo), "-o", str(tmp_path / "m.json")]) == 1


def test_manifest_file_uses_lf_and_is_read_by_check_bundle_contents(repo: Path, tmp_path: Path) -> None:
    out = tmp_path / "release-manifest.json"
    code = brm.main(["--dist", str(_dist(tmp_path)), "--ref", "v9.9.9", "--repo", str(repo), "-o", str(out)])
    assert code == 0
    assert b"\r\n" not in out.read_bytes()
    cbc = _load("check_bundle_contents")
    parsed = json.loads(out.read_text(encoding="utf-8"))
    assert cbc.manifest_pack_files(parsed) == parsed["pack"]["files"]
