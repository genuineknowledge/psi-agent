"""Agent-scoped cloud tool clients; credentials never enter tool configuration."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import anyio
from loguru import logger

from psi_agent._tls import client_ssl_context
from psi_agent.i18n import language_from_env, t

VISION_MODEL = "minimax-vision"
SEARCH_ENDPOINTS = frozenset(
    {
        "search",
        "images",
        "videos",
        "places",
        "maps",
        "reviews",
        "news",
        "shopping",
        "lens",
        "scholar",
        "patents",
        "autocomplete",
    }
)
_CLIENTS: dict[str, CloudToolClient] = {}
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_STATUS_KEYS = {
    401: "cloud.session_expired",
    429: "cloud.rate_limited",
    413: "cloud.request_too_large",
    422: "cloud.bad_request",
}


def _t(key: str) -> str:
    return t(key, language_from_env())


class CloudToolError(Exception):
    def __init__(self, message: str, *, status: int = 502) -> None:
        super().__init__(message)
        self.status = status

    def to_dict(self) -> dict[str, str]:
        return {"error": "unauthorized" if self.status == 401 else "cloud_tool_error", "message": str(self)}


class CloudToolClient:
    def __init__(self, *, endpoint: str, token_of: Callable[[], str]) -> None:
        parsed = urlsplit(endpoint)
        loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
            or (parsed.scheme != "https" and not (parsed.scheme == "http" and loopback))
        ):
            raise ValueError("Cloud tools require a trusted HTTPS account-service origin")
        self._endpoint = endpoint.rstrip("/")
        self._token_of = token_of
        self._session: aiohttp.ClientSession | None = None

    async def post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        allowed_search = (
            path.startswith("/search/v1/google/") and path.removeprefix("/search/v1/google/") in SEARCH_ENDPOINTS
        )
        if not allowed_search and path not in {"/search/v1/scrape", "/llm/v1/chat/completions"}:
            raise CloudToolError(_t("cloud.unsupported_path"), status=422)
        token = self._token_of()
        if not token:
            raise CloudToolError(_t("cloud.login_required"), status=401)
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(ssl=client_ssl_context()),
                timeout=aiohttp.ClientTimeout(total=120),
                trust_env=True,
            )
        try:
            async with self._session.post(
                self._endpoint + path,
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    logger.warning("Cloud tool request failed: path={} status={}", path, response.status)
                    key = _STATUS_KEYS.get(response.status, "cloud.unavailable")
                    raise CloudToolError(_t(key), status=response.status)
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > _MAX_RESPONSE_BYTES:
                        raise CloudToolError(_t("cloud.response_too_large"))
                data = json.loads(body)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            logger.warning("Cloud tool transport failed: path={} type={}", path, type(exc).__name__)
            raise CloudToolError(_t("cloud.unreachable")) from None
        if not isinstance(data, dict):
            raise CloudToolError(_t("cloud.bad_response"))
        return data

    async def aclose(self) -> None:
        for agent, client in tuple(_CLIENTS.items()):
            if client is self:
                del _CLIENTS[agent]
        if self._session is not None:
            with anyio.CancelScope(shield=True):
                await self._session.close()
            self._session = None


def bind_cloud_tools(*, agent: str, endpoint: str, token_of: Callable[[], str]) -> CloudToolClient:
    key = os.path.normcase(os.path.realpath(agent))
    if key in _CLIENTS:
        raise RuntimeError("Cloud tools are already bound for this agent package")
    client = CloudToolClient(endpoint=endpoint, token_of=token_of)
    _CLIENTS[key] = client
    return client


async def post_cloud_tool(agent: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
    client = _CLIENTS.get(os.path.normcase(str(await anyio.Path(agent).resolve())))
    if client is None:
        raise CloudToolError(_t("cloud.desktop_login_required"), status=401)
    return await client.post(path, payload)
