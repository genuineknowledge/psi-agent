"""Prompt gates and the ``tools`` array have to narrow by the same rule.

``_gating_tool_names`` decides which usage sections ship; ``select_exposed``
decides which tools reach the array. Both read the exposure manifest, but only
the second was reading ``PSI_TOOL_EXPOSURE`` — so under ``off``, where
``select_exposed`` returns the whole registry untouched, the prompt gates kept
narrowing by the manifest and withheld guidance for tools that were visible.

"Tool visible but its usage section not sent" is the one direction of drift
worth a dedicated test: the model holds a schema it was given no instructions
for, which teaches it something *wrong* rather than merely less. The reverse
error under ``declared`` is equally real — a layer with no manifest contributes
no tools there, while the gate fell back to the full registry.
"""

from __future__ import annotations

import importlib.util
import shutil
import sys
from pathlib import Path

import anyio
import pytest

from psi_agent.session.tool_exposure import ExposureTier, read_manifest, select_exposed

_REPO_ROOT = Path(__file__).resolve().parents[3]
_AGENT_ROOT = _REPO_ROOT / "agents" / "desktop"
_SYSTEMS = _AGENT_ROOT / "systems"

_ROUTING_HEADING = "## Choosing the Artifact"


def _system_module():
    saved_path = list(sys.path)
    try:
        for extra in (str(_SYSTEMS), str(_AGENT_ROOT / "tools")):
            if extra not in sys.path:
                sys.path.insert(0, extra)
        spec = importlib.util.spec_from_file_location("desktop_systems_system_tier_test", _SYSTEMS / "system.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path[:] = saved_path


@pytest.fixture(scope="module")
def system_mod():
    return _system_module()


async def test_exposure_off_sends_every_usage_section(system_mod, monkeypatch) -> None:
    """``off`` means no narrowing anywhere, gates included.

    ``write_excel`` is registered but not on the shipped manifest, so under the
    default tier its routing section is held back. Under ``off`` it is in the
    array, and the guidance has to come with it.
    """
    monkeypatch.setenv("PSI_TOOL_EXPOSURE", "off")

    registered = await system_mod._registered_tool_names(anyio.Path(str(_AGENT_ROOT)))
    visible = await system_mod._gating_tool_names(anyio.Path(str(_AGENT_ROOT)), registered)

    assert visible == set(registered), "off 档不该收窄闸门 —— 工具在数组里, 用法段却不发"
    assert "write_excel" in visible

    text = await system_mod.System(anyio.Path(str(_AGENT_ROOT))).build_system_prompt()
    assert _ROUTING_HEADING in text, "off 档下 write_excel 可见, 路由段必须发"


async def test_the_default_tier_still_narrows(system_mod, monkeypatch) -> None:
    """The control: unset means ``LAYERED``, which is the shipped behaviour.

    Without this the test above would pass just as well against a gate that
    had stopped narrowing altogether.
    """
    monkeypatch.delenv("PSI_TOOL_EXPOSURE", raising=False)

    registered = await system_mod._registered_tool_names(anyio.Path(str(_AGENT_ROOT)))
    visible = await system_mod._gating_tool_names(anyio.Path(str(_AGENT_ROOT)), registered)

    assert "write_excel" not in visible, "默认档该按清单收窄"
    assert len(visible) < len(registered)

    text = await system_mod.System(anyio.Path(str(_AGENT_ROOT))).build_system_prompt()
    assert _ROUTING_HEADING not in text


async def test_declared_tier_does_not_fall_back_to_the_registry(system_mod, monkeypatch, tmp_path) -> None:
    """Under ``declared`` an unmanifested pack contributes nothing.

    The opposite drift from the ``off`` case: the undeclared branch returned the
    full registry regardless of tier, which under ``declared`` would advertise
    usage for tools ``select_exposed`` leaves out of the array entirely.
    """
    monkeypatch.setenv("PSI_TOOL_EXPOSURE", "declared")
    dest = tmp_path / "desktop"
    shutil.copytree(_AGENT_ROOT, dest)
    (dest / "tools" / "EXPOSED.txt").unlink()

    registered = await system_mod._registered_tool_names(anyio.Path(str(dest)))
    visible = await system_mod._gating_tool_names(anyio.Path(str(dest)), registered)

    assert visible != set(registered), "declared 档下没有清单就不该有工具可见"
    # Discovery tools are exposed unconditionally by the kernel, so they are
    # the only thing that may survive here.
    assert visible <= set(system_mod.DISCOVERY_TOOLS)


async def test_a_manifest_that_names_nothing_real_still_leaves_discovery(system_mod, monkeypatch, tmp_path) -> None:
    """A manifest with zero registry overlap narrows to discovery, not to nothing.

    This is where ``select_exposed``'s async-load bail-out lives: tool roots
    load in the background, so an early turn can hold a registry of names no
    manifest mentions yet, and narrowing to nothing would strand the Session —
    the array is frozen for its life once assembled. Both functions add the
    discovery tools before testing for empty, so with ``tool_search`` and
    ``tool_describe`` in the registry the bail-out is unreachable and the
    narrowed set is exactly those two. That is the contract worth pinning:
    the floor is discovery, and the gate agrees with the array about it.
    """
    monkeypatch.delenv("PSI_TOOL_EXPOSURE", raising=False)
    dest = tmp_path / "desktop"
    shutil.copytree(_AGENT_ROOT, dest)
    (dest / "tools" / "EXPOSED.txt").write_text("a_tool_that_is_not_registered\n", encoding="utf-8")

    registered = await system_mod._registered_tool_names(anyio.Path(str(dest)))
    visible = await system_mod._gating_tool_names(anyio.Path(str(dest)), registered)

    assert visible == set(system_mod.DISCOVERY_TOOLS) & set(registered), (
        "零交集清单下该只剩发现工具 —— 既不能关死, 也不该回退到整个注册表"
    )
    assert visible, "发现工具没了, 那模型连 tool_search 都用不上"


async def test_the_gate_and_the_array_narrow_identically(system_mod, monkeypatch) -> None:
    """``_gating_tool_names`` is held against ``select_exposed`` itself.

    If these two read different inputs, no test of either one alone would
    catch it. Comparing them directly across all
    three tiers is the check that stays true as the kernel's rule changes,
    rather than restating the rule in the test and drifting from it.
    """
    workspace = anyio.Path(str(_AGENT_ROOT))
    registered = await system_mod._registered_tool_names(workspace)
    declared = await read_manifest(Path(str(workspace)) / "tools")
    tools = dict.fromkeys(registered, object())
    layer_of = dict.fromkeys(registered, "desktop")

    tiers = (
        ("off", ExposureTier.OFF),
        ("declared", ExposureTier.DECLARED),
        ("layered", ExposureTier.LAYERED),
    )
    for env_value, tier in tiers:
        monkeypatch.setenv("PSI_TOOL_EXPOSURE", env_value)
        gated = await system_mod._gating_tool_names(workspace, registered)
        array = set(select_exposed(tools, tier=tier, layer_of=layer_of, manifests={"desktop": declared}))

        assert gated == array, (
            f"{env_value} 档下闸门与 tools 数组不一致。\n"
            f"数组里有、用法段不发: {sorted(array - gated)}\n"
            f"用法段发了、数组里却没有: {sorted(gated - array)}"
        )
