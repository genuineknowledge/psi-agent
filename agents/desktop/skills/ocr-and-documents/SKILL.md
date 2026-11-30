---
name: ocr-and-documents
description: "Extract text from PDFs, scans, and images. Two tiers: (1) fast, dependency-free text-LAYER extraction with PDFium (pypdfium2) — already a core dependency — for born-digital PDFs that already contain selectable text; and (2) high-accuracy OCR + structured layout (Markdown/JSON with headings, tables, math, reading order) via the external marker-pdf CLI (marker_single / marker) for scanned/image-only PDFs or when you need clean Markdown. LOAD whenever the user wants to pull text out of a PDF/scan/image, 'OCR this', convert a PDF to Markdown/text/JSON, extract tables or a specific page range from a document, or read a document that has no copy-pasteable text. Decision rule: try the PDFium text layer FIRST (instant, free, no models); only fall back to marker-pdf OCR when the text layer is empty/garbled (image-only scan) or the user needs layout-faithful Markdown/tables. pypdfium2 needs nothing extra; marker-pdf is a heavy external tool (PyTorch + Surya OCR model weights, optional GPU) installed on demand via pip — it is NOT a bundled dependency. Not for editing PDFs (see nano-pdf/document skills) — this skill only READS/extracts."
category: research
---

# OCR & Documents — extract text from PDFs / scans / images

Pull text out of documents. Two tiers, and **you almost always try tier 1 first**:

| Tier | Tool | Use when | Cost |
|------|------|----------|------|
| 1. Text layer | **PDFium** (`pypdfium2`) | Born-digital PDF that already has selectable text | Instant, free, already installed |
| 2. OCR + layout | **marker-pdf** CLI (`marker_single` / `marker`) | Scanned / image-only PDF, or you need clean Markdown / tables / reading order | Slow, needs PyTorch + model weights, installed on demand |

## Decision rule (read this first)

1. **Always probe the text layer first** with PDFium. It is instant, needs no models, and
   `pypdfium2` is already a **core dependency** of this capability pack — no install, no download.
2. **If the extracted text is non-empty and readable**, you are done. Do NOT invoke OCR — running
   marker-pdf on a PDF that already has a text layer just wastes minutes and GPU/CPU.
3. **Only fall back to marker-pdf OCR** when: the text layer is empty or garbled (image-only
   scan), OR the user explicitly wants layout-faithful **Markdown / JSON** (headings, tables, math,
   reading order), OR the input is an image (`.png`/`.jpg`) rather than a text PDF.

This skill only **reads / extracts** text. To *edit* a PDF's content, that is a different skill.

## Tier 1 — PDFium text layer (default, free, no models)

`pypdfium2` is a **core workspace dependency** (`pypdfium2>=5.0,<6` in `pyproject.toml`, and
bundled by nuitka/pyinstaller). Run it through the **`bash`** tool as a short Python script —
do **not** add any dependency and do **not** shell out to an external binary for this tier.

**Probe whether a PDF has a usable text layer, and extract it:**

```bash
python - "$PDF" <<'PY'
import sys, pypdfium2 as pdfium
doc = pdfium.PdfDocument(sys.argv[1])
parts = []
for index in range(len(doc)):
    page = doc[index]
    textpage = page.get_textpage()
    try:
        parts.append(textpage.get_text_range())  # plain reading-order text
    finally:
        textpage.close()
        page.close()
doc.close()
full = "\n".join(parts)
stripped = full.strip()
if len(stripped) < 20:
    # Almost no extractable text → image-only scan. Fall back to Tier 2 (marker-pdf OCR).
    print("__NO_TEXT_LAYER__")
else:
    print(full)
PY
```

- If the script prints `__NO_TEXT_LAYER__` (or the output is empty / obviously garbled), the PDF
  is an image-only scan → go to **Tier 2**.
- `textpage.get_text_range()` gives plain text in reading order. pypdfium2 does **not** expose
  block/word/HTML/dict modes; when you need coordinates, columns, or tables, go to **Tier 2**.
- **Specific pages only:** index directly, e.g. `doc[2]` for the third page. Page numbers here
  are **0-based**.
- **Tables:** PDFium has no built-in table detection; use Tier 2 (marker-pdf) or a dedicated
  table library, and verify the result against the source.
- **Images / rasterize a page** (e.g. to hand a single page to OCR): `pix = page.get_pixmap(dpi=300); pix.save("page.png")`.
- **Metadata:** `doc.metadata` (title/author/…), `doc.page_count`, `doc.get_toc()` for bookmarks.
- Always `doc.close()` when done.

## Tier 2 — marker-pdf OCR + layout (scans, or when you need Markdown)

