"""Browser replay of a spreadsheet preview: a hostile synthetic workbook and an ordinary one.

Real Chromium against a real Gateway + Session with a scripted model. The model
replies ``[SEND:<workbook path>]``; the Gateway turns that into a ``blob`` SSE chunk,
the SPA shows a file chip, and clicking it opens the preview drawer, which parses the
workbook with the bundled SheetJS in the page. No product hook is involved.

The hostile workbook carries a threaded comment whose cell reference is ``__proto__``.
A vulnerable SheetJS resolves that reference as ``sheet["__proto__"]``, reaching the
sheet object's prototype, and writes the comment list there, so ``Object.prototype``
gains a ``c`` member and every object in the page inherits it. A patched build rejects
``__proto__`` as an invalid cell reference and drops the comment, leaving the prototype
untouched. The trigger rides the drawer's exact call, ``XLSX.read(bytes, {type:'array'})``
then ``sheet_to_json(sheet, {header:1})`` — no extra read option.

The workbook carries no ReDoS payload: SheetJS also had a ReDoS advisory
(CVE-2024-22363), but that does not reproduce through this read path in Chromium's
regex engine, so it is held by the version pin instead (see
``tests/deploy/test_spa_dependency_pins.py``), not by this browser replay.

Invariants the test holds:

* Across the hostile preview the own-property names of ``Object.prototype`` and
  ``Array.prototype`` are unchanged, and the prototype chain of a fresh object is intact.
* The preview settles (a table or an error state) within ``PREVIEW_BUDGET_MS``; a parser
  that hangs the page never settles.
* No ``pageerror`` fired, and the page still answers a script call.
* The hostile workbook parsed into real tables (its marker cell is shown), not an early
  failure; the ordinary control renders a plain table through the same path.

Playwright is deliberately **not** a project dependency (it ships hundreds of MB of
browsers). Install it for a local run with
``uv run --with playwright==1.65.0 python -m playwright install chromium``, then
``uv run --with playwright==1.65.0 pytest tests/psi_agent/gateway/browser -v --no-cov``.
When the package, the browser binary or the built SPA is absent the test skips.
"""

from __future__ import annotations

import socket
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import web
from loguru import logger

from psi_agent.gateway.desktop import _routes as desktop_routes
from psi_agent.gateway.desktop._routes import register_desktop_routes
from psi_agent.gateway.server import create_core_app
from psi_agent.runtime._ai_manager import AIManager
from psi_agent.runtime._session_manager import SessionManager
from psi_agent.runtime._title_manager import TitleManager

from .fake_sse_model import serve_reply
from .make_hostile_xlsx import build_hostile_xlsx, build_ordinary_xlsx

playwright_api = pytest.importorskip(
    "playwright.async_api",
    reason="browser replay needs a separately installed Playwright (see this module's docstring)",
)

SPA_DIST = Path(desktop_routes.__file__).parent / "spa-v2" / "dist" / "index.html"

pytestmark = pytest.mark.skipif(
    not SPA_DIST.exists(),
    reason="the SPA is not built; run `npm ci && npm run build` in gateway/desktop/spa-v2",
)

# The preview must settle (a table or an error state) inside this budget; a parser that
# hangs the page never gets there.
PREVIEW_BUDGET_MS = 5_000

_SETTLED_JS = """() => {
  const host = document.querySelector('.artifact-preview-host');
  const state = document.querySelector('.artifact-preview-state');
  const failed = Boolean(state) && !state.textContent.includes('\\u2026');
  return Boolean(host && host.querySelector('table')) || failed;
}"""

# Own-property names of Object.prototype and Array.prototype. Snapshotting these before
# and after the preview catches pollution of any key, not one named in advance; the
# vulnerable build adds a ``c`` member here.
_PROTO_KEYS_JS = """() => ({
  object: Object.getOwnPropertyNames(Object.prototype),
  array: Object.getOwnPropertyNames(Array.prototype),
})"""

# ``sum`` proves the page still answers a script call; ``protoIntact`` confirms the
# prototype chain of a fresh object is unbroken.
_LIVENESS_JS = """() => ({
  sum: 1 + 1,
  protoIntact: Object.getPrototypeOf({}) === Object.prototype,
})"""


