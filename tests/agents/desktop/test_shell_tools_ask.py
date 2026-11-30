"""The desktop pack asks before shell tools run, unless explicit rules are configured."""

from __future__ import annotations

from pathlib import Path

import pytest

from psi_agent.session.system_prompt import SystemPrompt
from psi_agent.session.tool_permissions import ToolPermissions

DESKTOP = Path(__file__).parents[3] / "agents" / "desktop"


@pytest.fixture
async def hook():
    prompt = await SystemPrompt.from_workspace(DESKTOP, "shell-ask-test")
    assert prompt.tool_permission is not None
    return prompt.tool_permission


@pytest.mark.parametrize("name", ["bash", "powershell", "python_run", "background_start"])
async def test_shell_tools_ask(hook, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PSI_TOOL_PERMISSIONS", raising=False)
    assert await ToolPermissions().with_hook(hook).decide(name, {"command": "ls"}) == "ask"


async def test_other_tools_keep_the_rules(hook, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PSI_TOOL_PERMISSIONS", raising=False)
    permissions = ToolPermissions.parse("write=deny").with_hook(hook)
    assert await permissions.decide("read", {}) == "allow"
    assert await permissions.decide("write", {}) == "deny"


async def test_explicit_rules_replace_the_pack_default(hook, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PSI_TOOL_PERMISSIONS", "*=allow")
    assert await ToolPermissions.parse("*=allow").with_hook(hook).decide("bash", {}) == "allow"
