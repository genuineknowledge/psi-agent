"""Usage sections ride on the tools the model can actually see.

The ``[RECV:]`` / ``[SEND:]`` marker protocol and the "which tool makes which
file type" routing are separate sections. The routing half names tools that are
registered in the desktop pack but not declared on ``tools/EXPOSED.txt``, so it
is gated on those tools being exposed; otherwise every turn would carry
instructions for calls the model cannot see.

The protocol half must never be gated, which is what
``test_the_channel_protocol_is_never_gated`` pins: lose it and the agent stops
emitting ``[SEND:]`` markers, which silently drops every outbound attachment on
every channel.

The gates consult the exposure manifest, not the full registry: a gate written
against ``_registered_tool_names`` passes on registered-but-undeclared tools, so
a section that reads as conditional would ship on every turn. See
``_gating_tool_names``.

Every check compares against the section constants the assembly itself uses, so
rewording a section moves the test with it. What is pinned is which sections
ship under which manifest, and that the names a resident section quotes are real.
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import sys
from pathlib import Path

import anyio
import pytest

from psi_agent._send_markers import RECV_RE, SEND_RE

_REPO_ROOT = Path(__file__).resolve().parents[3]
_AGENT_ROOT = _REPO_ROOT / "agents" / "desktop"


def _system_module():
    # ``system.py`` puts its own dir and the tools dir on ``sys.path`` at import
    # time; left there, the desktop tools shadow other bare helper
    # imports for the rest of a full test run.
    saved_path = list(sys.path)
    try:
        spec = importlib.util.spec_from_file_location(
            "desktop_systems_system_routing_test", _AGENT_ROOT / "systems" / "system.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path[:] = saved_path


_SYSTEM = _system_module()
_ROUTING = _SYSTEM.ARTIFACT_ROUTING_SECTION
_PROTOCOL = _SYSTEM.SEND_FILES_PROTOCOL_SECTION


def _ships(section: str, text: str) -> bool:
    """Whether a section constant reached the assembled prompt whole."""
    return section.strip() in text


def _heading(section: str) -> str:
    return section.splitlines()[0]


async def _prompt(agent_root: Path) -> str:
    return await _system_module().System(anyio.Path(str(agent_root))).build_system_prompt()


@pytest.fixture
def pack() -> Path:
    """The real desktop pack, measured as shipped."""
    return _AGENT_ROOT


@pytest.fixture
def pack_exposing_write_excel(tmp_path: Path) -> Path:
    """A copy of the pack whose manifest also declares ``write_excel``.

    Copied rather than edited in place: the criterion is "add it and the section
    comes back", and the shipped manifest is the artifact under test.
    """
    dest = tmp_path / "desktop"
    shutil.copytree(_AGENT_ROOT, dest)
    manifest = dest / "tools" / "EXPOSED.txt"
    manifest.write_text(
        manifest.read_text(encoding="utf-8") + "\nwrite_excel\n",
        encoding="utf-8",
    )
    return dest


async def test_artifact_routing_is_absent_under_the_shipped_manifest(pack: Path) -> None:
    """None of the tools it teaches is exposed, so it is not sent."""
    text = await _prompt(pack)

    assert not _ships(_ROUTING, text), "路由段讲的工具都没暴露, 却仍在发"
    assert _heading(_ROUTING) not in text, "路由段的标题不该单独留下"


async def test_the_channel_protocol_is_never_gated(pack: Path) -> None:
    """The half that carries attachments stays in, manifest regardless.

    This is the test that catches a bad split. Gating the protocol along with
    the routing would drop every outbound file without any error surfacing.
    """
    text = await _prompt(pack)

    assert _ships(_PROTOCOL, text), "通道协议段被关掉了 —— 附件会静默丢失"
    # The resident section is the one that teaches both markers the channel
    # decodes; a split that moved them into the gated half would fail here.
    assert SEND_RE.search(_PROTOCOL), "通道协议段里没有通道能解出的 [SEND:] 标记"
    assert RECV_RE.search(_PROTOCOL), "通道协议段里没有 [RECV:] 标记"
    assert not SEND_RE.search(_ROUTING), "[SEND:] 标记进了受门控的路由段"


async def test_routing_returns_once_write_excel_is_exposed(pack_exposing_write_excel: Path) -> None:
    """The gate is the manifest, not a hardcoded off switch."""
    text = await _prompt(pack_exposing_write_excel)

    assert _ships(_ROUTING, text), "write_excel 已暴露, 路由段该整段回来"
    # And the protocol is still there alongside it, not replaced by it.
    assert _ships(_PROTOCOL, text)


@pytest.fixture
def pack_without_saving_decision(tmp_path: Path) -> Path:
    """A copy of the pack with the ``saving-decision`` skill removed.

    The deployment the saving gate's fallback half is for: no rule set
    installed, so the short stub ships instead. Copied because the shipped
    pack does have the skill, and that is the artifact every other test here
    measures.
    """
    dest = tmp_path / "desktop"
    shutil.copytree(_AGENT_ROOT, dest)
    shutil.rmtree(dest / "skills" / "saving-decision")
    return dest


async def test_a_pack_without_the_saving_skill_still_gets_a_whole_prompt(
    pack_without_saving_decision: Path,
) -> None:
    """The fallback branch must not take the entire base down with it.

    If ``_emit`` rendered a section before testing its condition, the saving
    gate's text (which reads ``ctx.skill_paths["saving-decision"]``) would raise
    ``KeyError`` exactly when the skill is absent. ``SystemPromptManager``
    catches that and only logs it, so the model would receive an **empty**
    system prompt — losing identity, the safety section and the SEND-marker
    protocol in the one deployment the fallback half exists to serve.
    """
    text = await _prompt(pack_without_saving_decision)

    assert text.strip(), "缺 saving-decision 时整份提示词变空了"
    assert _SYSTEM.IDENTITY_LINE.strip() in text, "身份段没了"
    assert _ships(_PROTOCOL, text), "SEND 协议段没了"
    # The fallback half ships in place of the full rule set.
    assert _ships(_SYSTEM._SAVING_GATE_SECTION_MISSING, text), "兜底那半段没有替上"
    assert "skills/saving-decision/SKILL.md" not in text, "规则集不在, 不该再引它的路径"


async def test_the_anti_fabrication_rule_stays_resident(pack: Path) -> None:
    """``## Tool Call Style`` ships whole, and the tools it names are real.

    Gating this section on exposure would remove the "do not invent tool names"
    warning exactly where a narrowed surface makes it matter most. It also names
    the ``subagent_*`` tools it allows, so those names must resolve against the
    registry, or the anti-fabrication rule itself points at fabricated tools.
    """
    text = await _prompt(pack)
    section = _SYSTEM.TOOL_CALL_STYLE_SECTION

    assert _ships(section, text), "Tool Call Style 段没有整段常驻"
    named = set(re.findall(r"`(subagent_[a-z_]+)`", section))
    assert named, "这段不再点名任何 subagent 工具, 下面的存在性核对失去对象"
    registered = set(await _SYSTEM._registered_tool_names(anyio.Path(str(pack))))
    assert named <= registered, f"Tool Call Style 点名了不存在的工具: {sorted(named - registered)}"


async def test_gates_consult_the_manifest_not_the_registry(pack: Path) -> None:
    """Sections gated on registered-but-undeclared tools must not be sent."""
    text = await _prompt(pack)

    assert not _ships(_SYSTEM.SESSION_MANAGEMENT_SECTION, text), "session 工具都没暴露"
    assert not _ships(_SYSTEM.FUSION_MEMORY_SECTION, text), "memory 工具都没暴露"
    assert not _ships(_SYSTEM.SKILL_AUTHORING_SECTION, text), "skill_manage 没暴露"
    # ``todo`` *is* declared, so its section is the control: the gates are
    # consulting the manifest, not switched off wholesale.
    assert _ships(_SYSTEM.TASK_PLANNING_SECTION, text), "todo 已暴露, 这段该在 —— 否则是把闸门整体关死了"


async def test_sections_for_exposed_tools_still_ship(pack: Path) -> None:
    """Gates on exposed tools are conditions, not deletions.

    The CLI, web-search and subagent tools are all on the manifest, so their
    sections still ship; what the gate buys is that a future manifest change
    takes the matching guidance with it.
    """
    text = await _prompt(pack)

    assert _ships(_SYSTEM.SYSTEM_CLI_TOOLS_SECTION, text)
    assert _ships(_SYSTEM.WEB_SEARCH_RECENCY_SECTION, text)
    assert _ships(_SYSTEM.SUBAGENT_DELEGATION_SECTION, text)


async def test_an_undeclared_manifest_falls_back_to_the_registry(tmp_path: Path) -> None:
    """No manifest means "no opinion", which is full exposure under LAYERED.

    Mirrors ``select_exposed``: a pack that ships no ``EXPOSED.txt`` must not
    lose every usage section to a narrowing that was never configured.
    """
    dest = tmp_path / "desktop"
    shutil.copytree(_AGENT_ROOT, dest)
    (dest / "tools" / "EXPOSED.txt").unlink()

    system = _system_module()
    registered = await system._registered_tool_names(anyio.Path(str(dest)))
    visible = await system._gating_tool_names(anyio.Path(str(dest)), registered)

    assert visible == set(registered), "没有清单时不该收窄"
    assert "write_excel" in visible

    text = await _prompt(dest)
    assert _ships(_ROUTING, text), "没有清单时路由段该发"


async def test_an_explicit_tool_list_is_taken_as_the_visible_surface(pack: Path) -> None:
    """A caller passing ``tool_names`` is stating what the model can see."""
    system = _system_module()
    builder = system.System(anyio.Path(str(pack)))

    text = await builder.build_system_prompt(tool_names=["read", "write_excel"])
    assert _ships(_ROUTING, text)

    text = await builder.build_system_prompt(tool_names=["read"])
    assert not _ships(_ROUTING, text)
    assert _ships(_PROTOCOL, text)
