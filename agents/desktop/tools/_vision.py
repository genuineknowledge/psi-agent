"""Image understanding through the account service, or explicit personal BYOK."""

from __future__ import annotations

import base64
import json
import mimetypes
import os
from dataclasses import dataclass
from typing import Any

import _minimax as _mx
import _multimodal_env as _env
import _runtime_paths as _paths
import aiohttp
import anyio
from loguru import logger

from psi_agent.gateway.desktop._cloud_tools import VISION_MODEL, CloudToolError, post_cloud_tool

_ALLOWED_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_DEFAULT_QUESTION = "Describe this image in detail."
_BACKEND = _mx.PROVIDER_NAME


@dataclass(frozen=True)
class VisionResult:
    ok: bool
    text: str
    backend: str
    message: str
    image_path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "text": self.text,
            "backend": self.backend,
            "message": self.message,
            "image_path": self.image_path,
        }


def resolve_workspace(raw: str) -> anyio.Path:
    return _paths.resolve_workspace(raw)


def _normalize_question(question: str) -> str:
    q = question.strip()
    return q if q else _DEFAULT_QUESTION


def _suffix_allowed(path: anyio.Path) -> bool:
    return path.suffix.lower() in _ALLOWED_SUFFIXES


async def _call_vision_api(
    *,
    image_path: str,
    question: str,
    cfg: _env.VisionApiConfig | None,
) -> VisionResult:
    path = anyio.Path(image_path)
    raw = await path.read_bytes()
    mime, _ = mimetypes.guess_type(image_path)
    mime_type = mime or "application/octet-stream"
    data_url = f"data:{mime_type};base64,{base64.b64encode(raw).decode()}"

    payload = {
        "model": cfg.model if cfg is not None else VISION_MODEL,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": data_url, "detail": "default"},
                    },
                    {"type": "text", "text": question},
                ],
            }
        ],
        "max_tokens": 1024,
    }
    try:
        if cfg is None:
            data = await post_cloud_tool(
                os.path.dirname(os.path.dirname(__file__)), "/llm/v1/chat/completions", payload
            )
        else:
            timeout = aiohttp.ClientTimeout(total=120)
            async with (
                aiohttp.ClientSession(timeout=timeout) as session,
                session.post(
                    _mx.chat_completions_url(cfg.api_host),
                    headers=_mx.auth_headers(cfg.api_key),
                    json=payload,
                    allow_redirects=False,
                ) as resp,
            ):
                body = await resp.text()
                if resp.status >= 400:
                    logger.error("MiniMax vision HTTP {}", resp.status)
                    return VisionResult(
                        ok=False,
                        text="",
                        backend=_BACKEND,
                        message=f"MiniMax vision API HTTP {resp.status}",
                        image_path=image_path,
                    )
                data = json.loads(body)
    except CloudToolError as exc:
        return VisionResult(ok=False, text="", backend=_BACKEND, message=str(exc), image_path=image_path)
    except json.JSONDecodeError as e:
        return VisionResult(
            ok=False,
            text="",
            backend=_BACKEND,
            message=f"MiniMax vision API invalid JSON: {e}",
            image_path=image_path,
        )
    except Exception as e:
        logger.error(f"MiniMax vision API request failed: {e!r}")
        return VisionResult(
            ok=False,
            text="",
            backend=_BACKEND,
            message=f"MiniMax vision API request failed: {e!r}",
            image_path=image_path,
        )

    if not isinstance(data, dict):
        return VisionResult(
            ok=False,
            text="",
            backend=_BACKEND,
            message="MiniMax vision API response is not a JSON object",
            image_path=image_path,
        )

    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return VisionResult(
            ok=False,
            text="",
            backend=_BACKEND,
            message="MiniMax vision API response missing choices",
            image_path=image_path,
        )
    first = choices[0]
    if not isinstance(first, dict):
        return VisionResult(
            ok=False,
            text="",
            backend=_BACKEND,
            message="MiniMax vision API choice shape invalid",
            image_path=image_path,
        )
    message = first.get("message")
    if not isinstance(message, dict):
        return VisionResult(
            ok=False,
            text="",
            backend=_BACKEND,
            message="MiniMax vision API message shape invalid",
            image_path=image_path,
        )
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        return VisionResult(
            ok=False,
            text="",
            backend=_BACKEND,
            message="MiniMax vision API returned empty content",
            image_path=image_path,
        )

    text = _mx.strip_thinking(content)
    if not text:
        return VisionResult(
            ok=False,
            text="",
            backend=_BACKEND,
            message="MiniMax vision API returned only thinking content",
            image_path=image_path,
        )

    logger.info(f"MiniMax vision ok: {len(text)} chars for {image_path}")
    return VisionResult(
        ok=True,
        text=text,
        backend=_BACKEND,
        message="OK",
        image_path=image_path,
    )


async def describe_image_impl(
    image_path: str,
    question: str = "",
    workspace_raw: str = "",
) -> VisionResult:
    ws = resolve_workspace(workspace_raw)
    resolved_ws = str(await ws.resolve())
    _env.apply_workspace_env_file(resolved_ws)
    path = anyio.Path(image_path.strip())
    if not image_path.strip():
        return VisionResult(
            ok=False,
            text="",
            backend="",
            message="image_path must be non-empty",
            image_path="",
        )
    if not await path.exists():
        return VisionResult(
            ok=False,
            text="",
            backend="",
            message=f"image not found: {image_path}",
            image_path=image_path,
        )
    if not await path.is_file():
        return VisionResult(
            ok=False,
            text="",
            backend="",
            message=f"not a file: {image_path}",
            image_path=image_path,
        )
    if not _suffix_allowed(path):
        return VisionResult(
            ok=False,
            text="",
            backend="",
            message=f"unsupported image type (allowed: {', '.join(sorted(_ALLOWED_SUFFIXES))})",
            image_path=image_path,
        )

    stat = await path.stat()
    if stat.st_size > _MAX_IMAGE_BYTES:
        return VisionResult(
            ok=False,
            text="",
            backend="",
            message=f"image too large ({stat.st_size} bytes; max {_MAX_IMAGE_BYTES})",
            image_path=image_path,
        )

    resolved = str(await path.resolve())
    q = _normalize_question(question)
    mime, _ = mimetypes.guess_type(resolved)
    logger.debug(f"describe_image: path={resolved} mime={mime} size={stat.st_size}")

    mode = _env.vision_mode()
    if mode == "cloud":
        return await _call_vision_api(image_path=resolved, question=q, cfg=None)
    if mode != "byok":
        return VisionResult(
            ok=False, text="", backend="", message="VISION_MODE 必须为 cloud 或 byok", image_path=resolved
        )
    api_cfg = _env.read_vision_api_config()
    if not api_cfg.ready:
        return VisionResult(
            ok=False,
            text="",
            backend="",
            message=api_cfg.not_ready_message(),
            image_path=resolved,
        )

    return await _call_vision_api(image_path=resolved, question=q, cfg=api_cfg)


def dumps_result(result: VisionResult) -> str:
    return json.dumps(result.to_dict(), ensure_ascii=False)
