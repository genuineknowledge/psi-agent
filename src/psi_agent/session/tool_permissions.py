"""Per-tool allow / ask / deny decisions, checked before any tool in a batch runs."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any, Literal

Decision = Literal["allow", "ask", "deny"]
DECISIONS: tuple[Decision, ...] = ("allow", "ask", "deny")

Approver = Callable[[str, dict[str, Any]], Awaitable[bool]]
"""Asked once per ``ask`` call; ``True`` runs it."""

PermissionHook = Callable[[str, dict[str, Any]], Awaitable[str | None]]
"""A pack's ``tool_permission`` hook: a decision for this call, or ``None`` to use the rules."""


def _decision(value: object, where: str) -> Decision:
    if value not in DECISIONS:
        raise ValueError(f"{where}: expected one of {', '.join(DECISIONS)}, got {value!r}")
    return value  # ty: ignore[invalid-return-type]


@dataclass(frozen=True)
class ToolPermissions:
    """Ordered ``(pattern, decision)`` rules; the first pattern that matches the tool name wins.

    Patterns are shell globs (``delete_*``). With no matching rule the ``default`` applies,
    which is ``allow`` so a Session without rules behaves as before. An ``ask`` decision
    calls ``approver``; without one the call is refused, since nobody can answer.
    """

    rules: tuple[tuple[str, Decision], ...] = ()
    default: Decision = "allow"
    approver: Approver | None = None
    hook: PermissionHook | None = field(default=None, compare=False)

    @classmethod
    def parse(cls, spec: str | dict[str, str] | None, *, approver: Approver | None = None) -> ToolPermissions:
        """Build from ``"bash=ask,delete_*=deny,*=allow"`` or ``{"bash": "ask"}``.

        A ``*`` rule sets the default. Raises ``ValueError`` on a malformed entry.
        """
        if not spec:
            return cls(approver=approver)
        items = spec.items() if isinstance(spec, dict) else (_split(part) for part in spec.split(",") if part.strip())
        rules: list[tuple[str, Decision]] = []
        default: Decision = "allow"
        for pattern, value in items:
            decision = _decision(value, f"permission rule {pattern!r}")
            if pattern == "*":
                default = decision
            else:
                rules.append((pattern, decision))
        return cls(rules=tuple(rules), default=default, approver=approver)

    def with_hook(self, hook: PermissionHook | None) -> ToolPermissions:
        if hook is not None and not inspect.iscoroutinefunction(hook):
            raise TypeError("tool_permission must be async")
        return ToolPermissions(rules=self.rules, default=self.default, approver=self.approver, hook=hook)

    def rule_for(self, name: str) -> Decision:
        return next((d for pattern, d in self.rules if fnmatchcase(name, pattern)), self.default)

    async def decide(self, name: str, args: dict[str, Any]) -> Decision:
        decision = self.rule_for(name)
        if self.hook is not None and (override := await self.hook(name, args)) is not None:
            decision = _decision(override, f"tool_permission for {name!r}")
        return decision

    async def check(self, name: str, args: dict[str, Any]) -> str | None:
        """``None`` runs the call; a string is the refusal the model reads instead of a result.

        ``ask`` goes to ``approver``. The Session's socket path asks through the channel
        instead (``SessionAgent._dispatch_tools``) and only calls ``decide``.
        """
        decision = await self.decide(name, args)
        if decision == "allow":
            return None
        if decision == "deny":
            return denied(name)
        if self.approver is None:
            return no_approver(name)
        return None if await self.approver(name, args) else declined(name)

    @property
    def is_default(self) -> bool:
        return not self.rules and self.default == "allow" and self.hook is None


def denied(name: str) -> str:
    return f"[Not run] Tool {name!r} is not permitted in this session. Do not retry it."


def declined(name: str) -> str:
    return f"[Not run] The user declined {name!r}. Do not retry it; ask the user how to proceed."


def no_approver(name: str) -> str:
    return (
        f"[Not run] Tool {name!r} needs the user's approval, and this session has no way to ask. "
        "Tell the user what you wanted to do and why."
    )


def _split(part: str) -> tuple[str, str]:
    pattern, sep, value = part.partition("=")
    if not sep or not pattern.strip():
        raise ValueError(f"permission rule {part.strip()!r}: expected pattern=decision")
    return pattern.strip(), value.strip()
