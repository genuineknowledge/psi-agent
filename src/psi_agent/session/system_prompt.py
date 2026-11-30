"""System prompt lifecycle — lazy build from workspace, optional rebuild."""

from __future__ import annotations

import hashlib
import inspect
import sys
import types
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
from loguru import logger

from psi_agent.session import layer_probe
from psi_agent.session.content_roots import ContentRoot, declared_paths

if TYPE_CHECKING:
    from psi_agent.session.conversation import Conversation


class SystemPrompt:
    """Manages the system prompt lifecycle — lazy build, optional rebuild,
    and compaction.

    ``builder() → str`` is called to construct the system prompt.
    ``checker() → bool`` is called before every agent turn; returning
    ``True`` triggers an in-place rebuild.
    ``after_turn(user_message, assistant_message)`` runs after a successful
    final assistant response has been committed.
    ``compaction_fn(history, complete_fn) → str`` summarises the
    conversation history when the token budget is exceeded.
    ``turn_context_fn() → str`` is called before every agent turn to render
    the *volatile* block for that turn (wall-clock time, runtime info). It goes
    to the tail of the request, not into the prompt — see ``turn_context``.

    Defaults: if no builder is provided, an empty prompt is used.  If
    no checker is provided, the prompt is never rebuilt.  If no
    compaction_fn is provided, compaction is silently skipped.  If no
    turn_context_fn is provided, no volatile block is injected.
    """

    @staticmethod
    async def _default_builder() -> str:
        return ""

    @staticmethod
    async def _default_checker() -> bool:
        return False

    @staticmethod
    async def _default_after_turn(_user_message: dict[str, Any], _assistant_message: dict[str, Any]) -> None:
        return None

    @staticmethod
    async def _default_before_turn(_user_message: dict[str, Any]) -> dict[str, Any]:
        return {}

    def __init__(
        self,
        builder: Callable[..., Any] | None = None,
        checker: Callable[..., Any] | None = None,
        compaction_fn: Callable[..., Any] | None = None,
        turn_context_fn: Callable[..., Any] | None = None,
        before_turn: Callable[..., Any] | None = None,
        after_turn: Callable[..., Any] | None = None,
        before_turn_timeout_seconds: float = 30.0,
        agent_path: Path | None = None,
        tool_permission: Callable[..., Any] | None = None,
    ) -> None:
        self.tool_permission = tool_permission
        self._builder: Callable[..., Any] = builder if builder is not None else self._default_builder
        self._checker: Callable[..., Any] = checker if checker is not None else self._default_checker
        self._compaction_fn: Callable[..., Any] | None = compaction_fn
        self._turn_context_fn: Callable[..., Any] | None = turn_context_fn
        self._before_turn: Callable[..., Any] = before_turn if before_turn is not None else self._default_before_turn
        self._after_turn: Callable[..., Any] = after_turn if after_turn is not None else self._default_after_turn
        self._before_turn_timeout_seconds = before_turn_timeout_seconds
        self._agent_path = agent_path

    @property
    def compaction_fn(self) -> Callable[..., Any] | None:
        return self._compaction_fn

    @classmethod
    async def from_workspace(cls, workspace_path: Path, session_id: str) -> SystemPrompt:
        """Load the system module.  Defaults are used when builder, checker,
        compaction_fn, turn_context_builder, or lifecycle hooks are not found.

        *workspace_path* is the **agent package** root here (``SessionAgent``
        passes ``agent_root``), and it is retained so hooks can be told where
        their package lives instead of deriving it from ``__file__`` — see
        ``_agent_kwargs``.
        """
        builder, checker, compaction_fn, turn_context_fn, before_turn, after_turn, permission = await cls._load_module(
            workspace_path, session_id
        )
        return cls(
            tool_permission=permission,
            builder=builder,
            checker=checker,
            compaction_fn=compaction_fn,
            turn_context_fn=turn_context_fn,
            before_turn=before_turn,
            after_turn=after_turn,
            agent_path=workspace_path,
        )

    @classmethod
    async def from_content_roots(cls, roots: Sequence[ContentRoot], session_id: str) -> SystemPrompt:
        """Load ``<root>/systems/system.py`` from the **nearest root that has one**.

        systems is **single-valued**: one ``system.py`` wins outright, nothing is
        merged. A system module is imperative code exporting six hooks, so
        "merging" two of them has no meaning short of picking hooks from
        different files — which would run two authors' halves against each
        other's assumptions.

        Searched nearest-first, so a per-user root's module shadows the shared
        one. ``agent_path`` is set to the **winning root**, not the top root:
        hooks resolve ``SOUL.md`` / ``USER.md`` relative to it (``_agent_kwargs``),
        and pointing a module at a root it did not come from is how a module
        silently reads another layer's identity files.
        """
        ordered = sorted(roots, key=lambda root: root.priority, reverse=True)
        declared = declared_paths(ordered)
        # Probe every layer for "does this layer have a system.py", reported
        # separately from "which one won": stopping at the first hit would make the
        # presence of a system.py in the lower layers invisible, and "is the
        # shared one still there" is what you need to ask when rolling back.
        present = [root for root in ordered if await anyio.Path(str(root.path / "systems" / "system.py")).is_file()]
        layer_probe.report(
            "systems",
            roots_declared=len(ordered),
            per_root=[(root.name, 1) for root in present],
            chosen=present[0].name if present else "",
        )
        if not present:
            # The warning line matching the single-root path must still be here:
            # finding nothing in any layer is a configuration problem, not a
            # non-event.
            logger.warning(f"No system.py found in any of {len(ordered)} content roots")
            return cls()
        winner = present[0]
        loaded = await cls._load_module(winner.path, session_id, declared=declared, report=False)
        builder, checker, compaction_fn, turn_context_fn, before_turn, after_turn, permission = loaded
        return cls(
            tool_permission=permission,
            builder=builder,
            checker=checker,
            compaction_fn=compaction_fn,
            turn_context_fn=turn_context_fn,
            before_turn=before_turn,
            after_turn=after_turn,
            agent_path=winner.path,
        )

    async def ensure(self, conversation: Conversation, user_message: dict[str, Any] | None = None) -> None:
        """Build or rebuild the system prompt.

        Two paths, in order of precedence:

        1. Empty history → build the whole prompt.
        2. ``checker()`` says yes → rebuild the whole prompt.

        Otherwise the prompt is left exactly as it was. Anything in it that
        describes **now** therefore stays frozen for the life of the history —
        which is why volatile content does not belong here at all, but in
        ``turn_context()``.
        """
        if not conversation.messages:
            try:
                kwargs = self._agent_kwargs(self._builder)
                sp = (
                    await self._builder(user_message, **kwargs)
                    if self._accepts_message(self._builder)
                    else await self._builder(**kwargs)
                )
                logger.info(f"System prompt loaded ({len(sp)} chars)")
                conversation.replace_system(sp)
            except Exception as e:
                logger.error(f"Failed to build system prompt: {e}")
            return

        try:
            checker_kwargs = self._agent_kwargs(self._checker)
            should_rebuild = (
                await self._checker(user_message, **checker_kwargs)
                if self._accepts_message(self._checker)
                else await self._checker(**checker_kwargs)
            )
            if should_rebuild:
                builder_kwargs = self._agent_kwargs(self._builder)
                sp = (
                    await self._builder(user_message, **builder_kwargs)
                    if self._accepts_message(self._builder)
                    else await self._builder(**builder_kwargs)
                )
                logger.info(f"System prompt rebuilt ({len(sp)} chars)")
                conversation.replace_system(sp)
        except Exception as e:
            logger.error(f"Rebuild check or rebuild failed: {e}")

    async def run_after_turn(self, user_message: dict[str, Any], assistant_message: dict[str, Any]) -> None:
        """Run the optional recoverable workspace hook after a committed turn."""
        try:
            await self._after_turn(user_message, assistant_message, **self._agent_kwargs(self._after_turn))
            logger.debug("System after-turn hook completed")
        except Exception as e:
            logger.warning(f"System after-turn hook failed: {e!r}")

    async def turn_context(self, user_message: dict[str, Any] | None = None) -> str:
        """Render this turn's volatile block, or ``""`` if the workspace has none.

        The prompt is built once and reused for the life of the history, which
        freezes everything in it that describes **now**: a Session opened on
        Monday would keep saying it was Monday all week, and a ``Time zone``
        label that was wrong at build time would stay wrong for as long as the
        Session lived.

        Re-rendering the prompt each turn would fix the clock at the cost of
        rebuilding it — a full workspace rescan on the largest agent pack —
        and it would permanently rule out prompt caching. Upstream caches by
        prefix, and the system prompt is the *front* of the request, so a prompt
        that changes every turn can never be cached however the cache is
        configured. (Caching is not enabled here today: Anthropic's is opt-in
        and nothing in ``src/`` sets ``cache_control``. Keeping the prefix
        stable is what makes enabling it possible later, not an optimization
        that is already paying off.)

        So the volatile block is not part of the prompt at all: it rides on the
        current turn's user message, at the **tail** of the request, where the
        change is confined to that one turn. The prompt and every earlier turn
        project byte-identically.

        A workspace opts in by exposing ``turn_context_builder()``; those that
        don't get no block. A builder that raises or returns a non-string is
        likewise treated as "no block", because losing a clock line is a far
        smaller problem than losing the turn.

        *user_message* is passed to builders that declare a positional parameter
        for it, on the same opt-in-by-signature terms as ``ensure``. Volatile
        text derived from the turn — a learning profile keyed on this message, or
        advice attached to it — has to reach the builder somehow, and the tail is
        where such text belongs; without this it could only be spliced into the
        prompt, which is exactly the placement this method exists to avoid.
        """
        if self._turn_context_fn is None:
            return ""
        try:
            kwargs = self._agent_kwargs(self._turn_context_fn)
            block = (
                await self._turn_context_fn(user_message, **kwargs)
                if self._accepts_message(self._turn_context_fn)
                else await self._turn_context_fn(**kwargs)
            )
        except Exception as e:
            logger.error(f"Turn context build failed: {e}")
            return ""
        if not isinstance(block, str) or not block.strip():
            return ""
        logger.info(f"Turn context built ({len(block)} chars)")
        return block

    async def run_before_turn(self, user_message: dict[str, Any]) -> dict[str, Any]:
        """Run the optional bounded workspace hook before an agent turn."""
        try:
            with anyio.fail_after(self._before_turn_timeout_seconds):
                result = await self._before_turn(user_message, **self._agent_kwargs(self._before_turn))
        except TimeoutError:
            logger.warning(f"System before-turn hook timed out after {self._before_turn_timeout_seconds:.1f}s")
            return {}
        except Exception as e:
            logger.warning(f"System before-turn hook failed: {e!r}")
            return {}
        if not isinstance(result, dict):
            logger.warning(f"System before-turn hook returned {type(result).__name__}, expected dict")
            return {}
        logger.debug("System before-turn hook completed")
        return result

    # -- module loading --------------------------------------------------------

    @staticmethod
    async def _load_module(
        workspace_path: Path,
        session_id: str,
        declared: dict[str, Path] | None = None,
        report: bool = True,
    ) -> tuple[
        Callable[..., Any] | None,
        Callable[..., Any] | None,
        Callable[..., Any] | None,
        Callable[..., Any] | None,
        Callable[..., Any] | None,
        Callable[..., Any] | None,
        Callable[..., Any] | None,
    ]:
        """Import ``system_prompt_builder``, ``system_prompt_rebuild_checker``,
        ``compact_history``, and ``turn_context_builder`` from
        ``workspace/systems/system.py``.

        *report* off when the caller already reported the layer picture
        (``from_content_roots``): two lines for one load would double-count the
        kind, and the caller's line is the one that knows how many roots were
        searched — this one can only see the winner and would report ``1 of 1``,
        i.e. exactly the "layering did not land" signal, falsely.
        """
        system_py = workspace_path / "systems" / "system.py"
        ap = anyio.Path(str(system_py))
        try:
            file_bytes = await ap.read_bytes()
        except OSError:
            logger.warning(f"No system.py found at {system_py}")
            # Layer-origin probe (read-only, see ``layer_probe``). ``systems`` has
            # **single-value** semantics — one system.py wins, nothing is merged —
            # so ``chosen`` reports which layer won. When nothing is found it
            # reports 0 of 1 rather than returning silently: this path currently has
            # only one warning line, and once layering is involved "found nothing in
            # any layer" and "found nothing because only one layer was checked" are
            # two different things that line alone cannot distinguish.
            if report:
                layer_probe.report("systems", roots_declared=1, per_root=[])
            return None, None, None, None, None, None, None
        if report:
            layer_probe.report(
                "systems",
                roots_declared=1,
                per_root=[(layer_probe.root_name(workspace_path, declared), 1)],
                chosen=layer_probe.root_name(workspace_path, declared),
            )

        file_hash = hashlib.sha256(file_bytes).hexdigest()
        module_name = f"psi_system_{session_id}_{file_hash}"

        try:
            source = file_bytes.decode("utf-8")
            compiled = compile(source, str(system_py), "exec")
        except Exception as e:
            logger.error(f"Failed to read or compile {system_py!r}: {e!r}")
            return None, None, None, None, None, None, None

        module = types.ModuleType(module_name)
        module.__file__ = str(system_py)
        sys.modules[module_name] = module
        try:
            exec(compiled, module.__dict__)
        except Exception as e:
            logger.error(f"Failed to execute system module {system_py!r}: {e!r}")
            sys.modules.pop(module_name, None)
            return None, None, None, None, None, None, None
        except BaseException:
            sys.modules.pop(module_name, None)
            raise

        try:
            builder = SystemPrompt._extract_async_func(module, "system_prompt_builder")
            checker = SystemPrompt._extract_async_func(module, "system_prompt_rebuild_checker")
            compaction_fn = SystemPrompt._extract_async_func(module, "compact_history")
            turn_context_fn = SystemPrompt._extract_async_func(module, "turn_context_builder")
            before_turn = SystemPrompt._extract_async_func(module, "system_before_turn")
            after_turn = SystemPrompt._extract_async_func(module, "system_after_turn")
            permission = SystemPrompt._extract_async_func(module, "tool_permission")
        except Exception as e:
            logger.error(f"Failed to extract functions from {system_py!r}: {e!r}")
            sys.modules.pop(module_name, None)
            return None, None, None, None, None, None, None
        return builder, checker, compaction_fn, turn_context_fn, before_turn, after_turn, permission

    @staticmethod
    def _extract_async_func(module: object, name: str) -> Callable[..., Any] | None:
        func = getattr(module, name, None)
        if func is None or not inspect.iscoroutinefunction(func):
            return None
        return func

    def _agent_kwargs(self, func: Callable[..., Any]) -> dict[str, str]:
        """``{"agent_raw": <package root>}`` when *func* opts in, else ``{}``.

        The kernel knows where it loaded the workspace module from; the module
        does not. Without this, a hook can only recover its own package root
        from ``__file__``, which silently follows the file if the package is
        ever re-laid-out (moving ``SOUL.md`` / ``USER.md`` out of the package
        root does exactly that) and the kernel has no way to correct it.

        Opt-in is by parameter name so no existing hook signature breaks: a
        hook that declares ``agent_raw`` (or ``**kwargs``) is told, one that
        does not is called exactly as before. Same shape as the pre-existing
        ``workspace_raw`` convention, and it stays consistent with
        ``runtime_context.get_agent()`` — explicit argument wins, ContextVar is
        the fallback.
        """
        if self._agent_path is None:
            return {}
        try:
            parameters = inspect.signature(func).parameters.values()
        except (TypeError, ValueError):  # pragma: no cover — builtins / C callables
            return {}
        accepts = any(
            (parameter.name == "agent_raw" and parameter.kind is not parameter.POSITIONAL_ONLY)
            or parameter.kind is parameter.VAR_KEYWORD
            for parameter in parameters
        )
        return {"agent_raw": str(self._agent_path)} if accepts else {}

    @staticmethod
    def _accepts_message(func: Callable[..., Any]) -> bool:
        parameters = inspect.signature(func).parameters.values()
        return any(
            parameter.kind in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD, parameter.VAR_POSITIONAL)
            for parameter in parameters
        )
