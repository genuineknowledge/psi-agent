"""``GET /workspace/file`` authorization: a path is not a permission.

Two distinct sources can authorize a read:

- a **v2 upload ledger record** for the session, for files under ``Downloads/.psi``;
- a **server-derived root** (that session's workspace) for ordinary previews.
  Omitting ``session_id`` does not fall back to the file-picker places.

A caller-supplied ``root`` narrows an allowed root; it never creates one. The
model's ``[SEND:]`` text is not consulted here at all.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from pathlib import Path
from typing import Any

import anyio
import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from psi_agent._appdata import appdata_uploads_path
from psi_agent.gateway.desktop._routes import _read_workspace_file
from psi_agent.gateway.desktop._workspace_manager import WorkspaceManager
from psi_agent.runtime._chat_manager import ChatManager
from tests.psi_agent.gateway._gateway_harness import (
    GatewayClient,
    ScriptedUpstream,
    boot_gateway,
    install_fake_keyring,
    isolate,
    make_pack,
    text_reply,
    tool_reply,
)


class _FakeSessionManager:
    def __init__(self, workspace: str = "") -> None:
        self.workspace = workspace

    def get_workspace(self, _session_id: str) -> str:
        return self.workspace


def _app(*, workspace: str = "", appdata: str = "") -> web.Application:
    app = web.Application()
    app["wm"] = WorkspaceManager()
    app["sm"] = _FakeSessionManager(workspace)
    app["appdata"] = appdata
    return app


def _request(app: web.Application, query: dict[str, str]) -> web.Request:
    params = "&".join(f"{key}={value}" for key, value in query.items())
    return make_mocked_request("GET", f"/workspace/file?{params}", app=app)


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path


@pytest.mark.anyio
async def test_file_inside_the_session_workspace_is_served(fake_home: Path, tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "a.txt"
    target.write_text("hello", encoding="utf-8")
    app = _app(workspace=str(workspace))

    response = await _read_workspace_file(_request(app, {"path": str(target), "session_id": "s1"}))

    assert response.status == 200
    body = json.loads(response.text or "")
    assert base64.b64decode(body["data"]) == b"hello"


@pytest.mark.anyio
async def test_path_outside_every_allowed_root_is_rejected(fake_home: Path, tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    # ``fake_home`` pins home to ``tmp_path``; its parent is outside every place.
    outside = tmp_path.parent / f"outside-{tmp_path.name}.txt"
    outside.write_text("secret", encoding="utf-8")
    app = _app(workspace=str(workspace))

    response = await _read_workspace_file(_request(app, {"path": str(outside), "session_id": "s1"}))

    assert response.status == 403


@pytest.mark.anyio
async def test_caller_supplied_root_cannot_widen_the_scope(fake_home: Path, tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path.parent / f"outside-{tmp_path.name}.txt"
    outside.write_text("secret", encoding="utf-8")
    app = _app(workspace=str(workspace))

    response = await _read_workspace_file(
        _request(
            app,
            {"path": str(outside), "root": str(tmp_path.parent), "session_id": "s1"},
        )
    )

    assert response.status == 403


@pytest.mark.anyio
async def test_omitted_session_id_does_not_read_a_home_file(fake_home: Path, tmp_path: Path) -> None:
    """No session id must not mean every file-picker place is readable."""
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    app = _app(workspace=str(tmp_path / "workspace"))

    response = await _read_workspace_file(_request(app, {"path": str(secret)}))

    assert response.status == 403


@pytest.mark.anyio
async def test_home_file_outside_the_session_workspace_is_rejected(fake_home: Path, tmp_path: Path) -> None:
    """A model-emitted ``[SEND:~/.ssh/id_rsa]`` must not ride on ``home`` being a place."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    secret = tmp_path / "Downloads" / "secret.txt"
    secret.parent.mkdir()
    secret.write_text("secret", encoding="utf-8")
    app = _app(workspace=str(workspace))

    response = await _read_workspace_file(_request(app, {"path": str(secret), "session_id": "s1"}))

    assert response.status == 403


@pytest.mark.anyio
async def test_upload_without_a_v2_record_is_rejected(fake_home: Path, tmp_path: Path) -> None:
    app = _app(appdata=str(tmp_path / "appdata"))
    upload = fake_home / "Downloads" / ".psi" / "2026-11-11" / ("c" * 32) / "a.pdf"
    upload.parent.mkdir(parents=True)
    upload.write_bytes(b"payload")

    response = await _read_workspace_file(_request(app, {"path": str(upload), "session_id": "s1"}))

    assert response.status == 403


