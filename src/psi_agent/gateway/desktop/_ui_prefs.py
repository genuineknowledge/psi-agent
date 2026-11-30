"""UIPrefs — local on-disk storage of the SPA's UI preferences (the interface
language and a few flags).

``survey_done`` / ``GET|POST /ui/prefs/survey`` have no caller in SPA v2, which shows
no survey. They are kept in case old installed clients still call them.

**Why not ``localStorage``.** The installer starts the Gateway without ``--listen``,
so ``__init__`` falls back to ``_random_port()`` — every startup is a new port. The
browser's ``localStorage`` is bucketed by origin (scheme+host+**port**), so a value
written by the previous run cannot be read by the next one, and old values pile up
under orphaned origins.

**Why not ``state/latest.json``.** That snapshot holds manager state under 5 fixed
keys (``ais/routers/sessions/titles/summaries``) and writes an additional
timestamped copy on every startup. UI preferences are neither a manager snapshot nor
worth keeping version history for.

**Why not encrypted the way ``_auth_store`` is.** What is stored here are booleans
and a language code, not credentials; reaching for the keychain would only spread
platform-specific code into a second file.

The language and the flags are stored per **machine**, not per logged-in user:
authentication in this project is bolted on and can be switched off entirely
(``PSI_AUTH_ENDPOINT=""``), and binding to a user_id would leave these values
nowhere to live in purely local mode. The cost is that another account on the same
machine shares them.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import anyio
from loguru import logger

from psi_agent._appdata import appdata_ui_prefs_path, resolve_appdata_root
from psi_agent.i18n import DEFAULT_LANGUAGE, normalize_language

# Known flag names. Kept to a whitelist so the SPA cannot use this endpoint as a
# general-purpose KV store and write whatever it likes.
_SURVEY_DONE = "survey_done"
_LANGUAGE = "language"
_LANGUAGE_UPDATED_AT = "language_updated_at"
_INSTALL_LANGUAGE_SEEN = "install_language_seen"


@dataclass
class UIPrefs:
    """Persist one-shot SPA UI flags as a flat JSON object under AppData."""

    _path: anyio.Path = field(default_factory=lambda: anyio.Path("ui-prefs.json"))

    @classmethod
    async def from_appdata(cls, appdata_root: str = "") -> UIPrefs:
        """Build a prefs store rooted at *appdata_root* (empty → resolve)."""
        root = appdata_root.strip() or await resolve_appdata_root()
        return cls(_path=appdata_ui_prefs_path(root))

    async def _read(self) -> dict[str, Any]:
        """Whole-file read. Any failure degrades to empty prefs, never raises.

        A corrupt or unreadable prefs file must not break the SPA: worst case the
        user's language and flags fall back to their defaults.
        """
        try:
            raw = await self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            logger.debug(f"UI prefs {self._path} not found, starting fresh")
            return {}
        except OSError as e:
            logger.warning(f"Failed to read UI prefs {self._path}: {e!r}")
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning(f"UI prefs {self._path} is corrupt, starting fresh")
            return {}
        if not isinstance(data, dict):
            logger.warning(f"UI prefs {self._path} is not an object, starting fresh")
            return {}
        return data

    async def _write(self, data: dict[str, Any]) -> None:
        await self._path.parent.mkdir(parents=True, exist_ok=True)
        await self._path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    async def survey_done(self) -> bool:
        """True once the user has dismissed the survey popup on this machine."""
        return (await self._read()).get(_SURVEY_DONE) is True

    async def set_survey_done(self, done: bool = True) -> None:
        """Persist the survey flag. Idempotent — repeated calls rewrite the same value."""
        data = await self._read()
        data[_SURVEY_DONE] = bool(done)
        await self._write(data)
        logger.info(f"UI prefs: {_SURVEY_DONE}={done} → {self._path}")

    async def language(self) -> str:
        """User-chosen UI language, or ``""`` when the user never chose one.

        Returning empty (rather than a default) lets callers fall back to the
        installer-written language, CLI flag, or ``zh-CN`` in priority order.
        """
        raw = (await self._read()).get(_LANGUAGE)
        if not isinstance(raw, str) or not raw.strip():
            return ""
        return normalize_language(raw)

    async def effective_language(self, startup: str = "") -> str:
        """The language the UI shows right now: saved choice > *startup* > ``zh-CN``.

        *startup* is the language resolved at boot (``--language`` / ``HAITUN_LANG`` /
        installer file). Both ``GET /ui/prefs/language`` and the native tray resolve
        through this one method, so the page and the tray menu cannot disagree.
        """
        saved = await self.language()
        return normalize_language(saved or startup or DEFAULT_LANGUAGE)

    async def set_language(self, language: str) -> str:
        """Persist the UI language with a timestamp. Returns the stored code."""
        normalized = normalize_language(language)
        data = await self._read()
        data[_LANGUAGE] = normalized
        data[_LANGUAGE_UPDATED_AT] = datetime.now(UTC).isoformat()
        await self._write(data)
        logger.info(f"UI prefs: {_LANGUAGE}={normalized} → {self._path}")
        return normalized or DEFAULT_LANGUAGE

    async def language_updated_at(self) -> str:
        """ISO-8601 timestamp of the last in-app language change (empty if never)."""
        raw = (await self._read()).get(_LANGUAGE_UPDATED_AT)
        return raw if isinstance(raw, str) else ""

    async def install_language_seen(self) -> str:
        """Last installer language this Gateway has already applied (empty if never)."""
        raw = (await self._read()).get(_INSTALL_LANGUAGE_SEEN)
        return raw if isinstance(raw, str) else ""

    async def set_install_language_seen(self, language: str) -> None:
        """Record the installer language currently applied, so a same-language
        update does not override the user's in-app choice."""
        data = await self._read()
        data[_INSTALL_LANGUAGE_SEEN] = normalize_language(language)
        await self._write(data)
        logger.info(f"UI prefs: {_INSTALL_LANGUAGE_SEEN}={language} → {self._path}")
