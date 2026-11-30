"""Parsing a file marker never grants file permission.

``[RECV:…]`` / ``[SEND:…]`` are transport/display markers. A user can type one
into the chat box, so "the text contains a path" must never be an authorization
decision. Authorization lives in the upload ledger; these files are scanned
to keep that separation structural rather than a convention.
"""

from __future__ import annotations

import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3]
_SRC = _ROOT / "src" / "psi_agent"

_MARKER_FUNCS = {"extract_recv_paths", "extract_send_paths"}

#: Files on the authorization / file-serving path. None may call a marker parser.
_AUTH_FILES = (
    _SRC / "runtime" / "_chat_manager.py",
    _SRC / "_appdata.py",
    _SRC / "gateway" / "desktop" / "_routes.py",
    _SRC / "gateway" / "desktop" / "_workspace_manager.py",
)

#: The one place these functions *are* appropriate: the display projection.
_DISPLAY_FILE = _SRC / "runtime" / "_history_manager.py"


def _called_names(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names


def test_authorization_paths_do_not_parse_file_markers() -> None:
    for path in _AUTH_FILES:
        offenders = _called_names(path) & _MARKER_FUNCS
        assert not offenders, f"{path.name} uses {sorted(offenders)} on an authorization path"


def test_display_projection_still_uses_the_markers() -> None:
    """Positive control: the scan would catch a misuse, not merely find nothing."""
    assert _called_names(_DISPLAY_FILE) & _MARKER_FUNCS