@pytest.mark.anyio
async def test_upload_with_a_v2_record_is_served(fake_home: Path, tmp_path: Path) -> None:
    appdata = str(tmp_path / "appdata")
    cm = ChatManager()
    record = await cm._save_upload("a.pdf", b"payload")
    assert await cm._record_upload("s1", appdata, record) is True
    app = _app(appdata=appdata)

    response = await _read_workspace_file(_request(app, {"path": record.path, "session_id": "s1"}))

    assert response.status == 200
    body = json.loads(response.text or "")
    assert base64.b64decode(body["data"]) == b"payload"
    # A v2 record has a digest, so there is nothing to caveat.
    assert "unverified" not in body


@pytest.mark.anyio
async def test_legacy_upload_record_opens_when_the_file_remains(fake_home: Path, tmp_path: Path) -> None:
    appdata = str(tmp_path / "appdata")
    upload = fake_home / "Downloads" / ".psi" / "2026-11-11" / "legacy" / "a.pdf"
    upload.parent.mkdir(parents=True)
    upload.write_bytes(b"payload")
    ledger = appdata_uploads_path(appdata, "s1")
    await ledger.parent.mkdir(parents=True)
    await ledger.write_text(json.dumps({"path": str(upload)}) + "\n", encoding="utf-8")
    app = _app(appdata=appdata)

    response = await _read_workspace_file(_request(app, {"path": str(upload), "session_id": "s1"}))

    assert response.status == 200
    body = json.loads(response.text or "")
    assert base64.b64decode(body["data"]) == b"payload"
    # No digest to check against: viewable, but flagged so the UI can say so.
    assert body["unverified"] is True


# -- Positive paths and cross-session denial ----------------------------------


async def _preview_bytes(app: web.Application, path: str, session_id: str) -> tuple[int, bytes]:
    response = await _read_workspace_file(_request(app, {"path": path, "session_id": session_id}))
    if response.status != 200:
        return response.status, b""
    return response.status, base64.b64decode(json.loads(response.text or "")["data"])


def _recv_path(message: str) -> str:
    """The stored path the agent was told about in ``[RECV:<path>]``."""
    match = re.search(r"\[RECV:([^\]]+)\]", message)
    assert match, message
    return match.group(1)


