"""First-run onboarding leaves the prompt once onboarding is done.

``BOOTSTRAP.md`` ships inside the pack, so a gate of the form "does the file
exist?" is permanently true: ``## Required First Reply Shape`` — which dictates
how to open the *first* reply, naming the workspace and walking its directory
layout — would ride along on every turn of every later conversation.

A sibling ``BOOTSTRAP_DONE`` marker records completion instead. ``BOOTSTRAP.md``
is operator-placed content, so deleting it is not the prompt builder's call; a
marker also makes the whole change revertible by removing one empty file, which
is what ``test_removing_the_marker_brings_onboarding_back`` pins.

The same two assembly paths also stopped stacking a wrapper heading on files
that title themselves, and now strip ``#`` comment lines out of the dynamic
``HEARTBEAT.md`` template — see the heartbeat tests at the bottom.
"""

from __future__ import annotations

import importlib.util
import shutil
import sys
from pathlib import Path

import anyio
import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_AGENT_ROOT = _REPO_ROOT / "agents" / "desktop"

# The six sections that first-run onboarding contributes: five from
# BOOTSTRAP.md plus BOOTSTRAP_PENDING_SECTION.
_ONBOARDING_HEADINGS = (
    "# BOOTSTRAP.md - First Run Onboarding",
    "## First Reply Goal",
    "## Required First Reply Shape",
    "## Help Trigger",
    "## After Bootstrap",
    "## Bootstrap Pending",
)


