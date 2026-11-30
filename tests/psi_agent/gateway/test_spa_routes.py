from __future__ import annotations

import shutil
import socket
from pathlib import Path

import anyio
import pytest
from aiohttp import ClientSession, ClientTimeout, web
from anyio.abc import TaskGroup

from psi_agent.gateway.desktop import _routes as desktop_routes
from psi_agent.gateway.desktop._routes import register_desktop_routes
from psi_agent.gateway.desktop._spa_shell import APP_NAME_PLACEHOLDER, inject_app_name
from psi_agent.gateway.server import create_core_app
from psi_agent.runtime._ai_manager import AIManager
from psi_agent.runtime._session_manager import SessionManager
from psi_agent.runtime._title_manager import TitleManager


async def _start_app_on_free_port(app: web.Application) -> tuple[str, web.AppRunner]:
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    site = web.SockSite(runner, sock)
    await site.start()
    return f"http://127.0.0.1:{port}", runner


@pytest.mark.anyio
async def test_spa_v2_directory_routes_redirect_not_403(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: ``add_static(..., show_index=False)`` before redirects → 403 on /spa-v2/."""
    spa_root = anyio.Path(str(tmp_path))
    spa_v2_dist = spa_root / "spa-v2" / "dist"
    await spa_v2_dist.mkdir(parents=True)
    index = "<html><head><title>__GATEWAY_APP_NAME__</title></head></html>"
    await (spa_v2_dist / "index.html").write_text(index, encoding="utf-8")

    # ``_gateway_spa_root`` moved into desktop/_routes.py with register_desktop_routes.
    monkeypatch.setattr(desktop_routes, "_gateway_spa_root", lambda: spa_root)

    tg = anyio.create_task_group()
    await tg.__aenter__()
    aim = AIManager(_prefix="spa-route-test", _tg=tg)
    sm = SessionManager(_aim=aim, _prefix="spa-route-test", _tg=tg)
    app = await register_desktop_routes(
        await create_core_app(aim, sm, TitleManager()),
        app_name="Haitun Agent",
    )
    base_url, runner = await _start_app_on_free_port(app)
    timeout = ClientTimeout(total=10)
    try:
        async with ClientSession(timeout=timeout) as session:
            for path, location in (
                ("/spa-v2/", "/spa-v2/index.html"),
                ("/spa-v2", "/spa-v2/index.html"),
                ("/", "/spa-v2/index.html"),
            ):
                async with session.get(f"{base_url}{path}", allow_redirects=False) as resp:
                    assert resp.status == 302, f"{path} → {resp.status}"
                    assert resp.headers.get("Location") == location

            # v1 is gone, but its old URLs keep a redirect: an installed bookmark
            # or a tab left open across the upgrade must not land on a bare 404.
            for path in ("/spa", "/spa/", "/spa/index.html", "/spa/assets/app.js"):
                async with session.get(f"{base_url}{path}", allow_redirects=False) as resp:
                    assert resp.status == 302, f"{path} → {resp.status}"
                    assert resp.headers.get("Location") == "/spa-v2/index.html"

            async with session.get(f"{base_url}/spa-v2/index.html") as resp:
                assert resp.status == 200
                body = await resp.text()
                assert "Haitun Agent" in body
    finally:
        await runner.cleanup()
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_unbuilt_checkout_explains_the_frontend_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a dist, return build instructions, not the source home page that references ``/src/main.tsx``."""
    spa_root = anyio.Path(str(tmp_path))
    package = spa_root / "spa-v2"
    await package.mkdir()
    await (package / "index.html").write_text('<script src="/src/main.tsx"></script>', encoding="utf-8")
    monkeypatch.setattr(desktop_routes, "_gateway_spa_root", lambda: spa_root)

    app, tg = await _build_desktop_app(tmp_path / "appdata")
    base_url, runner = await _start_app_on_free_port(app)
    try:
        async with ClientSession(timeout=ClientTimeout(total=10)) as session:
            async with session.get(f"{base_url}/spa-v2/index.html") as resp:
                assert resp.status == 503
                body = await resp.text()
                assert "npm run build" in body
                assert "/src/main.tsx" not in body
            async with session.get(f"{base_url}/health") as resp:
                health = await resp.json()
            assert health["spa_v2"] is False
            assert health["spa_source"] == "unbuilt"
    finally:
        await runner.cleanup()
        await tg.__aexit__(None, None, None)


async def _build_desktop_app(appdata: Path) -> tuple[web.Application, TaskGroup]:
    tg = anyio.create_task_group()
    await tg.__aenter__()
    aim = AIManager(_prefix="spa-assets-test", _tg=tg)
    sm = SessionManager(_aim=aim, _prefix="spa-assets-test", _tg=tg)
    app = await register_desktop_routes(
        await create_core_app(aim, sm, TitleManager(), appdata=str(appdata)),
        app_name="Haitun Agent",
    )
    return app, tg


def _make_package_dist(package: Path) -> Path:
    dist = package / "spa-v2" / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(
        "<html><head><title>__GATEWAY_APP_NAME__</title></head>"
        '<body><script src="/spa-v2/assets/app.js"></script></body></html>',
        encoding="utf-8",
    )
    (dist / "assets" / "app.js").write_text("console.log('hi')", encoding="utf-8")
    return dist


@pytest.mark.anyio
async def test_spa_v2_stable_copy_survives_bundle_deletion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The UI keeps working after the %TEMP% unpack directory is cleaned at runtime.

    Regression check: once dist is copied into AppData at startup, deleting the source directory must not
    affect a running Gateway.
    """
    package = tmp_path / "package"
    dist = _make_package_dist(package)
    appdata = tmp_path / "appdata"
    monkeypatch.setattr(desktop_routes, "_gateway_spa_root", lambda: anyio.Path(str(package)))

    app, tg = await _build_desktop_app(appdata)
    base_url, runner = await _start_app_on_free_port(app)
    try:
        async with ClientSession(timeout=ClientTimeout(total=10)) as session:
            async with session.get(f"{base_url}/spa-v2/index.html") as resp:
                assert resp.status == 200
                assert "Haitun Agent" in await resp.text()

            versions = list((appdata / "web" / "spa-v2").iterdir())
            assert len(versions) == 1
            assert (versions[0] / "index.html").is_file()

            # Simulate Windows cleaning %TEMP%\_MEI* / onefile_*.
            shutil.rmtree(dist)

            async with session.get(f"{base_url}/spa-v2/index.html") as resp:
                assert resp.status == 200
            async with session.get(f"{base_url}/spa-v2/assets/app.js") as resp:
                assert resp.status == 200
                assert await resp.read() == b"console.log('hi')"

            async with session.get(f"{base_url}/health") as resp:
                assert resp.status == 200
                health = await resp.json()
            assert health["ok"] is True
            assert health["spa_v2"] is True
            assert health["spa_source"] == "stable"
            assert health["version"]
            assert health["pid"] > 0
            assert health["app_version"]
            assert health["uptime_sec"] >= 0
    finally:
        await runner.cleanup()
        await tg.__aexit__(None, None, None)


@pytest.mark.anyio
async def test_spa_v2_loss_is_explicit_503_and_health_flags_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the stable copy is also gone (disk cleaned or AppData deleted), return a readable 503; ``/health`` is false.

    The process and business APIs must still work, so the failure scope is clear instead of collapsing into one
    JSON error.
    """
    package = tmp_path / "package"
    dist = _make_package_dist(package)
    appdata = tmp_path / "appdata"
    monkeypatch.setattr(desktop_routes, "_gateway_spa_root", lambda: anyio.Path(str(package)))

    app, tg = await _build_desktop_app(appdata)
    base_url, runner = await _start_app_on_free_port(app)
    try:
        async with ClientSession(timeout=ClientTimeout(total=10)) as session:
            versions = list((appdata / "web" / "spa-v2").iterdir())
            shutil.rmtree(versions[0])
            shutil.rmtree(dist)

            async with session.get(f"{base_url}/spa-v2/index.html") as resp:
                assert resp.status == 503
                assert resp.content_type == "text/html"
                assert "前端资源缺失" in await resp.text()

            async with session.get(f"{base_url}/", allow_redirects=False) as resp:
                assert resp.status == 302
                assert resp.headers["Location"] == "/spa-v2/index.html"

            async with session.get(f"{base_url}/health") as resp:
                health = await resp.json()
            assert health["ok"] is True
            assert health["spa_v2"] is False
            assert health["spa_source"] == "missing"

            # The process and business APIs are unaffected: "process exited" and "frontend files missing"
            # must be distinguishable.
            async with session.get(f"{base_url}/defaults") as resp:
                assert resp.status == 200
    finally:
        await runner.cleanup()
        await tg.__aexit__(None, None, None)


def test_real_spa_index_contains_app_name_placeholder() -> None:
    """The shipped template must carry the token the Gateway replaces.

    Without this, ``--app-name`` silently stops affecting the browser tab (the
    previous fixed title made ``inject_app_name`` a no-op).
    """
    index = Path(__file__).resolve().parents[3] / "src" / "psi_agent" / "gateway" / "desktop" / "spa-v2" / "index.html"
    template = index.read_text(encoding="utf-8")

    assert APP_NAME_PLACEHOLDER in template
    rendered = inject_app_name(template, "TestAgent")
    assert APP_NAME_PLACEHOLDER not in rendered
    assert "TestAgent" in rendered
