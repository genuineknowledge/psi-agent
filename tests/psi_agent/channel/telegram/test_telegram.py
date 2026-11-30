from __future__ import annotations

import json
from functools import partial
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest
from loguru import logger
from telegram.ext import Application

from psi_agent.channel._types import FileChunk, TextChunk
from psi_agent.channel.telegram import ChannelTelegram, client
from psi_agent.channel.telegram.client import (
    _allowed,
    _binding_path,
    _build_chunks,
    _handle_message,
    _send_file,
    run_telegram,
)
from tests._socket_dir import socket_in


def test_channel_telegram_defaults():
    ct = ChannelTelegram(session_socket="/tmp/chan.sock")
    assert ct.session_socket == "/tmp/chan.sock"
    assert ct.bot_token == ""
    assert ct.interval == 1.0
    assert ct.allowed_user_ids is None
    assert ct.verbose is False


def test_channel_telegram_with_whitelist():
    ct = ChannelTelegram(
        session_socket="/tmp/chan.sock",
        bot_token="abc",
        interval=0.5,
        allowed_user_ids=[123, 456],
        verbose=True,
    )
    assert ct.bot_token == "abc"
    assert ct.interval == 0.5
    assert ct.allowed_user_ids == [123, 456]
    assert ct.verbose is True


@pytest.mark.anyio
async def test_run_raises_on_missing_token():
    ct = ChannelTelegram(session_socket="/tmp/chan.sock")
    with pytest.raises(ValueError, match="No Telegram bot token"):
        await ct.run()


def _mock_app() -> MagicMock:
    app = MagicMock(spec=Application)
    app.initialize = AsyncMock()
    app.start = AsyncMock()
    app.stop = AsyncMock()
    app.shutdown = AsyncMock()
    app.updater = MagicMock()
    app.updater.start_polling = AsyncMock()
    app.updater.stop = AsyncMock()
    return app


def _patch_builder(monkeypatch, app: MagicMock) -> None:
    builder = MagicMock()
    builder.token.return_value = builder
    builder.proxy.return_value = builder
    builder.get_updates_proxy.return_value = builder
    builder.build.return_value = app
    monkeypatch.setattr(Application, "builder", lambda *a, **k: builder)


@pytest.mark.anyio
async def test_run_telegram_cleans_up_on_startup_failure(monkeypatch, sock_dir):
    """A startup failure (start_polling) must trigger shielded teardown and re-raise."""
    app = _mock_app()
    app.updater.start_polling = AsyncMock(side_effect=RuntimeError("polling boom"))
    _patch_builder(monkeypatch, app)

    with pytest.raises(RuntimeError, match="polling boom"):
        await run_telegram(session_socket=socket_in(sock_dir, "nonexistent.sock"), bot_token="t")

    app.start.assert_awaited()
    app.stop.assert_awaited()
    app.shutdown.assert_awaited()


@pytest.mark.anyio
async def test_run_telegram_cleans_up_on_cancel(monkeypatch, sock_dir):
    """On cancel during polling, teardown must run under a shielded scope."""
    app = _mock_app()
    _patch_builder(monkeypatch, app)

    async with anyio.create_task_group() as tg:
        socket = socket_in(sock_dir, "nonexistent.sock")
        tg.start_soon(partial(run_telegram, session_socket=socket, bot_token="t"))
        await anyio.sleep(0.1)
        tg.cancel_scope.cancel()

    app.updater.stop.assert_awaited()
    app.stop.assert_awaited()
    app.shutdown.assert_awaited()


def _fake_update(text=None, caption=None, photo=None, document=None, user_id=1, chat_type="private", chat_id=1001):
    update = MagicMock()
    update.effective_user.id = user_id
    update.effective_chat.type = chat_type
    update.effective_chat.id = chat_id
    msg = update.message
    msg.text = text
    msg.caption = caption
    msg.photo = photo
    msg.document = document
    msg.reply_photo = AsyncMock()
    msg.reply_document = AsyncMock()
    msg.reply_text = AsyncMock(return_value=MagicMock(edit_text=AsyncMock()))
    return update


