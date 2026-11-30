"""Which instruction files reach the model, measured on the real prompt builder.

The docs say three things about instruction sources, and this file pins each by
rendering the desktop pack's ``system_prompt_builder`` with a marker string in
every candidate file:

* the pack's own ``AGENTS.md`` is a maintainer document and is **not** sent;
* the user's global ``~/.agent/AGENTS.md`` **is** sent, labelled as global;
* ``USER.md`` and the other prompt files are read from the **agent pack root**,
  not from the user's open workspace.

``_GLOBAL_AGENT_HOME`` is resolved with ``expanduser`` when ``system.py`` is
imported, so the home directory has to be redirected *before* the module loads.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import anyio
import pytest

REPO_ROOT = Path(__file__).parents[2]
DESKTOP = REPO_ROOT / "agents" / "desktop"

GLOBAL_AGENTS = "MARK-GLOBAL-AGENTS-7f3a"
PACK_AGENTS = "MARK-PACK-AGENTS-2c91"
PACK_USER = "MARK-PACK-USER-5b08"
PACK_SOUL = "MARK-PACK-SOUL-9d44"
PACK_TOOLS = "MARK-PACK-TOOLS-1e72"
PACK_IDENTITY = "MARK-PACK-IDENTITY-6a15"
PACK_CLAUDE = "MARK-PACK-CLAUDE-3f60"
WORKSPACE_AGENTS = "MARK-WORKSPACE-AGENTS-8c27"
WORKSPACE_USER = "MARK-WORKSPACE-USER-4d93"


def _load_desktop_system(monkeypatch: pytest.MonkeyPatch, home: Path) -> Any:
    # POSIX reads HOME, Windows reads USERPROFILE (root AGENTS.md pitfall 21).
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    systems = DESKTOP / "systems"
    monkeypatch.syspath_prepend(str(systems))
    monkeypatch.syspath_prepend(str(DESKTOP / "tools"))
    monkeypatch.delitem(sys.modules, "prompt_sections", raising=False)
    spec = importlib.util.spec_from_file_location("instruction_sources_system", systems / "system.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.anyio
async def test_pack_and_global_instructions_reach_the_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    await anyio.Path(home / ".agent").mkdir(parents=True)
    await anyio.Path(home / ".agent" / "AGENTS.md").write_text(GLOBAL_AGENTS, encoding="utf-8")

    pack = tmp_path / "pack"
    await anyio.Path(pack).mkdir()
    for name, marker in {
        "AGENTS.md": PACK_AGENTS,
        "USER.md": PACK_USER,
        "SOUL.md": PACK_SOUL,
        "TOOLS.md": PACK_TOOLS,
        "IDENTITY.md": PACK_IDENTITY,
        "CLAUDE.md": PACK_CLAUDE,
    }.items():
        await anyio.Path(pack / name).write_text(marker, encoding="utf-8")

    workspace = tmp_path / "workspace"
    await anyio.Path(workspace).mkdir()
    await anyio.Path(workspace / "AGENTS.md").write_text(WORKSPACE_AGENTS, encoding="utf-8")
    await anyio.Path(workspace / "USER.md").write_text(WORKSPACE_USER, encoding="utf-8")

    module = _load_desktop_system(monkeypatch, home)
    prompt = await module.system_prompt_builder(
        {"role": "user", "content": "hi"}, workspace_raw=str(workspace), agent_raw=str(pack)
    )

    # Sent to the model.
    assert GLOBAL_AGENTS in prompt
    assert "Global AGENTS.md (~/.agent/AGENTS.md)" in prompt, "the global source must be labelled as global"
    assert PACK_USER in prompt
    assert PACK_SOUL in prompt
    assert PACK_CLAUDE in prompt

    # Not sent: the pack's maintainer documents (``CONTEXT_FILE_ORDER`` only lists
    # BOOTSTRAP.md and SESSION.md) ...
    assert PACK_AGENTS not in prompt
    assert PACK_TOOLS not in prompt
    assert PACK_IDENTITY not in prompt
    # ... and nothing is read from the user's open workspace: the same file names
    # there are invisible to the prompt (``agent_raw`` is the only root it reads).
    assert WORKSPACE_AGENTS not in prompt
    assert WORKSPACE_USER not in prompt