[marker-pdf](https://github.com/datalab-to/marker) (datalab-to/marker) converts PDFs, images,
and Office files to clean **Markdown / JSON / HTML**, running a deep-learning pipeline (layout,
OCR via Surya, table & math recognition, reading order). Use it for **image-only scans** or when
the user wants layout-faithful output that a raw text dump can't give.

**This is an external CLI, NOT a workspace Python dependency.** marker-pdf pulls in **PyTorch +
several GB of Surya OCR model weights** — far too heavy to bundle. So this skill does **not** add
it to `pyproject.toml` and does **not** touch nuitka / pyinstaller. The agent runs it through the
**`bash`** tool, installing it **on demand** (same pattern as the `comfyui` / `codex` /
`nano-pdf`-style CLI-wrapper skills).

### Install on demand

```bash
# Fast check — skip the slow install if it's already there.
command -v marker_single >/dev/null 2>&1 || pipx install marker-pdf
# For non-PDF inputs (docx, pptx, xlsx, html, epub), install the extras instead:
#   pipx install "marker-pdf[full]"
```

- Needs **Python 3.10+ and PyTorch**. First real run also **downloads the Surya model weights**
  (hundreds of MB → a few GB) — expect a slow first invocation; cached afterwards.
- On a bare Linux base, pip may refuse to install into the system interpreter (PEP 668). Install
  into an isolated environment rather than overriding that guard — marker-pdf drags in PyTorch and
  several GB of weights, which is exactly what you do not want landing in a distro-managed
  `site-packages`. Use `pipx install marker-pdf` (it's a CLI tool, so pipx fits best and keeps
  `marker_single` on PATH), or `uv venv && uv pip install marker-pdf` and call the venv's
  `marker_single`. Do **not** override PEP 668 with pip's system-packages escape hatch: that guard
  exists because the distro package manager owns those files, and overwriting them can break
  system tools.
- Device auto-detects (GPU / CPU / Apple MPS). Force it with `TORCH_DEVICE=cuda` /
  `TORCH_DEVICE=cpu`. CPU works but is slow. On OOM, lower `--workers` (each worker peaks ~5 GB
  VRAM).

### Single file → Markdown

```bash
marker_single "$PDF" --output_format markdown --output_dir ./ocr_out
```

- `--output_format [markdown|json|html|chunks]` — default `markdown`. Use `json` when you need
  structured blocks (headings/tables/positions) programmatically.
- `--output_dir PATH` — where results are written (one subfolder per input, containing the
  `.md`/`.json` plus any extracted images).
- `--page_range "0,5-10,20"` — restrict to pages 0, 5–10, 20 (**0-based**). Great for large PDFs.
- `--force_ocr` — OCR the whole doc even if it has a (bad) text layer; also formats inline math.
  Only use when the existing text layer is wrong — it's much slower.
- `--disable_image_extraction` — skip pulling images out (smaller output).
- `--use_llm` — higher accuracy (merges cross-page tables, inline math, better tables) by calling
  an LLM. With Gemini it needs `GOOGLE_API_KEY`. Optional; costs API calls.
- There is **no `--languages` flag** in current marker; Surya OCR auto-handles languages. If you
  don't need OCR at all, tier 1 already covered you.

### Batch a whole folder

```bash
marker ./pdf_in --output_format markdown --output_dir ./md_out --workers 4
```

Same flags as `marker_single`, plus `--workers N`. Process a **whole directory in one command**
rather than looping file-by-file across turns (serial per-file OCR is slow and tends to stall long jobs).

### Python API (when you need the rendered object in-process)

```python
from marker.converters.pdf import PdfConverter
from marker.models import create_model_dict
from marker.output import text_from_rendered

converter = PdfConverter(artifact_dict=create_model_dict())
rendered = converter("FILEPATH")
text, _, images = text_from_rendered(rendered)
```

### Licensing note

marker's code is GPL and its model weights use a modified license; commercial self-hosting may
require a license per the project's README. Not legal advice — just flag it to the user if they're
using it commercially.

## Delivering results

- For a **short extraction**, print the text back in the reply.
- For a **long document or the generated Markdown/JSON file**, write it to a file and hand it to
  the user with a `[SEND:/abs/path/to/output.md]` marker so the channel delivers the file.
- **Never fabricate document content.** Every line you report must come from the actual PDFium
  output or marker-pdf result. If OCR is uncertain or a page failed, say so — don't guess at what
  a blurry scan said.

## Related skills

- **`data-text-processing`** — broader ETL / parsing once you have the text (CSV/JSON, dates,
  dataset merging, regex extraction). This skill is the *ingestion* front-end for scanned/PDF
  inputs feeding into that.
- **`document-report-authoring`** — *generating* polished Word/PPT/Excel reports (the reverse
  direction: data → document).
- **`image-understanding`** — when you want to *understand* an image's content (describe/answer
  questions), not transcribe its text verbatim.
