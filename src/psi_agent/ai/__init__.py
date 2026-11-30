"""AI backend — unified multi-provider LLM client served over a Unix socket, TCP or Named Pipe."""

from __future__ import annotations

import os
from dataclasses import dataclass

import anyio
import httpx
from aiohttp import web
from aiohttp.typedefs import Handler
from any_llm.any_llm import AnyLLM
from any_llm.providers.anthropic.base import BaseAnthropicProvider
from any_llm.providers.openai.base import BaseOpenAIProvider
from loguru import logger

from psi_agent._logging import setup_logging
from psi_agent._sockets import create_site
from psi_agent._tls import client_ssl_context
from psi_agent.protocol import DEFAULT_MAX_CONTEXT_TOKENS

from .server import handle_chat_completions


def _build_http_client(provider: str) -> httpx.AsyncClient | None:
    """Prepare an httpx client with its own TLS context for any-llm; return ``None`` when not applicable.

    There is exactly one reason this exists: under the default cipher suite list some
    networks drop TLS handshake packets, which shows up as every chat request timing out
    until the context is switched. See ``psi_agent._tls``.

    **Why it has to be selected per provider**: ``client_args`` is passed straight into the
    provider's client constructor. The OpenAI and Anthropic SDKs accept ``http_client``, but
    Gemini (google-genai) and Mistral do not — passing it unconditionally makes those
    providers raise ``TypeError`` on the spot, which would mean breaking several paths to fix
    one.

    Built once here rather than once per request: creating one per request throws away the
    connection pool and pays a needless TCP + TLS handshake on every conversation, and this
    process talks to exactly one upstream for its whole life.
    """
    try:
        provider_class = AnyLLM.get_provider_class(provider)
    except Exception as e:
        # Failing to resolve the provider class must not stop the service from starting —
        # the real error is left to the first request, where any-llm gives a complete
        # message that names the provider.
        logger.debug(f"Cannot resolve provider {provider!r} for TLS client selection: {e}")
        return None
    if not issubclass(provider_class, (BaseOpenAIProvider, BaseAnthropicProvider)):
        logger.debug(f"Provider {provider!r} takes no http_client; using any-llm defaults")
        return None
    # No timeout is set: timeouts are decided by the layer above (Channel/Gateway), and
    # setting one here would truncate long answers.
    return httpx.AsyncClient(verify=client_ssl_context(), timeout=None)


def build_ai_app(
    *,
    provider: str,
    model: str,
    api_key: str,
    base_url: str,
    max_context_tokens: int = 0,
    handler: Handler = handle_chat_completions,
) -> web.Application:
    """The forwarder app that ``serve_ai`` listens with; release it with ``close_ai_app``."""
    # Long histories exceed aiohttp's 1 MiB default body limit.
    app = web.Application(client_max_size=100 * 1024 * 1024)
    app["provider"] = provider
    app["model"] = model
    app["api_key"] = api_key
    app["base_url"] = base_url
    app["max_context_tokens"] = max_context_tokens
    app["http_client"] = _build_http_client(provider)
    app.router.add_post("/chat/completions", handler)
    return app


async def close_ai_app(app: web.Application) -> None:
    http_client = app["http_client"]
    if http_client is not None:
        await http_client.aclose()


async def serve_ai(
    *,
    socket_path: str,
    provider: str,
    model: str,
    api_key: str,
    base_url: str,
    max_context_tokens: int = 0,
    handler: Handler,
) -> None:
    """Serve an AI backend on a Unix socket, TCP address or Named Pipe (see ``psi_agent._sockets``)."""

    api_key_status = "set" if api_key else "empty"
    logger.info(
        f"Starting AI service on {socket_path} "
        f"(provider={provider!r}, model={model!r}, base_url={base_url}, api_key={api_key_status})"
    )

    app = build_ai_app(
        provider=provider,
        model=model,
        api_key=api_key,
        base_url=base_url,
        max_context_tokens=max_context_tokens,
        handler=handler,
    )
    runner = web.AppRunner(app)
    try:
        await runner.setup()
        site = create_site(runner, socket_path)
        await site.start()
    except Exception as e:
        logger.error(f"Failed to start AI service on {socket_path}: {e}")
        with anyio.CancelScope(shield=True):
            await runner.cleanup()
        raise

    logger.info(f"AI listening on {socket_path}")

    try:
        await anyio.sleep_forever()
    finally:
        logger.info(f"Shutting down AI on {socket_path}")
        with anyio.CancelScope(shield=True):
            await runner.cleanup()
            await close_ai_app(app)
        logger.info(f"AI shutdown complete on {socket_path}")


@dataclass
class Ai:
    """Start an AI backend service that forwards to any LLM provider."""

    session_socket: str
    """Address to listen on: Unix socket path (POSIX), ``http(s)://host:port``, or ``\\\\.\\pipe\\name`` (Windows)."""

    provider: str = ""
    """Provider key (openai, anthropic, gemini, etc.). Falls back to PSI_AI_PROVIDER env var."""

    model: str = ""
    """Model name. Falls back to PSI_AI_MODEL env var."""

    api_key: str = ""
    """API key for the upstream service. Falls back to PSI_AI_API_KEY env var."""

    base_url: str = ""
    """Base URL of the upstream API. Falls back to PSI_AI_BASE_URL env var."""

    verbose: bool = False
    """Enable DEBUG-level logging."""

    max_context_tokens: int = -1
    """Prompt token threshold for triggering compaction (default 200K).
    -1 = use PSI_MAX_CONTEXT_TOKENS env var or 200K. 0 disables compaction.
    CLI: --max-context-tokens."""

    async def run(self) -> None:
        """Start the server and block until cancelled."""
        setup_logging(verbose=self.verbose)
        provider = self.provider or os.environ.get("PSI_AI_PROVIDER", "")
        model = self.model or os.environ.get("PSI_AI_MODEL", "")
        api_key = self.api_key or os.environ.get("PSI_AI_API_KEY", "")
        base_url = self.base_url or os.environ.get("PSI_AI_BASE_URL", "")
        if self.max_context_tokens == -1:
            env_val = os.environ.get("PSI_MAX_CONTEXT_TOKENS", "")
            if env_val:
                try:
                    self.max_context_tokens = int(env_val)
                except ValueError:
                    logger.warning(
                        f"Invalid PSI_MAX_CONTEXT_TOKENS={env_val!r}, using default {DEFAULT_MAX_CONTEXT_TOKENS}"
                    )
                    self.max_context_tokens = DEFAULT_MAX_CONTEXT_TOKENS
            else:
                self.max_context_tokens = DEFAULT_MAX_CONTEXT_TOKENS
        logger.debug(
            f"AI resolved params: provider={provider!r}, model={model!r}, "
            f"base_url={base_url!r}, api_key={'*' * 8 if api_key else '(empty)'}, "
            f"max_context_tokens={self.max_context_tokens}"
        )
        await serve_ai(
            socket_path=self.session_socket,
            provider=provider,
            model=model,
            api_key=api_key,
            base_url=base_url,
            max_context_tokens=self.max_context_tokens,
            handler=handle_chat_completions,
        )
