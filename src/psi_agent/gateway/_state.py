from __future__ import annotations

import contextlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import anyio
from loguru import logger

from psi_agent._appdata import (
    appdata_state_dir,
    appdata_state_latest_path,
    legacy_state_latest_path,
    resolve_appdata_root,
)

_EMPTY_KEYS = ("ais", "routers", "sessions", "titles", "summaries")

_PREV_SUFFIX = ".prev"
"""Rotated previous generation, written beside ``latest.json`` by ``save``."""


def _unrecoverable_detail(failures: list[tuple[anyio.Path, str]]) -> str:
    """Describe why every state copy on disk was rejected.

    Message text only -- this is **not** raised. An empty snapshot is
    indistinguishable from a fresh install, and the caller persists whatever it
    restored, so the risk here is the next write overwriting the very files a user
    needs in order to recover. That is handled by ``GatewayState._unrecovered``
    making ``save`` refuse to write, which keeps the files untouched without
    turning a corrupt snapshot into a failed Gateway startup.
    """
    detail = "; ".join(f"{path}: {reason}" for path, reason in failures)
    return (
        f"All {len(failures)} Gateway state copies are unusable ({detail}). "
        "The files have been left untouched. Inspect them, restore one by hand, "
        "or move them aside to start from empty state."
    )


def _empty_snapshot() -> dict[str, Any]:
    snapshot: dict[str, Any] = {key: [] for key in _EMPTY_KEYS}
    # The route table has a different shape from the five **list** snapshots above
    # (it is a two-level mapping), so it gets its own key; see the ``save(routes=...)``
    # docstring. It is kept out of ``_EMPTY_KEYS`` because that tuple is used as the
    # list of "values must be list[dict]" keys.
    snapshot["routes"] = {}
    return snapshot


def _write_and_fsync(path: anyio.Path, text: str) -> None:
    """Write *text* to *path* and flush it all the way to the device.

    Blocking on purpose -- callers hand this to a worker thread. ``fsync`` is the
    point of the helper: without it the subsequent rename can be made durable
    while the contents are not, which is how an interrupted write ends up looking
    like a valid but empty file.
    """
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())


def _validate(raw: str) -> tuple[dict[str, Any] | None, str]:
    """Parse *raw* and decide whether it is a usable snapshot.

    Returns ``(data, "")`` when usable, else ``(None, reason)``.

    **Parsing as JSON is deliberately not enough.** ``{"ais": "whoops"}`` parses
    and is a dict, yet every registry derived from it comes out empty -- which is
    precisely the failure this recovery chain exists to prevent, because an empty
    registry read from an intact-looking file is silently indistinguishable from a
    genuinely empty one. So any key that is **present** must also carry the right
    container type.

    Keys that are *absent* are fine: older snapshots predate ``routers`` /
    ``summaries`` / ``routes``, and rejecting them would turn a legitimate upgrade
    into a spurious recovery prompt.

    Malformed *rows* stay tolerated (``load`` drops non-dict entries); only a
    malformed *container* rejects the candidate. A single bad row loses one
    session, whereas a bad container silently loses the whole registry.
    """
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        return None, f"invalid JSON ({e.msg} at line {e.lineno} column {e.colno})"
    if not isinstance(data, dict):
        return None, f"top level is {type(data).__name__}, expected object"
    for key in _EMPTY_KEYS:
        if key in data and not isinstance(data[key], list):
            return None, f"key {key!r} is {type(data[key]).__name__}, expected array"
    if "routes" in data and not isinstance(data["routes"], dict):
        return None, f"key 'routes' is {type(data['routes']).__name__}, expected object"
    return data, ""


