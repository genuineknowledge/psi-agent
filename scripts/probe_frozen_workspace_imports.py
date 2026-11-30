"""Import, inside a frozen bundle, every external module the desktop workspace
needs at load time, and report which ones are missing.

The flags and the build log can both look right while the binary still cannot import a
module; only running inside the binary shows it. The list is measured rather than
derived from a static scan, which would be mostly false positives. ``ALLOWED_MISSING``
records the measured exceptions and why each is fine.

Usage::

    python scripts/probe_frozen_workspace_imports.py --list           # from source
    python scripts/probe_frozen_workspace_imports.py --collect-flags  # flags for the probe build

Frozen, it exits 1 when a module is missing.
"""

# ruff: noqa: T201  This is a CLI script; stdout is its output channel.

from __future__ import annotations

import argparse
import os
import shlex
import sys

# External modules the workspace imports at **module level** (no guard); a missing
# one is a load-time failure. The same-named check in this directory verifies them
# on the source side -- this script only tries them one by one inside the frozen
# environment.
REQUIRED = (
    # Fusion Memory's storage layer. It has no
    # references in src/, so --collect-submodules psi_agent does not cover it, and
    # without it the ingest chain breaks all the same.
    "sqlite3",
    # Speech transcription (tools/_xfyun_stt.py). Same as above: an unguarded
    # module-level import.
    "wave",
    # Kernel side: what the desktop pack's systems/system.py imports.
    "psi_agent",
    "psi_agent.compaction",
    "psi_agent.display",
    "psi_agent.runtime_context",
    "psi_agent.session",
    "psi_agent.tools",
    # PDF tool (tools/_pdf_ocr.py). Import alone does not load the bundled
    # pdfium binary, so probe() additionally renders a page in _smoke_pypdfium2.
    "pypdfium2",
)

# Measured absent but **not** a failure, with the reason for each.
ALLOWED_MISSING = {
    "fcntl": "POSIX-only; the Windows side takes the msvcrt branch",
    # What is missing is the dist-info metadata, not the module itself
    # (--collect-submodules does not carry metadata), and tools/github.py imports it
    # lazily with a friendly "not installed" fallback.
    "pygount": "only the dist-info metadata is missing; the call site has a fallback path",
}


def _force_utf8_output() -> None:
    """Switch stdout/stderr to UTF-8.

    Stdout on windows-latest is
    cp1252/cp936, so any non-encodable character makes **the check itself** raise
    UnicodeEncodeError and exit 1 -- a red build over a perfectly good artifact
    (see the cp1252 case in tests/test_gen_legal_html.py). This probe runs on the
    packaging job's Windows runner, so the same hole is directly underfoot.

    stderr needs it too, not just stdout. If only stdout were switched, a failure
    message printed to stderr could raise UnicodeEncodeError a second time under
    cp1252, and the real cause (empty flags) would be buried under an encoding
    traceback.

    Kept even though this script's own output is now ASCII: the module names and
    paths it interpolates come from the environment, so a non-ASCII path would
    reintroduce exactly the failure above.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def _minimal_pdf() -> bytes:
    """A one-page, empty PDF — enough to force PDFium to load and render."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def _smoke_pypdfium2() -> str:
    """Open + render with the frozen binary. Returns ``""`` on success."""
    try:
        import io  # noqa: PLC0415 — import here so a missing module is reported, not fatal

        import pypdfium2 as pdfium  # noqa: PLC0415 — same reason

        document = pdfium.PdfDocument(io.BytesIO(_minimal_pdf()))
        try:
            page = document[0]
            try:
                bitmap = page.render(scale=1.0)
                try:
                    if bitmap.width <= 0 or bitmap.height <= 0:
                        return "render returned an empty bitmap"
                finally:
                    bitmap.close()
            finally:
                page.close()
        finally:
            document.close()
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return ""


def probe() -> int:
    _force_utf8_output()
    missing: list[str] = []
    for name in REQUIRED:
        try:
            __import__(name)
        # Catch Exception rather than ImportError: for cases like pygount what is
        # missing is the package metadata, which raises PackageNotFoundError --
        # catching only ImportError would miss that whole class of gap.
        except Exception as exc:
            missing.append(f"{name}  ({type(exc).__name__}: {exc})")
        else:
            print(f"OK      {name}")

    pdf_failure = _smoke_pypdfium2()
    if pdf_failure:
        missing.append(f"pypdfium2 render  ({pdf_failure})")
    else:
        print("OK      pypdfium2 render")
    frozen = getattr(sys, "frozen", False)
    print(f"\nProbe environment: frozen={frozen}, {len(REQUIRED)} modules, {len(missing)} missing")
    if not frozen:
        print(
            "::warning::Not running inside a frozen environment -- this only shows the "
            "source environment works; it is not a conclusion about the artifact"
        )
    for entry in missing:
        print(f"::error::{entry} is not available inside the bundle")
    if missing:
        print(
            f"\n{len(missing)} module(s) cannot be imported once packed into the exe. "
            f"The matching features fail silently after installation. "
            f"Fix: add --hidden-import or --collect-submodules to PYINSTALLER_COMMON_FLAGS."
        )
        return 1
    print("Artifact-level pass: every module imports inside the frozen environment.")
    return 0


def collect_flags(raw: str) -> str:
    """``PYINSTALLER_COMMON_FLAGS`` minus artifact naming/output path and ``--add-data``.

    The probe has to match the main artifact exactly on *which modules got
    collected*, so not one collection flag is touched; only the artifact naming and
    the frontend assets are things the probe does not need. Stripped token by token
    rather than by regex: an ``--add-data`` value contains paths and colons, and a
    regex very easily eats something else along with it.

    Lives in this script rather than in the workflow's ``run:`` block because a YAML
    block scalar cannot hold column-0 multi-line Python -- the inlined version made
    the whole workflow fail to parse.
    """
    tokens = raw.split()
    kept: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in {"--add-data", "--name", "--distpath"}:
            index += 2  # skip the value along with the flag
            continue
        if token == "--onefile":
            index += 1
            continue
        kept.append(token)
        index += 1
    return shlex.join(kept)


def main(argv: list[str] | None = None) -> int:
    # Switch before branching: the `--collect-flags` failure path prints a
    # non-ASCII message too, and it never reaches probe().
    _force_utf8_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="print the list only; do not import")
    parser.add_argument(
        "--collect-flags",
        action="store_true",
        help="print PYINSTALLER_COMMON_FLAGS minus artifact naming and --add-data",
    )
    args = parser.parse_args(argv)
    if args.list:
        for name in REQUIRED:
            print(name)
        return 0
    if args.collect_flags:
        raw = os.environ.get("PYINSTALLER_COMMON_FLAGS", "")
        if not raw:
            # The "→" is deliberate and load-bearing: this message is the payload of
            # test_collect_flags_error_survives_cp1252_stderr, which proves stderr was
            # switched to UTF-8. The character has to be outside cp1252, not merely
            # non-ASCII -- cp1252 covers an em-dash, accented letters and the like, so
            # those encode fine and would leave the test green with the switch removed.
            # U+2192 has no cp1252 mapping, which is the codec the test pins. Keep it.
            print(
                "::error::PYINSTALLER_COMMON_FLAGS is empty → the probe would build with "
                "a different set of flags than the main artifact",
                file=sys.stderr,
            )
            return 1
        print(collect_flags(raw))
        return 0
    return probe()


if __name__ == "__main__":
    sys.exit(main())