async def _preview_workbook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, content: bytes
) -> dict[str, Any]:
    """Send *content* to the SPA as a deliverable and open its preview; return what the page showed."""
    pack = tmp_path / "pack"
    workspace = tmp_path / "ws"
    appdata = tmp_path / "appdata"
    shots = tmp_path / "shots"
    for directory in (pack / "tools", workspace, appdata, shots):
        await anyio.Path(directory).mkdir(parents=True)
    workbook = workspace / name
    await anyio.Path(workbook).write_bytes(content)
    monkeypatch.setattr(desktop_routes, "_gateway_spa_root", lambda: anyio.Path(SPA_DIST.parent.parent.parent))

    page_errors: list[str] = []
    async with (
        serve_reply(f"Here is the file. [SEND:{workbook}]") as model_url,
        anyio.create_task_group() as tg,
    ):
        aim = AIManager(_prefix="b4pw", _tg=tg)
        sm = SessionManager(_aim=aim, _prefix="b4pw", _tg=tg, _appdata=str(appdata))
        app = await register_desktop_routes(
            await create_core_app(aim, sm, TitleManager(), appdata=str(appdata)),
            app_name="Haitun Agent",
        )
        runner = web.AppRunner(app)
        try:
            base = await _start(runner)
            ai = await aim.create(provider="openai", model="m", api_key="k", base_url=model_url, id="ai1")
            await sm.create(
                backend_type="ai",
                backend_id=ai.id,
                id="s1",
                workspace=str(workspace),
                agent=str(pack),
                skip_workspace_guard=True,
            )
            async with playwright_api.async_playwright() as pw:
                try:
                    browser = await pw.chromium.launch()
                except playwright_api.Error as exc:
                    # Skip only when the browser binary is absent; any other launch failure is a real error.
                    if "Executable doesn't exist" not in exc.message:
                        raise
                    pytest.skip(f"no Chromium binary for Playwright ({exc.message.splitlines()[0]})")
                page = await browser.new_page()
                page.on("pageerror", lambda exc: page_errors.append(str(exc)))
                await page.goto(f"{base}/")
                await page.get_by_text("历史任务").first.click()
                await page.get_by_role("button", name="打开任务", exact=False).first.click()
                composer = page.get_by_label("对话内容").last
                await composer.fill("send me the workbook")
                await composer.press("Enter")

                chip = page.locator(".focus-chat-file-chip", has_text=name)
                await chip.wait_for(timeout=30_000)
                proto_before = await page.evaluate(_PROTO_KEYS_JS)
                await chip.click()
                await page.wait_for_function(_SETTLED_JS, timeout=PREVIEW_BUDGET_MS)

                shot = shots / f"{Path(name).stem}-preview.png"
                await page.screenshot(path=str(shot))
                logger.info(f"screenshot: {shot}")
                result: dict[str, Any] = {
                    "liveness": await page.evaluate(_LIVENESS_JS),
                    "proto_before": proto_before,
                    "proto_after": await page.evaluate(_PROTO_KEYS_JS),
                    "text": await page.locator(".artifact-preview-host").inner_text(),
                    "titles": await page.locator(".artifact-preview-host .sheet-title").all_inner_texts(),
                    "tables": await page.locator(".artifact-preview-host table").count(),
                    "state": await page.locator(".artifact-preview-state").all_inner_texts(),
                    "page_errors": page_errors,
                    "screenshot": shot,
                }
                await browser.close()
        finally:
            # Shielded: a cancelled or failed test must still release the listener and the Session.
            with anyio.CancelScope(shield=True):
                await runner.cleanup()
            tg.cancel_scope.cancel()
    return result


async def _start(runner: web.AppRunner) -> str:
    """Set up *runner* on a free local port; the caller's ``finally`` owns ``cleanup()``."""
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        await web.SockSite(runner, sock).start()
    except BaseException:
        sock.close()
        raise
    return f"http://127.0.0.1:{sock.getsockname()[1]}"


@pytest.mark.anyio
async def test_hostile_workbook_preview_stays_responsive_and_does_not_pollute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = await _preview_workbook(tmp_path, monkeypatch, "hostile.xlsx", build_hostile_xlsx())

    live = seen["liveness"]
    assert live["sum"] == 2, "the page stopped answering script calls"
    assert live["protoIntact"]
    before, after = seen["proto_before"], seen["proto_after"]
    added_object = sorted(set(after["object"]) - set(before["object"]))
    added_array = sorted(set(after["array"]) - set(before["array"]))
    assert not added_object and not added_array, (
        f"a prototype gained members: {added_object} on Object, {added_array} on Array"
    )
    assert seen["page_errors"] == []
    assert (await anyio.Path(seen["screenshot"]).stat()).st_size > 0
    # The preview parsed the workbook rather than failing early: its marker cell is shown.
    assert seen["tables"] >= 1, seen["state"]
    assert "hostile-marker" in seen["text"]
    assert seen["titles"] == ["__proto__", "constructor"]


@pytest.mark.anyio
async def test_ordinary_workbook_preview_renders_a_table_through_the_same_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = await _preview_workbook(tmp_path, monkeypatch, "orders.xlsx", build_ordinary_xlsx())

    assert seen["liveness"]["sum"] == 2
    assert seen["proto_after"] == seen["proto_before"]
    assert seen["page_errors"] == []
    assert seen["titles"] == ["Orders"]
    assert seen["tables"] == 1
    for cell in ("item", "qty", "pens", "12"):
        assert cell in seen["text"]