@dataclass
class GatewayState:
    """Persist AI / Session / Title snapshots under AppData ``state/``.

    *Writes* install ``{appdata}/state/latest.json`` by atomic replacement, rotating
    the generation it replaces to ``latest.json.prev``, then add a timestamped copy.
    *Loads* walk a recovery chain -- latest, previous, legacy cwd, dated copies --
    and report which copy was used; see ``_candidates`` and ``load``.

    A corrupt current snapshot must never cost the last usable one, so the two
    halves are designed together: ``save`` guarantees a validated previous
    generation exists, and ``load`` is what actually falls back to it. Either half
    alone leaves a gap -- intact copies on disk, empty registry
    at startup.
    """

    _path: anyio.Path = field(default_factory=lambda: anyio.Path("state/latest.json"))
    _history_dir: anyio.Path = field(default_factory=lambda: anyio.Path("state"))
    _legacy_path: anyio.Path = field(default_factory=legacy_state_latest_path)
    _startup_ts: str = field(default_factory=lambda: datetime.now().strftime("%Y%m%d-%H%M%S"))

    _unrecovered: bool = False
    """``load`` found copies on disk but could not use any of them.

    Set only for that case -- a fresh install with no copies at all leaves it
    ``False`` and saves normally. While it is set, ``save`` refuses to write, so
    the unusable files survive for inspection instead of being overwritten by the
    empty snapshot ``load`` had to start from.
    """

    _unrecovered_paths: list[anyio.Path] = field(default_factory=list)
    """The rejected copies, so ``save`` can name the files that need attention."""

    @classmethod
    async def from_appdata(cls, appdata_root: str = "") -> GatewayState:
        """Build a state store rooted at *appdata_root* (empty → resolve)."""
        root = appdata_root.strip() or await resolve_appdata_root()
        history_dir = appdata_state_dir(root)
        return cls(
            _path=appdata_state_latest_path(root),
            _history_dir=history_dir,
            _legacy_path=legacy_state_latest_path(),
        )

    async def _candidates(self) -> list[tuple[anyio.Path, str]]:
        """The recovery chain, in the order it is tried: ``(path, label)``.

        ``latest`` is the normal path. ``previous`` is the generation ``save``
        rotated aside before the last successful write. ``legacy`` is the
        pre-AppData cwd file, kept ahead of the dated copies on purpose: it is a
        deliberate migration input, whereas a dated copy is a fallback artifact.
        Dated copies come last, newest first.

        The dated copies are the gap this chain closes. ``save`` has always written
        them, but the previous ``load`` only ever looked at ``_path`` and
        ``_legacy_path`` -- so an intact dated snapshot could sit on disk
        while startup still returned empty lists.
        """
        chain: list[tuple[anyio.Path, str]] = [
            (self._path, "latest"),
            (self._path.parent / (self._path.name + _PREV_SUFFIX), "previous"),
            (self._legacy_path, "legacy"),
        ]
        dated: list[anyio.Path] = []
        try:
            async for entry in self._history_dir.glob("*.json"):
                if entry.name == self._path.name or entry.name.endswith(_PREV_SUFFIX):
                    continue
                dated.append(entry)
        except OSError as e:
            logger.debug(f"Could not list dated snapshots in {self._history_dir}: {e!r}")
        # Timestamped ``%Y%m%d-%H%M%S`` names sort lexicographically by age.
        chain.extend((path, "dated") for path in sorted(dated, key=lambda p: p.name, reverse=True))
        return chain

    async def load(self) -> dict[str, Any]:
        """Restore the newest usable snapshot, reporting which copy was used.

        Walks the recovery chain and takes the first copy that validates. When
        copies exist but none is usable, logs each rejection and returns an empty
        snapshot with ``_unrecovered`` set, which stops ``save`` from overwriting
        the unusable files. A fresh install -- nothing on disk at all -- returns
        the same empty snapshot but leaves ``_unrecovered`` clear and starts
        normally. The distinction is by file *existence*, not by content. See
        ``_candidates`` and ``_validate``.
        """
        failures: list[tuple[anyio.Path, str]] = []
        data: dict[str, Any] | None = None
        for path, label in await self._candidates():
            try:
                raw = await path.read_text(encoding="utf-8")
            except FileNotFoundError:
                continue
            except OSError as e:
                # Existing but unreadable (locked, bad permissions, I/O error) is a
                # failure, not an absence: it must not be mistaken for a fresh install.
                failures.append((path, f"unreadable ({e!r})"))
                continue
            except UnicodeDecodeError as e:
                # A copy cut inside a multibyte character (titles are written with
                # ensure_ascii=False) is an invalid copy like any truncated JSON: record it
                # and try the next one instead of failing startup.
                failures.append((path, f"not valid UTF-8 ({e.reason} at byte {e.start})"))
                logger.warning(f"Gateway state copy {path} ({label}) rejected: not valid UTF-8")
                continue
            candidate, reason = _validate(raw)
            if candidate is None:
                failures.append((path, reason))
                logger.warning(f"Gateway state copy {path} ({label}) rejected: {reason}")
                continue
            data = candidate
            if label == "latest":
                logger.debug(f"Loaded Gateway state from {path}")
            elif label == "legacy":
                logger.info(f"Loaded Gateway state from legacy path {path} (will save to {self._path})")
            elif label == "previous":
                logger.warning(f"Recovered Gateway state from the previous generation {path}")
            else:
                logger.warning(f"Recovered Gateway state from the dated snapshot {path}")
            if failures:
                logger.warning(
                    f"Skipped {len(failures)} unusable state copy/copies before {path}: "
                    + "; ".join(f"{bad} ({why})" for bad, why in failures)
                )
            break
        if data is None:
            if failures:
                # Start empty rather than failing startup, but mark the store so
                # ``save`` will not overwrite the files a recovery would need.
                self._unrecovered = True
                self._unrecovered_paths = [path for path, _ in failures]
                logger.error(_unrecoverable_detail(failures))
                for path, reason in failures:
                    logger.error(f"Gateway state copy {path} unusable: {reason}")
                return _empty_snapshot()
            logger.debug(f"State file {self._path} not found, starting fresh")
            return _empty_snapshot()
        snapshot = _empty_snapshot()
        for key in _EMPTY_KEYS:
            rows = data.get(key, [])
            if isinstance(rows, list):
                snapshot[key] = [row for row in rows if isinstance(row, dict)]

        normalized_routers: list[dict[str, Any]] = []
        for router in snapshot["routers"]:
            raw_upstreams = router.get("upstreams", [])
            upstreams = (
                [
                    {
                        "backend_type": (
                            item.get("backend_type", "") if "backend_type" in item or "backend_id" in item else "ai"
                        ),
                        "backend_id": (
                            item.get("backend_id", "")
                            if "backend_type" in item or "backend_id" in item
                            else item.get("ai_id", "")
                        ),
                        "description": item.get("description", ""),
                    }
                    for item in raw_upstreams
                    if isinstance(item, dict)
                ]
                if isinstance(raw_upstreams, list)
                else []
            )
            normalized_routers.append(
                {
                    "id": router.get("id", ""),
                    "name": router.get("name", ""),
                    "mode": router.get("mode", ""),
                    "router_ai_id": router.get("router_ai_id"),
                    "upstreams": upstreams,
                    "router_timeout": router.get("router_timeout"),
                    "target_timeout": router.get("target_timeout"),
                    "max_context_chars": router.get(
                        "max_context_chars",
                        router.get("max_context_length", 12_000),
                    ),
                }
            )
        snapshot["routers"] = normalized_routers
        # The route table is a **two-level mapping** (namespace -> route key -> session_id),
        # a different shape from the five list snapshots above; keep only entries where
        # both levels are str->str and discard anything hand-edited into an invalid shape.
        raw_routes = data.get("routes", {})
        routes: dict[str, dict[str, str]] = {}
        if isinstance(raw_routes, dict):
            for namespace, entries in raw_routes.items():
                if not isinstance(namespace, str) or not isinstance(entries, dict):
                    continue
                routes[namespace] = {
                    str(key): str(sid) for key, sid in entries.items() if isinstance(key, str) and isinstance(sid, str)
                }
        snapshot["routes"] = routes
        return snapshot

    async def save(
        self,
        ais: list[dict[str, Any]],
        sessions: list[dict[str, str]],
        titles: list[dict[str, str]],
        routers: list[dict[str, Any]] | None = None,
        summaries: list[dict[str, str]] | None = None,
        routes: dict[str, dict[str, str]] | None = None,
    ) -> None:
        """Snapshot the managers into ``state/latest.json``.

        ``routes`` is the two-level mapping of the **channel-side route table**
        (namespace -> route key -> session_id); the per-surface level is produced by
        each surface's own route manager via ``routes_snapshot()``. Wrapping the keys
        in a namespace instead of flattening them is deliberate: this module is
        skeleton code and **knows nothing about any product surface** — "whose key is
        this" is decided by the assembly layer (see ``Gateway.run``). When another
        product surface needs to persist its own route table, it adds a namespace;
        the structure here does not have to change.

        Does nothing when ``load`` could not recover any state: see ``_unrecovered``.
        """
        if self._unrecovered:
            files = ", ".join(str(path) for path in self._unrecovered_paths)
            logger.error(
                f"Skipped this snapshot write because no state could be recovered at startup "
                f"(latest, .prev and dated all left untouched); resolve these files first: {files}"
            )
            return
        routers = routers or []
        summaries = summaries or []
        normalized_routes: dict[str, dict[str, str]] = {}
        for namespace, entries in (routes or {}).items():
            if not namespace:
                continue
            normalized_routes[namespace] = {
                str(key): str(sid) for key, sid in entries.items() if str(key).strip() and str(sid).strip()
            }
        normalized_routers: list[dict[str, Any]] = []
        for router in routers:
            if not isinstance(router, dict):
                continue
            raw_upstreams = router.get("upstreams", [])
            upstreams = (
                [
                    {
                        "backend_type": item.get("backend_type", ""),
                        "backend_id": item.get("backend_id", ""),
                        "description": item.get("description", ""),
                    }
                    for item in raw_upstreams
                    if isinstance(item, dict)
                ]
                if isinstance(raw_upstreams, list)
                else []
            )
            normalized_routers.append(
                {
                    "id": router.get("id", ""),
                    "name": router.get("name", ""),
                    "mode": router.get("mode", ""),
                    "router_ai_id": router.get("router_ai_id"),
                    "upstreams": upstreams,
                    "router_timeout": router.get("router_timeout"),
                    "target_timeout": router.get("target_timeout"),
                    "max_context_chars": router.get("max_context_chars", 12_000),
                }
            )
        data = {
            "ais": [
                {
                    "id": a["id"],
                    "provider": a["provider"],
                    "model": a["model"],
                    # **A reference, never the key itself**. The value lives in
                    # the SecretStore; the snapshot holds only ``ai/{id}/api_key``,
                    # which is derived from the id and carries no secret material.
                    #
                    # Renamed rather than blanked: ``api_key: ""`` cannot distinguish
                    # "no key configured" from "the key is held elsewhere", and that
                    # distinction *is* the configuration status the management API is
                    # supposed to report.
                    #
                    # Note this is written into **both** the latest snapshot and the
                    # dated copy below -- they share one ``json_str``, which is why
                    # a plaintext key would otherwise appear in two files.
                    "api_key_ref": a.get("api_key_ref", ""),
                    "base_url": a["base_url"],
                    # Compaction threshold. Whitelisted explicitly like the rest:
                    # omitting it here would silently reset a configured threshold
                    # to the default on every Gateway restart.
                    "max_context_tokens": a.get("max_context_tokens", -1),
                }
                for a in ais
            ],
            "routers": normalized_routers,
            "sessions": [
                {
                    "id": s["id"],
                    "backend_type": s.get("backend_type", "ai"),
                    "backend_id": s.get("backend_id", s.get("ai_id", "")),
                    "workspace": s["workspace"],
                    # Selected capability pack. Dropping this field made every
                    # restart load the Gateway default pack instead.
                    "agent": s.get("agent", ""),
                }
                for s in sessions
            ],
            "titles": [{"id": t["id"], "title": t["title"]} for t in titles],
            "summaries": [{"id": s["id"], "summary": s["summary"]} for s in summaries],
            "routes": normalized_routes,
        }
        json_str = json.dumps(data, ensure_ascii=False, indent=2)
        if not await self._write_latest(json_str):
            # The dated copy shares this ``json_str`` with ``latest``. Writing it
            # only after ``latest`` is in place keeps the chain honest: a dated
            # snapshot that ``load`` may later recover from always corresponds to
            # bytes that actually became the live state. Writing both independently
            # would let a failed ``latest`` leave a dated copy of state that was
            # never current.
            return
        if self._startup_ts:
            history_path = self._history_dir / f"{self._startup_ts}.json"
            try:
                await self._history_dir.mkdir(parents=True, exist_ok=True)
                await history_path.write_text(json_str, encoding="utf-8")
                logger.debug(f"State saved to {history_path}")
            except Exception as e:
                logger.warning(f"Failed to save history to {history_path}: {e!r}")

    async def _write_latest(self, json_str: str) -> bool:
        """Install *json_str* as ``latest.json``, rotating the current copy aside.

        tmp -> fsync -> re-read and validate -> rotate current to ``.prev`` ->
        atomic rename into place. Returns whether ``latest.json`` now holds
        *json_str*.

        The ordering is what makes an interrupted write survivable. Each step is
        either not yet visible to ``load`` or atomic, so a crash at any point
        leaves ``latest`` and ``.prev`` both holding a complete generation -- never
        a half-written file in the live path. Validating the bytes back off disk
        before rotating means a truncated or short write is caught while the good
        previous copy is still in place, rather than after it has been replaced.
        """
        tmp_path = self._path.parent / f"{self._path.name}.{os.getpid()}.tmp"
        prev_path = self._path.parent / (self._path.name + _PREV_SUFFIX)
        try:
            await self._path.parent.mkdir(parents=True, exist_ok=True)
            # fsync the data before anything references it: on a crash, a rename
            # can otherwise land while the contents are still only in the page
            # cache, which is exactly how a zero-length "valid" file appears.
            # Opening and fsyncing are blocking syscalls, so they go to a worker
            # thread rather than stalling the event loop.
            await anyio.to_thread.run_sync(_write_and_fsync, tmp_path, json_str)  # ty: ignore[unresolved-attribute]
            verify, reason = _validate(await tmp_path.read_text(encoding="utf-8"))
            if verify is None:
                logger.error(f"Refusing to install state {tmp_path}: {reason}. Kept {self._path} as it was.")
                await tmp_path.unlink(missing_ok=True)
                return False
            if await self._path.is_file():
                # ``replace`` rather than ``rename``: on Windows renaming onto an
                # existing path raises, which would leave no previous generation.
                os.replace(self._path, prev_path)
            os.replace(tmp_path, self._path)
            logger.debug(f"State saved to {self._path} (previous generation kept at {prev_path})")
            return True
        except Exception as e:
            logger.warning(f"Failed to save state to {self._path}: {e!r}")
            with contextlib.suppress(OSError):
                await tmp_path.unlink(missing_ok=True)
            return False
