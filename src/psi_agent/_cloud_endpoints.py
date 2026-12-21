"""Cloud service endpoints — one source, no environment-specific literals.

The product talks to two endpoints that belong to the deployment, not to the
code: the account service (login) and its LLM forwarder (free model). Official
builds inject the origin into ``_official_defaults.json`` and
``spa-v2/.env.production.local`` via ``scripts/gen_official_defaults.py``; the
public repository ships an empty ``{}`` and self-hosted deployments set the
environment variables below.

Precedence:

* ``PSI_AUTH_ENDPOINT`` — explicit empty string **disables auth** (existing
  contract; see ``_auth_manager.resolve_endpoint``).
* ``PSI_CLOUD_FORWARDER_BASE_URL`` — full base URL, e.g.
  ``https://cloud.example.test/llm/v1``.
* ``PSI_OFFICIAL_CLOUD_ORIGIN`` — build/run override for the injected origin.

An empty origin means "not configured": auth is not mounted and the SPA hides
the free-model entry. Nothing falls back to a hard-coded company domain.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

_DEFAULTS_FILE = Path(__file__).with_name("_official_defaults.json")


def _load_build_defaults() -> dict[str, str]:
    try:
        raw = json.loads(_DEFAULTS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(key): value.strip() for key, value in raw.items() if isinstance(value, str) and value.strip()}


_BUILD_DEFAULTS = _load_build_defaults()


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def origin_of(url: str) -> str:
    """Return ``scheme://host[:port]`` lower-cased, or ``""`` when not a URL."""
    parts = urlsplit(url.strip())
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}".lower()


def official_cloud_origin() -> str:
    """The injected/overridden origin, normalized without a trailing slash."""
    return (_env("PSI_OFFICIAL_CLOUD_ORIGIN") or _BUILD_DEFAULTS.get("cloud_origin", "")).rstrip("/")


def auth_endpoint() -> str:
    """Account-service endpoint; ``""`` means auth is disabled.

    ``PSI_AUTH_ENDPOINT`` is checked with ``is not None`` on purpose: explicitly
    setting it to an empty string disables auth, which must stay distinguishable
    from "never set" (see the module that uses it).
    """
    raw = os.environ.get("PSI_AUTH_ENDPOINT")
    if raw is not None:
        return raw.strip().rstrip("/")
    return official_cloud_origin()


def cloud_forwarder_base_url() -> str:
    """LLM base URL for the free model; ``""`` means the free model is off."""
    raw = _env("PSI_CLOUD_FORWARDER_BASE_URL")
    if raw:
        return raw.rstrip("/")
    origin = official_cloud_origin()
    return f"{origin}/llm/v1" if origin else ""