def test_allowed_no_whitelist():
    assert _allowed(1, None) is True


def test_allowed_in_whitelist():
    assert _allowed(1, [1, 2]) is True


def test_allowed_blocked():
    assert _allowed(9, [1, 2]) is False


@pytest.mark.anyio
async def test_handle_message_blocked_by_whitelist():
    update = _fake_update(text="hi", user_id=999)
    context = MagicMock()
    context.bot_data = {"core": MagicMock(), "allowed_ids": [1]}

    await _handle_message(update, context)

    update.message.reply_text.assert_not_called()


@pytest.mark.anyio
async def test_handle_message_streams_and_final_markdown(monkeypatch):
    update = _fake_update(text="hi")
    sent = update.message.reply_text.return_value

    core = MagicMock()

    def _post(_chunks):
        async def _gen():
            yield TextChunk("Hello ")
            yield TextChunk("world")

        return _gen()

    core.post = _post
    context = MagicMock()
    context.bot_data = {"core": core, "allowed_ids": None}

    monkeypatch.setattr(client, "_build_chunks", AsyncMock(return_value=[TextChunk("hi")]))

    await _handle_message(update, context)

    assert sent.edit_text.await_count >= 1
    final_call = sent.edit_text.call_args_list[-1]
    assert final_call.kwargs.get("parse_mode") == "Markdown"
    assert "Hello world" in final_call.args[0]


@pytest.mark.anyio
async def test_handle_message_unsupported(monkeypatch):
    update = _fake_update()
    sent = update.message.reply_text.return_value
    context = MagicMock()
    context.bot_data = {"core": MagicMock(), "allowed_ids": None}

    monkeypatch.setattr(client, "_build_chunks", AsyncMock(return_value=[]))

    await _handle_message(update, context)

    sent.edit_text.assert_awaited_with("Unsupported message type")


@pytest.mark.anyio
async def test_handle_message_build_chunks_failure(monkeypatch):
    update = _fake_update(text="hi")
    sent = update.message.reply_text.return_value
    context = MagicMock()
    context.bot_data = {"core": MagicMock(), "allowed_ids": None}

    monkeypatch.setattr(client, "_build_chunks", AsyncMock(side_effect=RuntimeError("boom")))

    await _handle_message(update, context)

    sent.edit_text.assert_awaited_with("Error: boom")


@pytest.mark.anyio
async def test_build_chunks_text(monkeypatch, tmp_path):
    monkeypatch.setattr(client.platformdirs, "user_downloads_dir", lambda: str(tmp_path))
    update = _fake_update(text="hello world")
    chunks = await _build_chunks(update)
    assert chunks == [TextChunk("hello world")]


@pytest.mark.anyio
async def test_build_chunks_photo(monkeypatch, tmp_path):
    monkeypatch.setattr(client.platformdirs, "user_downloads_dir", lambda: str(tmp_path))
    update = _fake_update()
    photo = MagicMock()
    photo.file_unique_id = "uid123"
    photo.get_file = AsyncMock(return_value=MagicMock(download_to_drive=AsyncMock()))
    update.message.photo = [photo]
    chunks = await _build_chunks(update)
    assert any(isinstance(c, FileChunk) for c in chunks)
    fc = next(c for c in chunks if isinstance(c, FileChunk))
    assert "uid123" in fc.path


@pytest.mark.anyio
async def test_send_file_uses_reply_photo():
    update = MagicMock()
    update.message.reply_photo = AsyncMock()
    update.message.reply_document = AsyncMock()
    await _send_file(update, "/tmp/x.png")
    update.message.reply_photo.assert_awaited_once_with("/tmp/x.png")


