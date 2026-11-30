from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import anyio
from loguru import logger

from psi_agent.ai import Ai
from psi_agent.runtime._manager import (
    _ensure_socket_dir,
    _new_uuid,
    _noop,
    _remove_socket,
    _socket_path,
    _wait_socket,
)


@dataclass
class AiInfo:
    id: str
    socket: str
    provider: str
    model: str
    api_key: str
    base_url: str
    max_context_tokens: int = -1
    """Prompt token threshold that triggers compaction.

    ``-1`` keeps ``Ai``'s own resolution (``PSI_MAX_CONTEXT_TOKENS`` env var,
    else 200K); ``0`` disables compaction.  Defaulted so state snapshots
    written before this field existed still restore.
    """

    effective_base_url: str = ""
    """The base URL this AI **actually started with**.

    An empty ``base_url`` is resolved by ``Ai.run`` from ``PSI_AI_BASE_URL`` when the process
    starts, so the configured value alone does not say where requests go. This is the
    resolved value, fixed when the AI is spawned (``resolve_base_url``), and it is what the
    receiver revision is fingerprinted from. Runtime-only: it is not written to the state
    snapshot (a restart resolves it again) and is never sent to the SPA (``/ais`` strips it).
    """


def resolve_base_url(base_url: str) -> str:
    """The upstream URL an AI started with *base_url* will really use.

    Mirrors ``Ai.run`` (``self.base_url or os.environ.get("PSI_AI_BASE_URL", "")``): an
    empty configured URL falls back to the environment variable read at start-up.
    """
    return base_url or os.environ.get("PSI_AI_BASE_URL", "")


def _key_as_is(api_key: str, base_url: str) -> str:
    """Default: no rewriting. A user-supplied key takes this path and is handed to the
    AI layer as-is."""
    _ = base_url
    return api_key


@dataclass
class _AiEntry:
    scope: anyio.CancelScope
    info: AiInfo


