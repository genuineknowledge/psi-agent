"""Gate the PDF backend: PyMuPDF (AGPL) must not come back.

The product ships under MIT and PyMuPDF is AGPL; both packaging pipelines
bundle dependencies statically. This test fails if a change adds it to the
runtime dependency set or the packaging flags.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
# The tool lives under agents/*/tools/; gate every copy that exists so no pack
# can quietly reintroduce AGPL code. Enumerated rather than hardcoded so a
# fixed list cannot name a tree that is absent from the artifact.
#
# `glob` returns an empty set for a missing directory instead of raising, so an
# empty result would turn every assertion below into a no-op. The count is
# asserted in the test itself; do not replace that with an `exists()` skip.
PDF_TOOLS = tuple(sorted(REPO_ROOT.glob("agents/*/tools/_pdf_ocr.py")))
PACKAGING = (
    REPO_ROOT / ".github" / "workflows" / "pyinstaller.yml",
    REPO_ROOT / ".github" / "workflows" / "nuitka.yml",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_pyproject_uses_pypdfium2_not_pymupdf() -> None:
    project = tomllib.loads(_read(REPO_ROOT / "pyproject.toml"))["project"]
    extras = project["optional-dependencies"].values()
    dependencies = [item.lower() for group in (project["dependencies"], *extras) for item in group]
    assert any(item.startswith("pypdfium2") for item in dependencies)
    assert not any(item.startswith("pymupdf") for item in dependencies)


def test_packaging_collects_pypdfium2_binaries() -> None:
    for workflow in PACKAGING:
        text = _read(workflow)
        assert "pypdfium2" in text, f"{workflow} does not mention pypdfium2"
        # Flags, not comments: a comment may legitimately explain the old backend.
        assert not re.search(r"--(?:collect-submodules|collect-all|include-package)\s*=?\s*fitz\b", text), (
            f"{workflow} still collects fitz"
        )
        assert not re.search(r"--(?:collect-submodules|collect-all|include-package)\s*=?\s*pymupdf\b", text), (
            f"{workflow} still collects pymupdf"
        )


def test_pdf_tool_imports_pypdfium2() -> None:
    assert PDF_TOOLS, (
        "no pack _pdf_ocr.py found under agents/*/tools/ -- the glob matched nothing, so this gate would silently pass"
    )
    for tool in PDF_TOOLS:
        source = _read(tool)
        assert "import pypdfium2" in source, tool
        assert "import pymupdf" not in source, tool
        assert "import fitz" not in source, tool
