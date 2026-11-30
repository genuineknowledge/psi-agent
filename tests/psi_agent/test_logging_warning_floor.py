"""A targeted-DEBUG file sink must not swallow WARNING/ERROR from **other** modules.

The failure pinned here: an unlisted module has **zero hits** in the targeted-DEBUG log, so its warnings cannot be
found in a deployment. The lines were logged; the file sink's filter was written as ``{"": False, **allowlist}``,
and ``""`` is loguru's **root** rule: ``False`` switches unlisted modules off **entirely**, not just DEBUG.
Reproduction (synthetic):

    allowlist = psi_agent.ai.server
    WARNING from an unlisted module -> absent from the file

So "a new WARNING is visible in deployment" is **false** while the root rule is ``False``: once an operator turns
on targeted DEBUG to investigate something else, this file is all of that log, and it takes nothing from unlisted
modules.

Fix: change the root rule from ``False`` to ``"WARNING"``. DEBUG/INFO from unlisted modules still stay out (the
volume limit, the reason ``PSI_DEBUG_MODULES`` exists), but WARNING and above must be kept. The two checks below
pin it: unlisted WARNING gets in, unlisted DEBUG/INFO does not. Each is the other's control; with either missing,
an over-permissive change such as setting the root rule to ``"DEBUG"`` would pass.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from loguru import logger

import psi_agent._logging as _logging
from psi_agent._logging import setup_logging

# A module name **not** in the allowlist (synthetic, only used for logging).
_UNLISTED = "psi_agent.gateway.example_surface._manager"
_LISTED = "psi_agent.ai.server"


@pytest.fixture(autouse=True)
def _reset_logging_state(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.delenv("PSI_DEBUG_MODULES", raising=False)
    monkeypatch.delenv("PSI_DEBUG_LOG_PATH", raising=False)
    monkeypatch.delenv("PSI_APPDATA", raising=False)
    _logging._handler_id = None
    _logging._file_handler_id = None
    yield
    logger.remove()
    _logging._handler_id = None
    _logging._file_handler_id = None


def _read_debug_log(root: Path) -> str:
    """Glob the per-PID debug log under *root* (the name contains the runtime PID)."""
    files = sorted((root / "logs").glob("psi-debug-*.log"))
    assert files, f"no debug log written under {root / 'logs'}"
    return "\n".join(f.read_text(encoding="utf-8") for f in files)


def _emit_as(module: str) -> Any:
    """Get a logger that rewrites ``record["name"]`` to *module*.

    Same trick as ``test_logging.py``: a test module impersonates any module, so the filter can be tested without
    importing those modules (each brings dependencies and side effects).
    """
    return logger.patch(lambda record: record.update(name=module))


def test_unlisted_module_warning_reaches_the_debug_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """WARNING/ERROR from an unlisted module **must** reach the file sink.

    The only check for "a new WARNING is really visible in deployment". Fails while the root rule is ``False``.
    """
    monkeypatch.setenv("PSI_APPDATA", str(tmp_path))
    monkeypatch.setenv("PSI_DEBUG_MODULES", _LISTED)

    setup_logging(verbose=False)
    assert _logging._file_handler_id is not None
    _emit_as(_UNLISTED).warning("unlisted-module-warning")
    _emit_as(_UNLISTED).error("unlisted-module-error")
    # ``enqueue=True`` hands records to a worker; remove() flushes and joins.
    logger.remove()

    text = _read_debug_log(tmp_path)
    assert "unlisted-module-warning" in text, "未列模块的 WARNING 被 filter 吃掉了 —— 部署环境里仍然查不到"
    assert "unlisted-module-error" in text, "未列模块的 ERROR 被 filter 吃掉了"


def test_unlisted_module_debug_and_info_still_excluded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """DEBUG/INFO from an unlisted module still stays out: letting WARNING in does not let everything in.

    The control for the previous test: with only that one, changing the root rule to ``"DEBUG"`` would also pass,
    and the file sink would take the whole process's DEBUG, the volume the ``PSI_DEBUG_MODULES`` allowlist avoids.
    """
    monkeypatch.setenv("PSI_APPDATA", str(tmp_path))
    monkeypatch.setenv("PSI_DEBUG_MODULES", _LISTED)

    setup_logging(verbose=False)
    _emit_as(_UNLISTED).debug("unlisted-module-debug")
    _emit_as(_UNLISTED).info("unlisted-module-info")
    # Allowlisted modules still get DEBUG; this also pins that opening the root rule did not break the allowlist itself.
    _emit_as(_LISTED).debug("listed-module-debug")
    logger.remove()

    text = _read_debug_log(tmp_path)
    assert "unlisted-module-debug" not in text, "未列模块的 DEBUG 混进来了, 白名单形同废除"
    assert "unlisted-module-info" not in text, "未列模块的 INFO 混进来了"
    assert "listed-module-debug" in text, "白名单模块的 DEBUG 反而没了"
