"""Synthetic workbooks for the spreadsheet-preview browser replay.

Everything is generated from literals with ``zipfile`` in memory; no sample is
downloaded or checked in as a binary.

``build_hostile_xlsx`` carries the prototype-pollution trigger the pinned SheetJS
guards against: a threaded comment whose ``ref`` is ``__proto__``. When the library
inserts that comment it looks the cell up as ``sheet[ref]``; with ``ref="__proto__"``
that resolves to the sheet object's prototype, and the comment array is then written
as ``proto.c``, so the property lands on ``Object.prototype`` and every object in the
page gains a ``c`` member. A patched build rejects ``__proto__`` as an invalid cell
reference and drops the comment, leaving the prototype untouched. The trigger rides
the drawer's exact call (``XLSX.read(bytes, {type:'array'})`` followed by
``sheet_to_json(sheet, {header:1})``); no extra read option is required.

The two worksheets are named ``__proto__`` and ``constructor`` and the first carries a
visible marker cell, so a test can tell the workbook parsed into real tables rather
than failing early.

``build_ordinary_xlsx`` is the control: a small plain workbook with no special names
and no comments, so a test can show its harness does see a rendered table when nothing
is wrong.
"""

from __future__ import annotations

import io
import zipfile
from xml.sax.saxutils import escape

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"

# The relationship type SheetJS matches to decide a part is a threaded-comment part,
# and the namespace of the part itself.
TCMNT_REL = "http://schemas.microsoft.com/office/2017/10/relationships/threadedComment"
TCMNT_NS = "http://schemas.microsoft.com/office/spreadsheetml/2018/threadedcomments"

# The comment's cell reference. ``__proto__`` is what turns a normal comment insertion
# into a write against ``Object.prototype`` (the comment list lands as ``proto.c``).
HOSTILE_REF = "__proto__"


def _zip(parts: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in parts.items():
            archive.writestr(name, '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + body)
    return buffer.getvalue()


def _content_types(sheets: int) -> str:
    overrides = [
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
    ]
    overrides += [
        f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for i in range(1, sheets + 1)
    ]
    return (
        f'<Types xmlns="{CT_NS}">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>' + "".join(overrides) + "</Types>"
    )


def _root_rels() -> str:
    return (
        f'<Relationships xmlns="{PKG_REL_NS}">'
        f'<Relationship Id="rId1" Type="{REL_NS}/officeDocument" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )


def _workbook(names: list[str]) -> str:
    sheets = "".join(
        f'<sheet name="{escape(name)}" sheetId="{i}" r:id="rId{i}"/>' for i, name in enumerate(names, start=1)
    )
    return f'<workbook xmlns="{MAIN_NS}" xmlns:r="{REL_NS}"><sheets>{sheets}</sheets></workbook>'


def _workbook_rels(sheets: int) -> str:
    sheet_rels = "".join(
        f'<Relationship Id="rId{i}" Type="{REL_NS}/worksheet" Target="worksheets/sheet{i}.xml"/>'
        for i in range(1, sheets + 1)
    )
    return f'<Relationships xmlns="{PKG_REL_NS}">{sheet_rels}</Relationships>'


def _sheet(rows: list[list[str]]) -> str:
    """Each cell goes in as an inline string."""
    body = []
    for r, row in enumerate(rows, start=1):
        cells = []
        for c, value in enumerate(row):
            ref = f"{chr(ord('A') + c)}{r}"
            cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{escape(value)}</t></is></c>')
        body.append(f'<row r="{r}">{"".join(cells)}</row>')
    return f'<worksheet xmlns="{MAIN_NS}"><sheetData>{"".join(body)}</sheetData></worksheet>'


def _sheet_rels_with_threaded_comment() -> str:
    return (
        f'<Relationships xmlns="{PKG_REL_NS}">'
        f'<Relationship Id="rId1" Type="{TCMNT_REL}" Target="../threadedComments/threadedComment1.xml"/>'
        "</Relationships>"
    )


def _threaded_comment() -> str:
    return (
        f'<ThreadedComments xmlns="{TCMNT_NS}">'
        f'<threadedComment ref="{escape(HOSTILE_REF)}" dT="2024-01-01T00:00:00Z" personId="p1" '
        'id="{11111111-1111-1111-1111-111111111111}">'
        "<text>polluted</text></threadedComment>"
        "</ThreadedComments>"
    )


def build_hostile_xlsx() -> bytes:
    """A workbook whose threaded comment pollutes ``Object.prototype`` on a vulnerable build."""
    sheet1 = _sheet([["hostile-marker", "__proto__"]])
    sheet2 = _sheet([["constructor", "prototype"]])
    parts = {
        "[Content_Types].xml": _content_types(2),
        "_rels/.rels": _root_rels(),
        "xl/workbook.xml": _workbook(["__proto__", "constructor"]),
        "xl/_rels/workbook.xml.rels": _workbook_rels(2),
        "xl/worksheets/sheet1.xml": sheet1,
        "xl/worksheets/sheet2.xml": sheet2,
        "xl/worksheets/_rels/sheet1.xml.rels": _sheet_rels_with_threaded_comment(),
        "xl/threadedComments/threadedComment1.xml": _threaded_comment(),
    }
    return _zip(parts)


def build_ordinary_xlsx() -> bytes:
    """A plain two-row, two-column workbook with no special names and no comments."""
    sheet = _sheet([["item", "qty"], ["pens", "12"]])
    parts = {
        "[Content_Types].xml": _content_types(1),
        "_rels/.rels": _root_rels(),
        "xl/workbook.xml": _workbook(["Orders"]),
        "xl/_rels/workbook.xml.rels": _workbook_rels(1),
        "xl/worksheets/sheet1.xml": sheet,
    }
    return _zip(parts)