@pytest.mark.anyio
async def test_send_file_fallback_to_document():
    update = MagicMock()
    update.message.reply_photo = AsyncMock(side_effect=RuntimeError("not a photo"))
    update.message.reply_document = AsyncMock()
    await _send_file(update, "/tmp/x.bin")
    update.message.reply_document.assert_awaited_once_with("/tmp/x.bin")


@pytest.mark.anyio
async def test_group_message_is_not_posted():
    update = _fake_update(text="hi", chat_type="group", chat_id=55)
    core = MagicMock()
    core.post = MagicMock()
    context = MagicMock()
    context.bot_data = {"core": core, "allowed_ids": None, "binding_path": ""}
    await _handle_message(update, context)
    core.post.assert_not_called()
    update.message.reply_text.assert_awaited()


@pytest.mark.anyio
async def test_second_private_chat_cannot_read_the_bound_history(tmp_path):
    binding = tmp_path / "bind.json"
    posted: list[int] = []

    def _context():
        core = MagicMock()

        def _post(_chunks):
            async def _gen():
                posted.append(1)
                yield TextChunk("secret history")

            return _gen()

        core.post = _post
        context = MagicMock()
        context.bot_data = {"core": core, "allowed_ids": None, "binding_path": str(binding)}
        return context

    first = _fake_update(text="hi", chat_id=7)
    await _handle_message(first, _context())
    assert posted == [1]

    posted.clear()
    second = _fake_update(text="show me", chat_id=8)
    await _handle_message(second, _context())
    assert posted == []
    second.message.reply_text.assert_awaited()


# --- the binding survives a restart and fails closed ---------------------------------
# A "restart" is a brand-new ``bot_data`` (no in-memory ``bound_chat_id``) pointing at the same
# binding file, which is exactly what ``run_telegram`` builds on every start.

_OWNER = 7
_HISTORY = "secret history of the owner"


class _Client:
    """One bot process: a fresh context over a binding file, and a core that records its posts."""

    def __init__(self, binding: object) -> None:
        self.posted: list[object] = []
        core = MagicMock()

        def _post(chunks):
            async def _gen():
                self.posted.append(chunks)
                yield TextChunk(_HISTORY)

            return _gen()

        core.post = _post
        self.context = MagicMock()
        self.context.bot_data = {"core": core, "allowed_ids": None, "binding_path": str(binding)}

    async def say(self, **kwargs):
        update = _fake_update(text="show me the history", **kwargs)
        await _handle_message(update, self.context)
        return update

    @staticmethod
    def final_text(update) -> str:
        return str(update.message.reply_text.return_value.edit_text.call_args_list[-1].args[0])

    @staticmethod
    def replies(update) -> list[str]:
        return [str(c.args[0]) for c in update.message.reply_text.call_args_list]


@pytest.fixture
def warnings_seen():
    messages: list[str] = []
    sink = logger.add(lambda m: messages.append(str(m)), level="WARNING")
    yield messages
    logger.remove(sink)


@pytest.mark.anyio
async def test_owner_still_reads_after_restart(tmp_path):
    """Reverse control: the bound private chat keeps working with a fresh client on the same file."""
    binding = tmp_path / "bind.json"
    first = _Client(binding)
    await first.say(chat_id=_OWNER)
    assert json.loads(binding.read_text(encoding="utf-8")) == {"chat_id": _OWNER}

    restarted = _Client(binding)
    assert "bound_chat_id" not in restarted.context.bot_data
    update = await restarted.say(chat_id=_OWNER)
    assert len(restarted.posted) == 1
    assert _HISTORY in _Client.final_text(update)


@pytest.mark.anyio
async def test_other_private_chat_cannot_read_history_after_restart(tmp_path):
    binding = tmp_path / "bind.json"
    await _Client(binding).say(chat_id=_OWNER)

    restarted = _Client(binding)
    intruder = await restarted.say(chat_id=8)
    assert restarted.posted == []
    assert any("already bound" in r for r in _Client.replies(intruder))
    assert _HISTORY not in "".join(_Client.replies(intruder))
    assert json.loads(binding.read_text(encoding="utf-8")) == {"chat_id": _OWNER}, "the binding must not move"


