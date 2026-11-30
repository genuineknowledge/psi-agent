"""SPA index.html shell: inject Gateway ``app_name`` into the built page title."""

from __future__ import annotations

import html

DEFAULT_APP_NAME = "Haitun Agent"
APP_NAME_PLACEHOLDER = "__GATEWAY_APP_NAME__"


def inject_app_name(html_text: str, app_name: str) -> str:
    """Replace the title placeholder with an HTML-escaped application name."""
    safe = html.escape(app_name, quote=True)
    return html_text.replace(APP_NAME_PLACEHOLDER, safe)
