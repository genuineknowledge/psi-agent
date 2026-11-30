"""Describe an image file via vision API (image-to-text)."""

from __future__ import annotations

# ruff: noqa: E402
import sys
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import _vision as _v


async def describe_image(image_path: str, question: str = "") -> str:
    """Return a text description or answer about an image file.

    Pass an **absolute image path** and an optional **question** (what to extract).
    Do **not** use ``read`` on PNG/JPEG for vision — this tool reads bytes and
    calls the vision API inside the helper.

    Default ``VISION_MODE`` is ``cloud``: the image goes to the configured cloud
    vision route and this tool does not read a user API key. Set ``VISION_MODE=byok``
    to send it to MiniMax ``POST /v1/chat/completions`` with the user's own key instead.
    Returns ``ok: false`` with a clear ``message`` when that route is unavailable
    or the upstream API fails. The key itself is not part of this description.

    Where the image goes: this is the initial destination, either the cloud route
    (``cloud``) or the configured MiniMax host (``byok``). Neither route follows
    redirects: a redirect response is reported as a failure and the image is not sent
    on to the redirect target. The host is ``MINIMAX_API_HOST``, or ``VISION_BASE_URL`` /
    ``VISION_API_HOST`` / ``MINIMAX_BASE_URL`` when it is unset (default CN host); the key is
    ``MINIMAX_API_KEY``, or ``VISION_API_KEY`` when that is unset. With no key
    configured in ``byok`` mode, no image is sent. A setting already present in the
    process environment takes precedence over the same name in ``.env.multimodal``,
    which only fills in names the process left unset (or set to a placeholder). When
    that file exists, ``VISION_BASE_URL`` / ``VISION_API_KEY`` set in the process but
    not listed in the file are discarded.

    Env: process environment or workspace ``.env.multimodal`` (auto-loaded).
    ``VISION_MODE`` (``cloud`` or ``byok``), ``MINIMAX_API_KEY`` (or ``VISION_API_KEY``,
    byok only), ``MINIMAX_API_HOST`` (byok, default CN host),
    ``VISION_MODEL`` (default ``MiniMax-M3``).

    中文关键词: 图片, 看图, 描述图片, 识图
    Args:
        image_path: Absolute path to png/jpg/jpeg/gif/webp (max 20 MB).
        question: What to ask about the image; empty = default describe prompt.

    Returns:
        JSON with ok, text, backend, message, image_path.
    """
    result = await _v.describe_image_impl(image_path=image_path, question=question)
    return _v.dumps_result(result)
