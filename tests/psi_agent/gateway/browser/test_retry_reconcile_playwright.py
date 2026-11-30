"""Browser replay of retry reconciliation: a send that times out after a tool ran, a refresh, then Retry.

Real Chromium against a real Gateway + Session, with a scripted model. The model's
first reply calls ``sessions_create`` (a write tool, so the turn records an uncertain
effect); its second request is **held**, so the chat stream goes silent. Playwright's
fake clock then jumps past the SPA's own SSE idle timeout
(``DEFAULT_SSE_IDLE_TIMEOUT_MS``, 90s), which is the SPA's "send timed out" path: it
shows the lost-connection message and marks the turn failed. No product hook is
needed. The model is then released with an error, so the turn is persisted with its
effect evidence. After a page refresh the retry arrow must open the reconcile dialog
first, and neither opening nor cancelling it may produce a chat request, a model
request or a second tool call.

Playwright is deliberately **not** a project dependency (it ships hundreds of MB of
browsers). Install it for a local run with
``uv run --with playwright==1.65.0 python -m playwright install chromium``, then
``uv run --with playwright==1.65.0 pytest tests/psi_agent/gateway/browser -v --no-cov``.
When the package, the browser binary or the built SPA is absent the test skips.

Timing note: the Gateway checks for a gone client only when it writes (a keepalive
every 15s). The model is therefore released right after the SPA times out. A model
that stays silent for longer makes the Gateway abandon the turn instead, and nothing
is persisted to retry. That case is not covered here.
"""

from __future__ import annotations

import socket
import textwrap
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import ClientSession, web
from loguru import logger

from psi_agent.gateway.desktop import _routes as desktop_routes
from psi_agent.gateway.desktop._routes import register_desktop_routes
from psi_agent.gateway.server import create_core_app
from psi_agent.runtime._ai_manager import AIManager
from psi_agent.runtime._session_manager import SessionManager
from psi_agent.runtime._title_manager import TitleManager

from .fake_openai_sse import error_chunk, serve_fake_model, tool_calls_chunk

playwright_api = pytest.importorskip(
    "playwright.async_api",
    reason="browser replay needs a separately installed Playwright (see this module's docstring)",
)

SPA_DIST = Path(desktop_routes.__file__).parent / "spa-v2" / "dist" / "index.html"

pytestmark = pytest.mark.skipif(
    not SPA_DIST.exists(),
    reason="the SPA is not built; run `npm ci && npm run build` in gateway/desktop/spa-v2",
)

_TOOL = textwrap.dedent(
    '''\
    from pathlib import Path


    async def sessions_create(name: str = "") -> str:
        """Pretend to create a session; the call is counted in ``calls.log``."""
        with Path(__file__).with_name("calls.log").open("a", encoding="utf-8") as handle:
            handle.write("sessions_create\\n")
        return "created"
    '''
)

_USER_TEXT = "please create the follow-up session"


async def _serve(app: web.Application) -> tuple[str, web.AppRunner]:
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    await web.SockSite(runner, sock).start()
    return f"http://127.0.0.1:{sock.getsockname()[1]}", runner


# Mirrors ``DEFAULT_SSE_IDLE_TIMEOUT_MS`` in spa-v2/src/services/sse.ts. Kept as a constant
# here on purpose: if the SPA default changes this test should be updated with it.
DEFAULT_SSE_IDLE_TIMEOUT_MS = 90_000


async def _wait_for_persisted_effects(base: str) -> None:
    """Wait until ``/history`` carries the failed turn's uncertain effect (what Retry reads)."""
    with anyio.fail_after(10):
        async with ClientSession() as http:
            while True:
                async with http.get(f"{base}/sessions/s1/history") as resp:
                    rows = await resp.json()
                if any(isinstance(row, dict) and row.get("turn_effects") for row in rows):
                    return
                await anyio.sleep(0.1)


async def _open_first_task(page: Any) -> None:
    """Expand the sidebar's history group (collapsed after a load) and open the one task."""
    await page.get_by_text("历史任务").first.click()
    await page.get_by_role("button", name="打开任务", exact=False).first.click()