@dataclass
class AIManager:
    _prefix: str
    _tg: Any  # anyio.TaskGroup (third-party type ty does not recognise)
    _entries: dict[str, _AiEntry] = field(default_factory=dict)
    _lock: anyio.Lock = field(default_factory=anyio.Lock)
    _persist: Callable[[], Awaitable[None]] = _noop
    _resolve_key: Callable[[str, str], str] = _key_as_is
    """``(api_key, base_url) -> the key actually handed to the AI layer``.

    The free model is proxied through the cloud, the SPA fills in a sentinel value, and
    the real token is held by the Gateway — this hook is where the sentinel is swapped
    for the token (wiring in ``gateway/__init__.py``).

    **This applies only to the copy handed to ``Ai``.** ``AiInfo.api_key`` stays the
    sentinel, so the token is never persisted and never sent down to the SPA. The default
    implementation returns the key unchanged, so a user-supplied key is unaffected.

    (The snapshot keeps an ``api_key_ref`` and ``/ais`` returns configuration status
    only. Keeping ``AiInfo.api_key`` as the sentinel still matters,
    because it is what makes the free entry recognisable as the free entry.)
    """

    async def create(
        self,
        provider: str,
        model: str,
        api_key: str,
        base_url: str,
        *,
        id: str = "",
        max_context_tokens: int = -1,
    ) -> AiInfo:
        want_key = self._config_key(provider, model, api_key, base_url)
        explicit_id = id.strip()
        ai_id = explicit_id or _new_uuid()
        async with self._lock:
            logger.debug(f"AIManager: acquired lock for create {ai_id!r}")
            if ai_id in self._entries:
                raise ValueError(f"AI {ai_id!r} already exists")
            # No explicit id: reuse an already-running identical config (dedupe).
            # Explicit id (Session revive) may still create a second instance with
            # the same provider/model/key so the Session keeps its backend_id.
            if not explicit_id:
                for entry in self._entries.values():
                    info = entry.info
                    if self._config_key(info.provider, info.model, info.api_key, info.base_url) == want_key:
                        logger.info(
                            f"AI create: reusing identical config as {info.id!r} "
                            f"(provider={provider!r} model={model!r})"
                        )
                        return info
            socket = _socket_path(self._prefix, "ais", ai_id)
            await _ensure_socket_dir(socket)
            info = AiInfo(
                id=ai_id,
                socket=socket,
                provider=provider,
                model=model,
                # **Store the argument, not the resolved value**: the resolved value may
                # be a login token, and this object goes into the snapshot (plaintext)
                # and is also sent down to the SPA via /ais.
                api_key=api_key,
                base_url=base_url,
                max_context_tokens=max_context_tokens,
            )
            scope = self._spawn(info)
            self._entries[ai_id] = _AiEntry(scope=scope, info=info)
        try:
            await _wait_socket(info.socket)
        except Exception:
            logger.warning(f"AI {ai_id!r} did not become ready, rolling back")
            with anyio.CancelScope(shield=True):
                async with self._lock:
                    self._entries.pop(ai_id, None)
                    scope.cancel()
                    await _remove_socket(info.socket)
                await self._persist()
            raise
        await self._persist()
        logger.info(f"AI {ai_id!r} created on {info.socket}")
        return info

    def _spawn(self, info: AiInfo) -> anyio.CancelScope:
        """Start an AI subtask and return its cancel scope. The caller must already hold
        the lock.

        Shared by ``create`` and ``refresh_where`` — key resolution happens in this one
        place only, so there is no half-applied state where "it was substituted on
        create but forgotten on rebuild".
        """
        # Resolve once, here, and give the same value to the AI: the revision fingerprints what
        # was started, not whatever the environment says later.
        info.effective_base_url = resolve_base_url(info.base_url)
        ai = Ai(
            session_socket=info.socket,
            provider=info.provider,
            model=info.model,
            # The only copy that may be a real token; it lives only in this Ai instance.
            api_key=self._resolve_key(info.api_key, info.base_url),
            base_url=info.effective_base_url,
            max_context_tokens=info.max_context_tokens,
        )
        scope = anyio.CancelScope()
        ai_id = info.id

        async def _run_ai() -> None:
            try:
                with scope:
                    await ai.run()
            except Exception as e:
                logger.error(f"AI {ai_id!r} crashed: {e!r}")
                async with self._lock:
                    self._entries.pop(ai_id, None)
                await self._persist()

        logger.debug(f"AIManager: starting AI {ai_id!r} task")
        self._tg.start_soon(_run_ai)
        return scope

    @staticmethod
    def _config_key(provider: str, model: str, api_key: str, base_url: str) -> tuple[str, str, str, str]:
        return (provider, model, api_key, base_url.rstrip("/"))

    async def delete(self, ai_id: str) -> None:
        async with self._lock:
            logger.debug(f"AIManager: acquired lock for delete {ai_id!r}")
            if ai_id not in self._entries:
                raise LookupError(f"AI {ai_id!r} not found")
            entry = self._entries.pop(ai_id)
            entry.scope.cancel()
            await _remove_socket(entry.info.socket)
        await self._persist()
        logger.info(f"AI {ai_id!r} deleted")

    async def refresh_where(self, predicate: Callable[[AiInfo], bool]) -> list[str]:
        """Rebuild matching sockets in place and return the rebuilt ids.

        **Why this is needed**: the key handed to ``Ai`` is fixed when the socket is
        constructed (the AI layer puts it in ``app["api_key"]``), while
        ``AiInfo.api_key`` holds the sentinel — so ``_config_key`` cannot see a token
        change, and a change of login state will not bring up a new socket on its own.
        Calling this method explicitly on login/logout is what makes the next
        conversation carry the new token.

        **Rebuilt in place, not deleted and re-added**: not one field of ``AiInfo``
        changes, so the model list, the Session's ``backend_id``, and the snapshot all
        stay put — the user never sees a model disappear and come back. The only thing
        that changes is the key held by ``Ai``, which is re-resolved through
        ``_resolve_key``.
        """
        async with self._lock:
            targets = [e.info for e in list(self._entries.values()) if predicate(e.info)]
            for info in targets:
                old = self._entries.pop(info.id, None)
                if old is None:
                    continue
                old.scope.cancel()
                await _remove_socket(info.socket)
                await _ensure_socket_dir(info.socket)
                self._entries[info.id] = _AiEntry(
                    scope=self._spawn(info),
                    # The same AiInfo goes back unchanged: nothing observable from
                    # outside has changed.
                    info=info,
                )
        for info in targets:
            try:
                await _wait_socket(info.socket)
            except Exception as e:
                logger.warning(f"AI {info.id!r} is not ready after the rebuild: {e!r}")
        if targets:
            logger.info(f"Signed-in state changed; rebuilding {len(targets)} AI socket(s): {[t.id for t in targets]}")
        return [t.id for t in targets]

    async def list_all(self) -> list[AiInfo]:
        return [e.info for e in list(self._entries.values())]

    def get_socket(self, ai_id: str) -> str:
        if ai_id in self._entries:
            return self._entries[ai_id].info.socket
        return _socket_path(self._prefix, "ais", ai_id)

    def has(self, ai_id: str) -> bool:
        return ai_id in self._entries
