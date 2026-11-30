"""Build-time cloud-origin injection (no deployment hostname in the repo)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "gen_official_defaults.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("gen_official_defaults_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def generator(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    module = _load_script()
    monkeypatch.setattr(module, "DEFAULTS_FILE", tmp_path / "_official_defaults.json")
    monkeypatch.setattr(module, "SPA_ENV_FILE", tmp_path / ".env.production.local")
    return module


@pytest.mark.parametrize("raw", ["https://cloud.example.test/", "HTTPS://Cloud.Example.Test"])
def test_normalize_origin_accepts_origin_only(generator, raw: str) -> None:
    assert generator.normalize_origin(raw) == "https://cloud.example.test"


@pytest.mark.parametrize(
    "raw",
    ["", "cloud.example.test", "ftp://cloud.example.test", "https://cloud.example.test/path"],
)
def test_normalize_origin_rejects_non_origins(generator, raw: str) -> None:
    if raw == "":
        assert generator.normalize_origin(raw) == ""
        return
    with pytest.raises(ValueError):
        generator.normalize_origin(raw)


def test_write_defaults_injects_python_and_spa(generator) -> None:
    generator.write_defaults("https://cloud.example.test")

    defaults = json.loads(generator.DEFAULTS_FILE.read_text(encoding="utf-8"))
    assert defaults == {"cloud_origin": "https://cloud.example.test"}
    assert generator.SPA_ENV_FILE.read_text(encoding="utf-8") == (
        "VITE_CLOUD_BASE_URL=https://cloud.example.test/llm/v1\n"
    )


def test_write_defaults_empty_disables(generator) -> None:
    generator.write_defaults("")

    assert json.loads(generator.DEFAULTS_FILE.read_text(encoding="utf-8")) == {}
    assert generator.SPA_ENV_FILE.read_text(encoding="utf-8") == "VITE_CLOUD_BASE_URL=\n"