def _system_module():
    # ``system.py`` puts its own dir and the tools dir on ``sys.path`` at import
    # time; left there, the desktop tools shadow other bare helper
    # imports for the rest of a full test run.
    saved_path = list(sys.path)
    try:
        spec = importlib.util.spec_from_file_location(
            "desktop_systems_system_bootstrap_test", _AGENT_ROOT / "systems" / "system.py"
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path[:] = saved_path


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """A workspace holding just the context files these paths read.

    Built by copying rather than by pointing at the pack: the marker has to be
    created and removed, and the pack is the shipped artifact.
    """
    for name in ("BOOTSTRAP.md", "SOUL.md", "USER.md", "HEARTBEAT.md"):
        source = _AGENT_ROOT / name
        if source.exists():
            shutil.copy2(source, tmp_path / name)
    return tmp_path


async def test_onboarding_is_present_on_a_first_run(workspace: Path) -> None:
    """No marker: this is a first run, so every onboarding section is sent."""
    system = _system_module()
    text = await system._build_bootstrap_files(anyio.Path(str(workspace)))

    assert await system._bootstrap_pending(anyio.Path(str(workspace))) is True
    for heading in _ONBOARDING_HEADINGS:
        if heading == "## Bootstrap Pending":
            continue  # a separate constant, asserted below
        assert heading in text, f"首次运行缺了引导段: {heading}"


async def test_onboarding_is_gone_once_the_marker_exists(workspace: Path) -> None:
    """Marker present: none of the six sections reach the prompt."""
    system = _system_module()
    (workspace / "BOOTSTRAP_DONE").touch()

    assert await system._bootstrap_pending(anyio.Path(str(workspace))) is False

    text = await system._build_bootstrap_files(anyio.Path(str(workspace)))
    for heading in _ONBOARDING_HEADINGS:
        assert heading not in text, f"引导已完成却仍在发: {heading}"
    # BOOTSTRAP.md was the only CONTEXT_FILE_ORDER file here, so the wrapper
    # heading goes with it rather than being left over an empty body.
    assert text == ""


async def test_removing_the_marker_brings_onboarding_back(workspace: Path) -> None:
    """The documented rollback: delete the marker, onboarding returns."""
    system = _system_module()
    marker = workspace / "BOOTSTRAP_DONE"

    marker.touch()
    assert await system._bootstrap_pending(anyio.Path(str(workspace))) is False

    marker.unlink()
    assert await system._bootstrap_pending(anyio.Path(str(workspace))) is True
    text = await system._build_bootstrap_files(anyio.Path(str(workspace)))
    assert "## Required First Reply Shape" in text


async def test_a_workspace_without_bootstrap_is_not_pending(tmp_path: Path) -> None:
    """No ``BOOTSTRAP.md`` at all means nothing to onboard, marker or not."""
    system = _system_module()
    assert await system._bootstrap_pending(anyio.Path(str(tmp_path))) is False


async def test_the_marker_counts_when_written_to_the_user_workspace(workspace: Path, tmp_path: Path) -> None:
    """Split roots: the agent writes the marker where its file tools resolve.

    The model creates the marker through a file tool, and those resolve a
    relative path against the **user workspace** — only ``skills/`` falls back
    to the agent root. Under the installer layout (``--default-agent`` into the
    app dir, ``--default-workspace`` onto the Desktop) a check against the agent
    dir alone never sees that write, so the first-run sections would stay
    resident forever.
    """
    system = _system_module()
    user_ws = tmp_path / "user-open-folder"
    user_ws.mkdir()
    agent = anyio.Path(str(workspace))

    assert await system._bootstrap_pending(agent, anyio.Path(str(user_ws))) is True

    (user_ws / "BOOTSTRAP_DONE").touch()
    assert await system._bootstrap_pending(agent, anyio.Path(str(user_ws))) is False

    text = await system._build_bootstrap_files(agent, anyio.Path(str(user_ws)))
    for heading in _ONBOARDING_HEADINGS:
        assert heading not in text, f"用户工作区已有标记却仍在发: {heading}"


async def test_the_marker_still_counts_from_the_agent_root(workspace: Path, tmp_path: Path) -> None:
    """An operator pre-seeding the marker next to ``BOOTSTRAP.md`` still works."""
    system = _system_module()
    user_ws = tmp_path / "user-open-folder"
    user_ws.mkdir()

    (workspace / "BOOTSTRAP_DONE").touch()
    assert await system._bootstrap_pending(anyio.Path(str(workspace)), anyio.Path(str(user_ws))) is False


async def test_a_comment_inside_a_fence_is_not_a_comment(workspace: Path) -> None:
    """``#`` inside a code fence belongs to the user's command, not the editor.

    Stripping it rewrites a command the user wrote into a different command.
    Headings outside fences are still dropped — that part is intended.
    """
    system = _system_module()
    (workspace / "HEARTBEAT.md").write_text(
        "# HEARTBEAT.md\n\n- 跑这个检查:\n```bash\n# 每日汇总\npsi report\n```\n",
        encoding="utf-8",
    )
    text = await system._build_dynamic_context_files(anyio.Path(str(workspace)))

    assert "# 每日汇总" in text, f"围栏内的注释被当注释删了: {text!r}"
    assert "psi report" in text
    # The file's own ``# HEARTBEAT.md`` title is still stripped as a comment, so
    # the name survives only via the wrapper heading — stated once, as ever.
    assert text.count("HEARTBEAT.md") == 1, f"围栏外的标题没按注释处理: {text!r}"


async def test_an_untouched_heartbeat_template_contributes_nothing(workspace: Path) -> None:
    """``HEARTBEAT.md`` ships as comments only, so it strips to nothing.

    Without stripping, the template's "keep this file empty" note and its
    example block would be sent as if they were live heartbeat content.
    """
    system = _system_module()
    text = await system._build_dynamic_context_files(anyio.Path(str(workspace)))
    assert text == "", f"未编辑的 heartbeat 模板仍进了提示词: {text!r}"


async def test_real_heartbeat_content_still_reaches_the_prompt(workspace: Path) -> None:
    """Stripping comments must not cost the feature its actual content."""
    system = _system_module()
    (workspace / "HEARTBEAT.md").write_text(
        "# HEARTBEAT.md\n\n# a comment the editor left\n- 检查磁盘用量\n",
        encoding="utf-8",
    )
    text = await system._build_dynamic_context_files(anyio.Path(str(workspace)))

    assert "- 检查磁盘用量" in text
    assert "a comment the editor left" not in text


async def test_a_self_titled_file_is_named_exactly_once(workspace: Path) -> None:
    """The file's name appears once, not twice.

    ``HEARTBEAT.md`` opens with ``# HEARTBEAT.md``; an unconditional wrapper
    would put a contentless ``## HEARTBEAT.md`` directly above it. On this path the
    file's own heading is a ``#`` line and so is stripped as a comment, which
    leaves the wrapper as the single label — either way the name is stated once.
    """
    system = _system_module()
    (workspace / "HEARTBEAT.md").write_text("# HEARTBEAT.md\n\n- 盯一下构建\n", encoding="utf-8")
    text = await system._build_dynamic_context_files(anyio.Path(str(workspace)))

    assert text.count("HEARTBEAT.md") == 1, f"包装头又叠了一层: {text!r}"
    assert "- 盯一下构建" in text


async def test_bootstrap_md_keeps_its_own_title_and_gains_no_wrapper(workspace: Path) -> None:
    """The bootstrap path does not strip comments, so the self-titled branch runs.

    ``BOOTSTRAP.md`` opens with ``# BOOTSTRAP.md - First Run Onboarding``; an
    unconditional wrapper would stack a bare ``## BOOTSTRAP.md`` on top of it.
    """
    system = _system_module()
    text = await system._build_bootstrap_files(anyio.Path(str(workspace)))

    assert "## BOOTSTRAP.md\n" not in text, f"包装头又叠在自带标题上: {text[:200]!r}"
    assert "# BOOTSTRAP.md - First Run Onboarding" in text


def test_label_keeps_a_self_titled_body_unchanged() -> None:
    system = _system_module()
    assert system._label_context_file("SESSION.md", "## SESSION.md\n\nbody") == "## SESSION.md\n\nbody"
    assert system._label_context_file("SESSION.md", "body") == "## SESSION.md\n\nbody"


async def test_a_file_without_its_own_title_still_gets_labelled(workspace: Path) -> None:
    """Dropping the wrapper unconditionally would lose the filename entirely."""
    system = _system_module()
    (workspace / "HEARTBEAT.md").write_text("- 盯一下构建\n", encoding="utf-8")
    text = await system._build_dynamic_context_files(anyio.Path(str(workspace)))

    assert text.startswith("## HEARTBEAT.md")
    assert "- 盯一下构建" in text