def _blobs(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [event for event in events if event.get("type") == "blob"]


@pytest.fixture
def booted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A gateway-boot environment inside *tmp_path* (appdata, home, in-memory keyring)."""
    isolate(monkeypatch, tmp_path)
    install_fake_keyring(monkeypatch)
    return tmp_path


@pytest.mark.anyio
async def test_genuine_output_is_served_and_sent_after_restart(booted: Path, sock_prefix: str) -> None:
    """A file a real tool writes in a real agent turn previews and arrives as a blob, before and after a restart.

    Everything goes over HTTP the way the UI does it: the model (scripted) asks the ``write_report``
    tool, the agent runs it, the reply carries ``[SEND:]``, and ``POST /sessions/{id}/chat`` streams a
    ``blob`` event. After the gateway is stopped and booted again on the same appdata, the same file
    still previews and a new turn sends it again.
    """
    appdata = booted / "appdata"
    pack = await make_pack(booted / "pack")
    workspace = booted / "workspace"
    await anyio.Path(workspace).mkdir()
    target = workspace / "out" / "report.txt"
    upstream = ScriptedUpstream()
    await upstream.start()
    upstream.queue(
        tool_reply("write_report", {"path": str(target), "text": "the report bytes"}),
        text_reply(f"done [SEND:{target}]"),
    )

    async def first_boot(gw: GatewayClient) -> tuple[list[dict[str, Any]], tuple[int, bytes]]:
        await gw.create_ai(base_url=upstream.base_url, api_key="scripted-upstream-key")
        await gw.create_session(session_id="s1", workspace=workspace)
        events = await gw.chat("s1", "write the report")
        return events, await gw.preview(str(target), "s1")

    async def second_boot(gw: GatewayClient) -> tuple[list[dict[str, Any]], tuple[int, bytes]]:
        # The restore brought the AI and the session back; only the file and appdata carried over.
        assert [s["id"] for s in await gw.get_json("/sessions")] == ["s1"]
        preview = await gw.preview(str(target), "s1")
        events = await gw.chat("s1", f"send it again [SEND:{target}]")
        return events, preview

    try:
        events, preview = await boot_gateway(
            appdata, prefix=sock_prefix, default_agent=pack, default_workspace=str(workspace), scenario=first_boot
        )
        assert preview == (200, b"the report bytes")
        assert [(b["name"], base64.b64decode(b["data"])) for b in _blobs(events)] == [
            ("report.txt", b"the report bytes")
        ]
        assert _blobs(events)[0]["path"].endswith("/out/report.txt")
        assert await anyio.Path(target).read_bytes() == b"the report bytes", "the tool really wrote it"
        assert any(e.get("kind") == "tool_call" and e.get("tool_name") == "write_report" for e in events)

        upstream.queue(text_reply(f"here it is [SEND:{target}]"))
        events_again, preview_again = await boot_gateway(
            appdata, prefix=sock_prefix, default_agent=pack, default_workspace=str(workspace), scenario=second_boot
        )
    finally:
        await upstream.stop()

    assert preview_again == (200, b"the report bytes")
    assert [(b["name"], base64.b64decode(b["data"])) for b in _blobs(events_again)] == [
        ("report.txt", b"the report bytes")
    ]


@pytest.mark.anyio
async def test_a_send_marker_outside_the_workspace_never_becomes_a_blob(booted: Path, sock_prefix: str) -> None:
    """Reverse side of the round trip: the same chat path refuses a file the session does not own."""
    appdata = booted / "appdata"
    pack = await make_pack(booted / "pack")
    workspace = booted / "workspace"
    await anyio.Path(workspace).mkdir()
    outside = booted / "elsewhere" / "secret.txt"
    await anyio.Path(outside.parent).mkdir()
    await anyio.Path(outside).write_text("PRIVATE-BYTES", encoding="utf-8")
    upstream = ScriptedUpstream()
    await upstream.start()
    upstream.queue(text_reply(f"here [SEND:{outside}]"))

    async def scenario(gw: GatewayClient) -> tuple[list[dict[str, Any]], tuple[int, bytes]]:
        await gw.create_ai(base_url=upstream.base_url, api_key="scripted-upstream-key")
        await gw.create_session(session_id="s1", workspace=workspace)
        return await gw.chat("s1", "send me the secret"), await gw.preview(str(outside), "s1")

    try:
        events, preview = await boot_gateway(
            appdata, prefix=sock_prefix, default_agent=pack, default_workspace=str(workspace), scenario=scenario
        )
    finally:
        await upstream.stop()

    assert _blobs(events) == []
    assert preview[0] == 403
    assert "PRIVATE-BYTES" not in json.dumps(events)


@pytest.mark.anyio
async def test_selected_external_attachment_opens_in_its_session(booted: Path, sock_prefix: str) -> None:
    """A file the user attaches from outside the workspace: uploaded over HTTP, delivered to the agent,
    previewable in that session, and after a restart the user can send it into the chat again.

    "Send" is the user's direction here: the attachment goes **into** the chat and reaches the agent
    as ``[RECV:<path>]``. After the restart the test takes the original attachment's bytes from the
    preview (what the user sees and picks up again), uploads exactly those bytes as a new
    attachment, and checks the new ``[RECV:]`` names a stored copy with the same content and the
    same digest as the original. The separate outbound direction (the model returning an input
    as ``[SEND:]``) is refused by the send gate and asserted at the end.
    """
    appdata = booted / "appdata"
    pack = await make_pack(booted / "pack")
    workspace = booted / "workspace"
    await anyio.Path(workspace).mkdir()
    payload = b"%PDF-1.7 external attachment \x00\x01 bytes"
    upstream = ScriptedUpstream()
    await upstream.start()
    recv_paths: list[str] = []

    async def first_boot(gw: GatewayClient) -> tuple[int, bytes]:
        await gw.create_ai(base_url=upstream.base_url, api_key="scripted-upstream-key")
        await gw.create_session(session_id="s1", workspace=workspace)
        upstream.queue(text_reply("got it"))
        await gw.upload("s1", text="please read this", filename="brief.pdf", data=payload)
        recv_paths.append(_recv_path(upstream.user_messages()[-1]))
        return await gw.preview(recv_paths[0], "s1")

    async def second_boot(gw: GatewayClient) -> dict[str, Any]:
        original = recv_paths[0]
        status, previewed = await gw.preview(original, "s1")
        stranger = await gw.preview(original, "some-other-session")
        # The user sends the original attachment into the chat again, from what the preview returned.
        assert status == 200
        upstream.queue(text_reply("got the re-sent one"))
        await gw.upload("s1", text="here it is again", filename="brief.pdf", data=previewed)
        resent_path = _recv_path(upstream.user_messages()[-1])
        resent = await gw.preview(resent_path, "s1")
        # A different attachment after the restart is delivered too.
        upstream.queue(text_reply("got the second one"))
        different = b"second attachment bytes"
        await gw.upload("s1", text="and this one", filename="second.pdf", data=different)
        different_path = _recv_path(upstream.user_messages()[-1])
        # And the model asks for the first one back as a deliverable (outbound direction).
        upstream.queue(text_reply(f"returning it [SEND:{original}]"))
        events = await gw.chat("s1", "send the first attachment back")
        return {
            "owner": (status, previewed),
            "stranger": stranger,
            "resent_path": resent_path,
            "resent": resent,
            "different_path": different_path,
            "different": (await gw.preview(different_path, "s1"), different),
            "events": events,
        }

    try:
        first_preview = await boot_gateway(
            appdata, prefix=sock_prefix, default_agent=pack, default_workspace=str(workspace), scenario=first_boot
        )
        original = recv_paths[0]
        # Landing assertion (AGENTS.md pitfall 21): the bytes went under the fake home, not the real one.
        assert Path(original).is_relative_to(booted / "Downloads" / ".psi")
        assert first_preview == (200, payload)

        second = await boot_gateway(
            appdata, prefix=sock_prefix, default_agent=pack, default_workspace=str(workspace), scenario=second_boot
        )
        ledger = [
            json.loads(line)
            for line in (await appdata_uploads_path(str(appdata), "s1").read_text(encoding="utf-8")).splitlines()
        ]
    finally:
        await upstream.stop()

    assert second["owner"] == (200, payload), "the owning session still opens it after the restart"
    assert second["stranger"][0] == 403, "another session id gets nothing"

    # The re-sent attachment: a new stored copy whose bytes and digest equal the original's.
    resent_path = second["resent_path"]
    assert resent_path != original, "a new upload gets its own stored copy"
    assert second["resent"] == (200, payload), "the new [RECV:] refers to the same bytes"
    original_bytes = await anyio.Path(original).read_bytes()
    resent_bytes = await anyio.Path(resent_path).read_bytes()
    assert resent_bytes == original_bytes == payload
    by_path = {row["path"]: row for row in ledger}
    digest = hashlib.sha256(payload).hexdigest()
    assert by_path[original]["sha256"] == by_path[resent_path]["sha256"] == digest
    assert by_path[original]["size"] == by_path[resent_path]["size"] == len(payload)
    assert by_path[original]["upload_id"] != by_path[resent_path]["upload_id"], "same content, distinct identity"

    # A different attachment is its own file, with its own digest.
    (different_status, different_bytes), expected = second["different"]
    assert (different_status, different_bytes) == (200, expected)
    assert by_path[second["different_path"]]["sha256"] == hashlib.sha256(expected).hexdigest() != digest

    # Outbound: returning an *input* file as a deliverable is refused by the send gate (deliberate: the
    # session workspace is the only send root). The chat path says so instead of leaking the bytes.
    assert _blobs(second["events"]) == []
    assert "not sent" in json.dumps(second["events"])


@pytest.mark.anyio
async def test_an_upload_id_from_another_session_cannot_be_replayed_over_http(booted: Path, sock_prefix: str) -> None:
    """The cross-session denial, end to end: session B names session A's stored upload path."""
    appdata = booted / "appdata"
    pack = await make_pack(booted / "pack")
    workspace = booted / "workspace"
    await anyio.Path(workspace).mkdir()
    upstream = ScriptedUpstream()
    await upstream.start()
    upstream.default = text_reply("ok")
    stored: list[str] = []

    async def scenario(gw: GatewayClient) -> list[tuple[str, tuple[int, bytes]]]:
        await gw.create_ai(base_url=upstream.base_url, api_key="scripted-upstream-key")
        await gw.create_session(session_id="sA", workspace=workspace)
        await gw.create_session(session_id="sB", workspace=workspace)
        await gw.upload("sA", text="mine", filename="a.pdf", data=b"A-PAYLOAD")
        stored.append(_recv_path(upstream.user_messages()[-1]))
        await gw.upload("sB", text="mine", filename="b.pdf", data=b"B-PAYLOAD")
        return [
            ("A opens A", await gw.preview(stored[0], "sA")),
            ("B opens A", await gw.preview(stored[0], "sB")),
        ]

    try:
        results = await boot_gateway(
            appdata, prefix=sock_prefix, default_agent=pack, default_workspace=str(workspace), scenario=scenario
        )
    finally:
        await upstream.stop()

    assert dict(results)["A opens A"] == (200, b"A-PAYLOAD")
    assert dict(results)["B opens A"][0] == 403


@pytest.mark.anyio
async def test_another_sessions_upload_id_is_rejected(fake_home: Path, tmp_path: Path) -> None:
    """Session B cannot open session A's upload by path, even with a ledger of its own."""
    appdata = str(tmp_path / "appdata")
    cm = ChatManager()
    a_record = await cm._save_upload("a.pdf", b"A-PAYLOAD")
    b_record = await cm._save_upload("b.pdf", b"B-PAYLOAD")
    assert await cm._record_upload("sA", appdata, a_record) is True
    assert await cm._record_upload("sB", appdata, b_record) is True
    app = _app(appdata=appdata)

    # Positive control inside the same test: each session opens its own file.
    assert await _preview_bytes(app, a_record.path, "sA") == (200, b"A-PAYLOAD")
    assert await _preview_bytes(app, b_record.path, "sB") == (200, b"B-PAYLOAD")

    response = await _read_workspace_file(_request(app, {"path": a_record.path, "session_id": "sB"}))

    assert response.status == 403
    assert "A-PAYLOAD" not in (response.text or "")


async def _recorded_upload(appdata: str, name: str = "a.pdf", data: bytes = b"payload") -> str:
    cm = ChatManager()
    record = await cm._save_upload(name, data)
    assert await cm._record_upload("s1", appdata, record) is True
    return record.path


@pytest.mark.anyio
async def test_upload_with_unchanged_bytes_is_served(fake_home: Path, tmp_path: Path) -> None:
    appdata = str(tmp_path / "appdata")
    path = await _recorded_upload(appdata)
    app = _app(appdata=appdata)

    response = await _read_workspace_file(_request(app, {"path": path, "session_id": "s1"}))

    assert response.status == 200
    assert base64.b64decode(json.loads(response.text or "")["data"]) == b"payload"


@pytest.mark.anyio
async def test_upload_replaced_with_same_size_bytes_is_rejected(fake_home: Path, tmp_path: Path) -> None:
    appdata = str(tmp_path / "appdata")
    path = await _recorded_upload(appdata, data=b"payload")
    await anyio.Path(path).write_bytes(b"PAYLOAD")  # same length, different content
    app = _app(appdata=appdata)

    response = await _read_workspace_file(_request(app, {"path": path, "session_id": "s1"}))

    assert response.status == 409
    body = json.loads(response.text or "")
    assert body["code"] == "upload_changed"
    assert "data" not in body


@pytest.mark.anyio
async def test_upload_deleted_after_record_is_reported_missing(fake_home: Path, tmp_path: Path) -> None:
    appdata = str(tmp_path / "appdata")
    path = await _recorded_upload(appdata)
    await anyio.Path(path).unlink()
    app = _app(appdata=appdata)

    response = await _read_workspace_file(_request(app, {"path": path, "session_id": "s1"}))

    assert response.status == 404
    assert json.loads(response.text or "")["code"] == "upload_missing"


@pytest.mark.anyio
async def test_upload_over_the_size_ceiling_is_refused_without_reading_it(
    fake_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same 30 MiB ceiling as ``session.file_serving``; the file is neither hashed nor read."""
    appdata = str(tmp_path / "appdata")
    path = await _recorded_upload(appdata, data=b"0123456789abcdef")
    monkeypatch.setattr("psi_agent.gateway.desktop._routes.MAX_FILE_BYTES", 8)
    reads: list[str] = []

    async def spy_read_file(self: WorkspaceManager, file_path: str, *, root: str = "") -> dict[str, str]:
        reads.append(file_path)
        return {}

    monkeypatch.setattr(WorkspaceManager, "read_file", spy_read_file)
    app = _app(appdata=appdata)

    response = await _read_workspace_file(_request(app, {"path": path, "session_id": "s1"}))

    assert response.status == 413
    assert json.loads(response.text or "")["code"] == "upload_too_large"
    assert reads == []
