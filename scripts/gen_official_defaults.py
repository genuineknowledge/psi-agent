#!/usr/bin/env python3
# ruff: noqa: T201  —— CLI: stdout is the user interface.
"""Inject the official cloud origin into a build, without committing it.

Official release builds set ``PSI_OFFICIAL_CLOUD_ORIGIN`` (a GitHub secret) and
run this script before ``npm run build`` / ``uv build`` / PyInstaller / Nuitka.
It writes two build-time artifacts:

* ``src/psi_agent/_official_defaults.json`` — read by
  ``psi_agent._cloud_endpoints`` (auth endpoint + free-model base URL).
* ``src/psi_agent/gateway/desktop/spa-v2/.env.production.local`` — read by Vite.

With no origin (open-source / self-hosted builds) it writes empty values, which
means auth is not mounted and the SPA hides the free-model entry. It never
invents a fallback domain.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULTS_FILE = REPO_ROOT / "src" / "psi_agent" / "_official_defaults.json"
SPA_ENV_FILE = REPO_ROOT / "src" / "psi_agent" / "gateway" / "desktop" / "spa-v2" / ".env.production.local"


def normalize_origin(raw: str) -> str:
    value = raw.strip().rstrip("/")
    if not value:
        return ""
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError(f"origin must be http(s)://host[:port], got {raw!r}")
    if parts.path or parts.query or parts.fragment:
        raise ValueError(f"origin must not contain a path/query/fragment, got {raw!r}")
    return f"{parts.scheme}://{parts.netloc}".lower()


def write_defaults(origin: str) -> None:
    DEFAULTS_FILE.write_text(
        json.dumps({"cloud_origin": origin} if origin else {}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    forwarder = f"{origin}/llm/v1" if origin else ""
    SPA_ENV_FILE.write_text(f"VITE_CLOUD_BASE_URL={forwarder}\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--origin",
        default=os.environ.get("PSI_OFFICIAL_CLOUD_ORIGIN", ""),
        help="cloud origin, e.g. https://cloud.example.test (default: env PSI_OFFICIAL_CLOUD_ORIGIN)",
    )
    args = parser.parse_args()
    origin = normalize_origin(args.origin)
    write_defaults(origin)
    if origin:
        print(f"official cloud origin: {origin}")
    else:
        print("PSI_OFFICIAL_CLOUD_ORIGIN is empty: auth/free model stay disabled in this build")


if __name__ == "__main__":
    main()
