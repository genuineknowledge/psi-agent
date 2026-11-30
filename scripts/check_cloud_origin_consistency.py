#!/usr/bin/env python3
# ruff: noqa: T201  —— CLI: stdout is the user interface.
"""Fail when the account endpoint, LLM forwarder and SPA build disagree.

The Gateway only swaps the free-model placeholder for a login token when the
SPA's ``base_url`` is same-origin with the account service (``_free_model.py``).
A mismatch is silent at build time and answers 401 in production, so official
builds run this before packaging.

Sources (empty values are ignored):

* ``PSI_AUTH_ENDPOINT`` / ``PSI_CLOUD_FORWARDER_BASE_URL``
* ``PSI_OFFICIAL_CLOUD_ORIGIN``
* ``_official_defaults.json``
* ``spa-v2/.env.production.local`` (``VITE_CLOUD_BASE_URL``)
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULTS_FILE = REPO_ROOT / "src" / "psi_agent" / "_official_defaults.json"
SPA_ENV_FILE = REPO_ROOT / "src" / "psi_agent" / "gateway" / "desktop" / "spa-v2" / ".env.production.local"


def origin_of(url: str) -> str:
    parts = urlsplit(url.strip())
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}".lower()


def _read_defaults() -> str:
    try:
        data = json.loads(DEFAULTS_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    value = data.get("cloud_origin", "")
    return value.strip() if isinstance(value, str) else ""


def _read_spa_env() -> str:
    try:
        for line in SPA_ENV_FILE.read_text(encoding="utf-8").splitlines():
            if line.startswith("VITE_CLOUD_BASE_URL="):
                return line.split("=", 1)[1].strip()
    except OSError:
        return ""
    return ""


def collect() -> dict[str, str]:
    entries = {
        "PSI_AUTH_ENDPOINT": os.environ.get("PSI_AUTH_ENDPOINT", "").strip(),
        "PSI_CLOUD_FORWARDER_BASE_URL": os.environ.get("PSI_CLOUD_FORWARDER_BASE_URL", "").strip(),
        "PSI_OFFICIAL_CLOUD_ORIGIN": os.environ.get("PSI_OFFICIAL_CLOUD_ORIGIN", "").strip(),
        "_official_defaults.json": _read_defaults(),
        "spa-v2/.env.production.local": _read_spa_env(),
    }
    return {name: origin_of(value) for name, value in entries.items() if value}


def main() -> int:
    origins = collect()
    if not origins:
        print("no cloud origin configured: OK (auth/free model stay disabled)")
        return 0
    unique = sorted(set(origins.values()))
    if len(unique) > 1:
        print("cloud origins disagree:", file=sys.stderr)
        for name, origin in origins.items():
            print(f"  {name}: {origin}", file=sys.stderr)
        return 1
    print(f"cloud origin consistent: {unique[0]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
