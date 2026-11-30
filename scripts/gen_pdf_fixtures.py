#!/usr/bin/env python3
"""Generate the PDF fixtures used by ``tests/agents/test_pdf_ocr.py``.

The fixtures are committed so the test always parses the same bytes. Re-run this
script only when the fixture content genuinely needs to change:

    uv run python scripts/gen_pdf_fixtures.py

``matplotlib`` is already a runtime dependency; using it here avoids adding a
second PDF-writing library just for test data.
"""

# ruff: noqa: T201  —— CLI: stdout is the user interface.

from __future__ import annotations

from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
import numpy as np
from matplotlib.backends.backend_pdf import PdfPages

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "pdf"

_TEXT_PAGES = (
    "Page 1: quarterly revenue 2026",
    "Page 2: operating margin",
    "Page 3: appendix and notes",
)


def _new_figure(title: str) -> plt.Figure:
    figure = plt.figure(figsize=(6, 3), dpi=100)
    figure.text(0.08, 0.55, title, fontsize=16, family="DejaVu Sans")
    return figure


def _write_text_pdf(path: Path) -> None:
    with PdfPages(path, metadata={"CreationDate": None, "ModDate": None}) as pdf:
        for title in _TEXT_PAGES:
            figure = _new_figure(title)
            pdf.savefig(figure)
            plt.close(figure)


def _write_image_only_pdf(path: Path) -> None:
    rng = np.random.default_rng(20261026)
    with PdfPages(path, metadata={"CreationDate": None, "ModDate": None}) as pdf:
        for _ in range(2):
            figure = plt.figure(figsize=(4, 3), dpi=100)
            axis = figure.add_axes((0, 0, 1, 1))
            axis.imshow(rng.random((80, 80, 3)))
            axis.axis("off")
            pdf.savefig(figure)
            plt.close(figure)


def main() -> None:
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    _write_text_pdf(FIXTURE_DIR / "text-layer-3p.pdf")
    _write_image_only_pdf(FIXTURE_DIR / "image-only-2p.pdf")
    for path in sorted(FIXTURE_DIR.glob("*.pdf")):
        print(f"{path.relative_to(REPO_ROOT)}: {path.stat().st_size} bytes")


if __name__ == "__main__":
    main()