@pytest.mark.anyio
async def test_retry_after_a_send_timeout_opens_reconcile_dialog_and_cancel_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pack = tmp_path / "pack"
    workspace = tmp_path / "ws"
    appdata = tmp_path / "appdata"
    for directory in (pack / "tools", workspace, appdata):
        await anyio.Path(directory).mkdir(parents=True)
    await anyio.Path(pack / "tools" / "sessions_create.py").write_text(_TOOL, encoding="utf-8")
    calls_log = anyio.Path(pack / "tools" / "calls.log")
    shots = tmp_path / "shots"
    await anyio.Path(shots).mkdir()

    monkeypatch.setattr(desktop_routes, "_gateway_spa_root", lambda: anyio.Path(SPA_DIST.parent.parent.parent))

    release_model = anyio.Event()
    async with (
        serve_fake_model(
            [tool_calls_chunk(("sessions_create", {"name": "follow-up"})), error_chunk()],
            hold={1: release_model},
        ) as model,
        anyio.create_task_group() as tg,
    ):
        aim = AIManager(_prefix="r3pw", _tg=tg)
        sm = SessionManager(_aim=aim, _prefix="r3pw", _tg=tg, _appdata=str(appdata))
        app = await register_desktop_routes(
            await create_core_app(aim, sm, TitleManager(), appdata=str(appdata)),
            app_name="Haitun Agent",
        )
        base, runner = await _serve(app)
        try:
            ai = await aim.create(provider="openai", model="m", api_key="k", base_url=model.base_url, id="ai1")
            await sm.create(
                backend_type="ai",
                backend_id=ai.id,
                id="s1",
                workspace=str(workspace),
                agent=str(pack),
                skip_workspace_guard=True,
            )

            requests: list[str] = []
            async with playwright_api.async_playwright() as pw:
                try:
                    browser = await pw.chromium.launch()
                except playwright_api.Error as exc:
                    pytest.skip(f"no Chromium binary for Playwright ({exc.message.splitlines()[0]})")
                page = await browser.new_page()
                page.on("request", lambda req: requests.append(f"{req.method} {req.url}"))
                await page.clock.install()

                await page.goto(f"{base}/")
                await _open_first_task(page)
                composer = page.get_by_label("对话内容").last
                await composer.fill(_USER_TEXT)
                await composer.press("Enter")

                # The tool ran and the model's next reply is withheld: the stream is silent.
                with anyio.fail_after(30):
                    await model.arrival(1).wait()
                assert (await calls_log.read_text()).splitlines() == ["sessions_create"]

                # The SPA's idle timeout fires and reports a lost connection.
                await page.clock.fast_forward(DEFAULT_SSE_IDLE_TIMEOUT_MS + 1_000)
                await page.get_by_text("连接中断").first.wait_for(timeout=10_000)

                # The upstream then gives up: the turn is persisted with its effect evidence.
                release_model.set()
                await _wait_for_persisted_effects(base)
                model_requests_before = len(model.requests)

                # Refresh: nothing in memory survives, only the persisted turn evidence.
                await page.reload()
                await _open_first_task(page)
                retry = page.get_by_role("button", name="拉回输入框重发")
                await retry.wait_for(timeout=30_000)

                requests.clear()
                await retry.click()
                dialog = page.get_by_role("dialog")
                await dialog.wait_for(timeout=10_000)
                assert await dialog.get_by_text("重试前先核对").is_visible()
                assert await dialog.get_by_text("结果未知").count() >= 1
                shot = shots / "reconcile-dialog.png"
                await page.screenshot(path=str(shot))
                logger.info(f"screenshot: {shot}")

                # Open for a while, then cancel: still no chat request, model request or tool call.
                await page.wait_for_timeout(2_000)
                await dialog.get_by_role("button", name="取消").click()
                await dialog.wait_for(state="detached", timeout=10_000)
                await page.wait_for_timeout(2_000)

                chat_or_post = [r for r in requests if "/chat" in r or r.startswith("POST")]
                assert chat_or_post == [], requests
                assert len(model.requests) == model_requests_before
                assert (await calls_log.read_text()).splitlines() == ["sessions_create"]
                await browser.close()
        finally:
            # A failed assertion must not leave the held model request blocking teardown.
            release_model.set()
            await runner.cleanup()
            tg.cancel_scope.cancel()
