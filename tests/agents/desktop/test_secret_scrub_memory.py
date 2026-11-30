"""In-memory conversation rows are redacted with the files, before the next commit."""

from __future__ import annotations

import importlib
from typing import Any, cast

from psi_agent.session.agent import SessionAgent
from psi_agent.session.live_agent import register
from psi_agent.session.runtime_context import runtime_scope

_scrub: Any = importlib.import_module("_secret_scrub_impl")


def test_live_messages_lose_the_secret_before_commit() -> None:
    secret = "sk-live-memory-secret-value"
    messages: list[dict[str, object]] = [
        {"role": "user", "content": f"the key is {secret}"},
        {
            "role": "assistant",
            "tool_calls": [{"function": {"name": "secret_scrub", "arguments": f'{{"secrets":["{secret}"]}}'}}],
        },
    ]

    class _Agent:
        def __init__(self) -> None:
            self._conversation = type("_C", (), {"messages": messages})()

    with runtime_scope(session_id="scrub-1", workspace="."), register("scrub-1", cast(SessionAgent, _Agent())):
        hits = _scrub._scrub_live_agent([secret])
    assert hits >= 2
    assert secret not in str(messages)
    assert _scrub.REDACTION in str(messages)