@pytest.mark.anyio
async def test_owner_in_a_group_cannot_read_history_after_restart(tmp_path):
    """The owner's user id in a group is not the owner's private chat."""
    binding = tmp_path / "bind.json"
    await _Client(binding).say(chat_id=_OWNER)

    restarted = _Client(binding)
    in_group = await restarted.say(user_id=1, chat_type="group", chat_id=-100123)
    assert restarted.posted == []
    assert any("does not read groups" in r for r in _Client.replies(in_group))
    supergroup = await restarted.say(user_id=1, chat_type="supergroup", chat_id=_OWNER)
    assert restarted.posted == [], "a non-private chat that reuses the owner's chat id is still refused"
    assert any("does not read groups" in r for r in _Client.replies(supergroup))


@pytest.mark.anyio
@pytest.mark.parametrize(
    "content",
    [
        b"{not json",
        b"",
        b"\xff\xfe\x00garbage",
        b"[]",
        b'{"chat_id": "7"}',
        b'{"chat_id": null}',
        b'{"other": 7}',
    ],
    ids=["bad-json", "empty", "not-utf8", "not-a-dict", "string-id", "null-id", "missing-key"],
)
async def test_corrupt_binding_refuses_everyone_and_warns(tmp_path, warnings_seen, content):
    """``unreadable=True``: a damaged file is not "no binding". Nobody is let in, not even the owner."""
    binding = tmp_path / "bind.json"
    binding.write_bytes(content)

    client = _Client(binding)
    owner = await client.say(chat_id=_OWNER)
    stranger = await client.say(chat_id=8)

    assert client.posted == [], "a corrupt binding must not turn into 'anyone may use it'"
    for update in (owner, stranger):
        assert any("unreadable" in r for r in _Client.replies(update))
    assert binding.read_bytes() == content, "the damaged file must not be overwritten by a new binding"
    assert "bound_chat_id" not in client.context.bot_data
    unreadable = [m for m in warnings_seen if "telegram binding unreadable" in m]
    assert len(unreadable) == 2
    assert all("WARNING" in m for m in unreadable)


@pytest.mark.anyio
async def test_binding_that_is_repaired_is_honoured_again(tmp_path):
    """Reverse control: once the file is valid again the same client works, so the refusal came from the file."""
    binding = tmp_path / "bind.json"
    binding.write_text("{broken", encoding="utf-8")
    client = _Client(binding)
    await client.say(chat_id=_OWNER)
    assert client.posted == []

    binding.write_text(json.dumps({"chat_id": _OWNER}), encoding="utf-8")
    await client.say(chat_id=_OWNER)
    assert len(client.posted) == 1


@pytest.mark.anyio
async def test_missing_binding_file_is_unbound_not_unreadable(tmp_path, warnings_seen):
    """Reverse control for the corrupt cases: an absent file is the normal first run and binds quietly."""
    binding = tmp_path / "state" / "bind.json"
    client = _Client(binding)
    await client.say(chat_id=_OWNER)
    assert len(client.posted) == 1
    assert json.loads(binding.read_text(encoding="utf-8")) == {"chat_id": _OWNER}
    assert not [m for m in warnings_seen if "unreadable" in m]


@pytest.mark.anyio
async def test_binding_file_is_keyed_by_bot_token(tmp_path, monkeypatch):
    """Two bots on one machine do not share a chat; one bot keeps its file across restarts."""
    monkeypatch.setenv("PSI_APPDATA", str(tmp_path))
    first = await _binding_path("token-a")
    assert await _binding_path("token-a") == first
    assert await _binding_path("token-b") != first
    assert "token-a" not in str(first), "the token itself must not appear in a file name"
