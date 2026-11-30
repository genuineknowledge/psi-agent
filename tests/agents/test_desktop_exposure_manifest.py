"""The desktop pack's exposure manifest, checked against the tools it names.

The desktop tools include
``@mcp`` generated callables (``browser_*`` etc.) that have no top-level
``async def``. The manifest is only safe if every name it declares is a name
dispatch can resolve, so the registry side of this criterion is the *static
index* (AST plus ``.mcp_cache``) rather than the old filename list — the same
source ``tool_search`` / ``tool_describe`` use.

The manifest is also content, not a kernel constant: it lives beside the tools
it names so a tool edit and its exposure decision move in one commit.
"""

from __future__ import annotations

import importlib.util
import sys
from io import StringIO
from pathlib import Path
from types import SimpleNamespace

import anyio
from loguru import logger

from psi_agent.session.tool_exposure import (
    DISCOVERY_TOOLS,
    MANIFEST_NAME,
    ExposureTier,
    parse_manifest_text,
    report_manifests,
    select_exposed,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TOOLS_DIR = _REPO_ROOT / "agents" / "desktop" / "tools"
_LAYER = "desktop"


def _manifest_text() -> str:
    return (_TOOLS_DIR / MANIFEST_NAME).read_text(encoding="utf-8")


def _declared() -> frozenset[str]:
    return parse_manifest_text(_manifest_text())


def _index_module():
    """Load this pack's ``_tool_index`` under its own module name so no other ``_tool_index`` shadows it."""
    module_name = "desktop_tool_index_manifest_test"
    spec = importlib.util.spec_from_file_location(module_name, _TOOLS_DIR / "_tool_index.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


async def _registered_names() -> set[str]:
    module = _index_module()
    metas = await module.index_tools(anyio.Path(str(_TOOLS_DIR)))
    return {meta.name for meta in metas}


def test_manifest_exists_and_ships_beside_its_tools() -> None:
    assert (_TOOLS_DIR / MANIFEST_NAME).is_file(), (
        "agents/desktop/tools 没有 EXPOSED.txt, LAYERED 会退化为全量暴露; 收窄机制已上线但桌面包从未声明过清单"
    )
    assert _declared(), "清单是空的 —— 空清单的语义是「本层一个工具都不暴露」, 不是「未声明」"


async def test_every_declared_name_is_registered() -> None:
    """No ghosts. A declared name with nothing behind it is worse than an omission:
    the model is handed a callable definition that fails on every call."""
    registered = await _registered_names()
    ghosts = sorted(_declared() - registered)
    assert ghosts == [], f"清单里的名字在注册表里找不到: {ghosts}"


def test_discovery_tools_are_declared() -> None:
    """The kernel exposes these unconditionally, so this is belt-and-braces — but
    the file teaching them is what makes it readable as "what the model sees"."""
    missing = sorted(DISCOVERY_TOOLS - _declared())
    assert missing == [], f"发现工具不在清单里: {missing}"


def test_the_manifest_is_still_a_narrowing() -> None:
    """A manifest that grows to cover the pack stops buying anything."""
    declared = _declared()
    assert 18 <= len(declared) <= 22, f"清单 {len(declared)} 条, 不在 18-22 的目标区间"


async def test_the_delayed_count_matches_the_release_target() -> None:
    """104 registered - 22 declared = 82 delayed.

    Pinned rather than a ratio so that adding a tool forces a decision: either
    add it to the manifest (and bump this number) or accept that it is delayed.
    """
    registered = await _registered_names()
    delayed = registered - _declared()
    assert len(registered) == 104, f"注册表是 {len(registered)} 个, 判据的前提变了"
    assert len(delayed) == 82, f"延迟 {len(delayed)} 个, 与发布目标 82 不一致: {sorted(delayed)}"


def test_no_duplicate_names_in_the_manifest() -> None:
    entries = [line.split("#", 1)[0].strip() for line in _manifest_text().splitlines() if line.split("#", 1)[0].strip()]
    duplicates = sorted({name for name in entries if entries.count(name) > 1})
    assert duplicates == [], f"清单里有重复名字: {duplicates}"


def test_the_header_records_that_no_traffic_data_backs_it() -> None:
    """Frequency data does not exist (``PSI_DEBUG_MODULES`` was never set), so the
    file must say so rather than inherit the authority of a measured list."""
    header = _manifest_text().lower()
    assert "频次" in header or "frequenc" in header, "清单头没有说明「无调用频次数据背书」"
    assert "tooling" in header, "清单头没有说明「未列出的名字仍在提示词 tooling section 里」"


def _captured_warnings() -> StringIO:
    buffer = StringIO()
    handler_id = logger.add(buffer, level="WARNING", format="{message}")
    try:
        report_manifests({_LAYER: _declared()}, tier=ExposureTier.LAYERED)
    finally:
        logger.remove(handler_id)
    return buffer


def test_a_declared_manifest_silences_the_no_op_warning() -> None:
    """A log line ``tools_exposed=N of N`` reads as "narrowing is on" while it is not.
    The WARNING is the one signal that distinguishes that state; once the file
    ships, it must be gone."""
    output = _captured_warnings().getvalue()
    assert "narrowing is a no-op" not in output
    assert "no EXPOSED.txt" not in output


def test_an_undeclared_manifest_still_warns() -> None:
    """Negative control: the criterion above is not vacuously green."""
    buffer = StringIO()
    handler_id = logger.add(buffer, level="WARNING", format="{message}")
    try:
        report_manifests({_LAYER: None}, tier=ExposureTier.LAYERED)
    finally:
        logger.remove(handler_id)
    assert "narrowing is a no-op" in buffer.getvalue()


async def test_the_three_gears_see_the_manifest() -> None:
    """What ships under each gear, asserted against the real 104-name surface.

    ``OFF`` is the rollback path; ``LAYERED`` is the default; ``DECLARED`` is the
    floor. All three are computed from the same manifest, so a broken manifest
    fails here rather than only in a deployment.
    """
    registered = await _registered_names()
    tools = {name: SimpleNamespace(name=name) for name in registered}
    layer_of = dict.fromkeys(tools, _LAYER)
    manifests = {_LAYER: _declared()}

    layered = select_exposed(tools, tier=ExposureTier.LAYERED, layer_of=layer_of, manifests=manifests)
    declared = select_exposed(tools, tier=ExposureTier.DECLARED, layer_of=layer_of, manifests=manifests)
    everything = select_exposed(tools, tier=ExposureTier.OFF, layer_of=layer_of, manifests=manifests)

    expected = set(_declared()) | DISCOVERY_TOOLS
    assert set(layered) == expected
    assert set(declared) == expected
    assert len(layered) == 22
    assert set(everything) == registered
    assert len(everything) == 104
