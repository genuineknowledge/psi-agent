"""scripts/_report.py: output helpers that keep file-derived text out of CI logs."""

from __future__ import annotations

import hashlib
import importlib
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))
report = importlib.import_module("_report")

# Real-shaped text is assembled at run time so this file carries no literal of that shape.
REAL_EMAIL = "zhangsan" + "@" + "company.cn"


def _digest(path: str) -> str:
    return hashlib.sha256(path.encode()).hexdigest()[:8]


def test_a_nested_path_keeps_its_top_level_directory_and_a_digest() -> None:
    assert report.redact_path("docs/guide/a.md") == f"docs/<redacted:{_digest('docs/guide/a.md')}>"


def test_a_root_level_file_is_digest_only() -> None:
    assert report.redact_path("pyproject.toml") == f"<redacted:{_digest('pyproject.toml')}>"


def test_the_wildcard_is_not_a_path() -> None:
    assert report.redact_path("*") == "*"


def test_a_top_level_name_that_could_be_an_identifier_is_not_shown() -> None:
    redacted = report.redact_path(f"{REAL_EMAIL}/x.md")
    assert redacted == f"<dir>/<redacted:{_digest(f'{REAL_EMAIL}/x.md')}>"
    assert REAL_EMAIL not in redacted


# Identifier-shaped names are assembled from parts: this file is scanned like any other.
SHAPED_TOP_LEVELS = [
    "135" + "5398" + "4512",  # a mobile number
    "ou_" + "7d8a6e2f4b1c9a3e5d7f",  # an id
    "a" * 17,  # a long token
    "git.prod." + "corp",  # a host name
]


@pytest.mark.parametrize("top", SHAPED_TOP_LEVELS)
def test_digit_runs_long_ids_and_hostnames_are_not_shown_as_a_directory(top: str) -> None:
    assert report.redact_path(f"{top}/x").startswith("<dir>/")


@pytest.mark.parametrize("top", ["docs", "src", ".github", "agents", "tests", "packaging"])
def test_ordinary_top_level_directories_are_shown(top: str) -> None:
    assert report.redact_path(f"{top}/x").startswith(f"{top}/<redacted:")


def test_a_control_character_cannot_reach_the_output() -> None:
    assert "\n" not in report.redact_path("docs/a\nsummary: 0\n.md")
    assert report.safe("a\x0bb") == "a\\x0bb"


def test_an_unencodable_path_still_redacts() -> None:
    assert report.redact_path("docs/\udcff.md").startswith("docs/<redacted:")
