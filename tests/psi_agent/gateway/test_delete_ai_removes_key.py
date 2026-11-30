"""Deleting an AI removes its stored provider key.

Keys live in the SecretStore (OS keychain, or the plaintext ``secrets.json`` fallback), not in the
snapshot. A user who deletes a model to get rid of its key must not find the key still stored.
Runs the real Gateway lifecycle and its HTTP routes, with the keychain disabled so the key lands
in the file and can be read back.
"""

from __future__ import annotations

import socket
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import ClientSession, ClientTimeout

from psi_agent.gateway._core_entry import CoreContext, GatewayCore, run_core_gateway
from psi_agent.gateway._secret_store import SecretStore, ai_key_ref

KEY = "sk-test-only-delete-me"
OTHER = "sk-test-only-keep-me"


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PSI_APPDATA", str(tmp_path / "appdata"))
    # A Gateway boot writes HAITUN_LANG into the process environment; restore it afterwards.
    monkeypatch.setenv("HAITUN_LANG", "zh-CN")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(SecretStore, "_load_keyring", lambda self: False)


@pytest.mark.anyio
async def test_delete_ai_removes_its_stored_key(tmp_path: Path, sock_prefix: str) -> None:
    appdata = tmp_path / "appdata"
    seen: dict[str, Any] = {}

    async def register(app: Any, ctx: CoreContext) -> None:
        del app, ctx

    async def serve(ctx: CoreContext) -> None:
        store = await SecretStore.from_appdata(str(appdata))
        body = {
            "id": "keep",
            "provider": "openai",
            "model": "m",
            "api_key": OTHER,
            "base_url": "https://provider.example.invalid/v1",
        }
        async with ClientSession(timeout=ClientTimeout(total=10)) as session:
            for ai_id, key in (("gone", KEY), ("keep", OTHER)):
                async with session.post(f"{ctx.addr}/ais", json={**body, "id": ai_id, "api_key": key}) as resp:
                    assert resp.status == 201, await resp.text()
            seen["before"] = await store.get_secret(ai_key_ref("gone"))
            async with session.delete(f"{ctx.addr}/ais/gone") as resp:
                assert resp.status == 200
        seen["after"] = await store.get_secret(ai_key_ref("gone"))
        seen["other"] = await store.get_secret(ai_key_ref("keep"))
        sidecar = anyio.Path(appdata) / "secrets.json"
        seen["file"] = await sidecar.read_text(encoding="utf-8") if await sidecar.exists() else ""

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    await run_core_gateway(
        GatewayCore(socket_path=sock_prefix, listen=f"http://127.0.0.1:{port}", appdata=str(appdata)),
        register=register,
        serve=serve,
    )

    assert seen["before"] == KEY, "the key was never stored, so the test would prove nothing"
    assert seen["after"] == ""
    assert KEY not in seen["file"]
    assert seen["other"] == OTHER, "deleting one AI must not remove another's key"
