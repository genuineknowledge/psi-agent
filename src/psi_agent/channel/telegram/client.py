"""Telegram bot client — handler, file send, main loop."""

from __future__ import annotations

import hashlib
import json
from contextlib import aclosing
from datetime import date

import anyio
import platformdirs
from loguru import logger
from telegram import Update
from telegram.ext import Application, ContextTypes, MessageHandler, filters

from psi_agent._appdata import resolve_appdata_root
from psi_agent.channel._core import ChannelCore
from psi_agent.channel._types import FileChunk, InputChunk, TextChunk


def _allowed(user_id: int, allowed_ids: list[int] | None) -> bool:
    if allowed_ids is None:
        return True
    return user_id in allowed_ids


async def _binding_path(bot_token: str) -> anyio.Path:
    """One file per bot token, so two bots on one machine do not share a chat."""
    digest = hashlib.sha256(bot_token.encode()).hexdigest()[:16]
    root = await resolve_appdata_root()
    return anyio.Path(root) / "telegram" / f"{digest}.json"


async def _read_bound_chat(context: ContextTypes.DEFAULT_TYPE) -> tuple[int | None, bool]:
    """Return ``(chat_id, unreadable)``.

    A missing file is unbound: the first private chat may claim it. A file that
    exists but cannot be read is not unbound. Deliberate: treating a corrupt record
    as "no binding" would attach the next private chat and open the previous
    session's history to it.
    """
    raw_path = context.bot_data.get("binding_path")
    if isinstance(raw_path, str) and raw_path:
        path = anyio.Path(raw_path)
        if not await path.is_file():
            return None, False
        try:
            data = json.loads(await path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeError):
            return None, True
        chat_id = data.get("chat_id") if isinstance(data, dict) else None
        if not isinstance(chat_id, int):
            return None, True
        return chat_id, False
    cached = context.bot_data.get("bound_chat_id")
    if isinstance(cached, int):
        return cached, False
    return None, False


async def _store_bound_chat(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    context.bot_data["bound_chat_id"] = chat_id
    raw_path = context.bot_data.get("binding_path")
    if not isinstance(raw_path, str) or not raw_path:
        return
    path = anyio.Path(raw_path)
    await path.parent.mkdir(parents=True, exist_ok=True)
    await path.write_text(json.dumps({"chat_id": chat_id}), encoding="utf-8")


async def _accept_private_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """One process serves one private chat. Groups and a second chat stay out."""
    if update.message is None or update.effective_chat is None:
        return False
    chat_type = update.effective_chat.type if isinstance(update.effective_chat.type, str) else ""
    chat_id = update.effective_chat.id if isinstance(update.effective_chat.id, int) else None
    if chat_type != "private" or chat_id is None:
        await update.message.reply_text("This bot accepts one private chat and does not read groups.")
        logger.info(f"telegram chat refused type={chat_type!r}")
        return False
    bound, unreadable = await _read_bound_chat(context)
    if unreadable:
        await update.message.reply_text(
            "This bot's saved chat binding is unreadable. "
            "It will not attach this chat or open another chat's history. "
            "Repair or remove the binding file, then start the bot again."
        )
        logger.warning(f"telegram binding unreadable; chat {chat_id} refused")
        return False
    if bound is None:
        await _store_bound_chat(context, chat_id)
        logger.info(f"telegram bound to private chat {chat_id}")
        return True
    if bound != chat_id:
        await update.message.reply_text(
            "This bot is already bound to a different private chat. That chat's history is not available here."
        )
        logger.info(f"telegram chat {chat_id} refused; bound to {bound}")
        return False
    return True


async def _send_file(update: Update, path: str) -> None:
    if update.message is None:
        return
    logger.debug(f"path={path}")
    try:
        await update.message.reply_photo(path)
        logger.debug("reply_photo OK")
    except Exception as e:
        logger.debug(f"reply_photo failed ({e}), fallback to reply_document")
        await update.message.reply_document(path)


async def _build_chunks(update: Update) -> list[InputChunk]:
    if update.message is None:
        return []

    chunks: list[InputChunk] = []
    downloads = anyio.Path(platformdirs.user_downloads_dir()) / ".psi" / str(date.today())
    await downloads.mkdir(parents=True, exist_ok=True)
    logger.debug(f"downloads_dir={downloads}")

    if update.message.text:
        logger.debug(f"text ({len(update.message.text)} chars)")
        chunks.append(TextChunk(update.message.text))
    elif update.message.caption:
        logger.debug(f"caption ({len(update.message.caption)} chars)")
        chunks.append(TextChunk(update.message.caption))

    if update.message.photo:
        photo = update.message.photo[-1]
        logger.debug(f"photo file_unique_id={photo.file_unique_id} size={photo.width}x{photo.height}")
        try:
            tfile = await photo.get_file()
            path = str(downloads / f"{photo.file_unique_id}.jpg")
            await tfile.download_to_drive(path)
            logger.debug(f"photo downloaded to {path}")
            chunks.append(FileChunk(path))
        except Exception as e:
            logger.error(f"photo download failed — {e}")

    if update.message.document:
        doc = update.message.document
        logger.debug(f"document file_name={doc.file_name} file_size={doc.file_size}")
        try:
            tfile = await doc.get_file()
            if doc.file_name:
                stem = anyio.Path(doc.file_name).stem
                ext = anyio.Path(doc.file_name).suffix
                name = f"{stem}-{doc.file_unique_id}{ext}"
            else:
                name = doc.file_unique_id
            path = str(downloads / name)
            await tfile.download_to_drive(path)
            logger.debug(f"document downloaded to {path}")
            chunks.append(FileChunk(path))
        except Exception as e:
            logger.error(f"document download failed — {e}")

    logger.debug(f"total {len(chunks)} chunk(s)")
    return chunks


async def _handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message is None or update.effective_user is None:
        return

    user_id = update.effective_user.id
    core: ChannelCore = context.bot_data["core"]
    allowed_ids: list[int] | None = context.bot_data["allowed_ids"]

    if not _allowed(user_id, allowed_ids):
        logger.debug(f"user {user_id} blocked by whitelist")
        return

    if not await _accept_private_chat(update, context):
        return

    logger.debug(f"user_id={user_id}")

    sent = await update.message.reply_text("...")
    logger.debug("placeholder sent")

    try:
        chunks = await _build_chunks(update)
    except Exception as e:
        logger.error(f"_build_chunks failed — {e}")
        await sent.edit_text(f"Error: {e}")
        return

    if not chunks:
        logger.debug("no chunks, unsupported type")
        await sent.edit_text("Unsupported message type")
        return

    logger.debug(f"posting {len(chunks)} chunk(s) to ChannelCore")
    accumulated = ""
    try:
        async with aclosing(core.post(chunks)) as stream:
            async for chunk in stream:
                if isinstance(chunk, TextChunk):
                    accumulated += chunk.text
                    if accumulated.strip():
                        await sent.edit_text(accumulated)
                        logger.debug(f"edit_text ({len(accumulated)} chars)")
                elif isinstance(chunk, FileChunk):
                    logger.debug(f"received FileChunk ({chunk.path})")
                    await _send_file(update, chunk.path)
            logger.debug("stream completed")
    except Exception as e:
        logger.error(f"Message handling error — {e!r}")
        await sent.edit_text(f"Error: {e}")
        return

    try:
        await sent.edit_text(accumulated, parse_mode="Markdown")
    except Exception as e:
        logger.debug(f"Markdown edit failed — {e}")


async def run_telegram(
    *,
    session_socket: str,
    bot_token: str,
    interval: float = 1.0,
    idle_drain: float = 5.0,
    allowed_user_ids: list[int] | None = None,
    proxy: str = "",
) -> None:
    builder = Application.builder().token(bot_token)
    if proxy:
        logger.debug(f"proxy={proxy}")
        builder = builder.proxy(proxy).get_updates_proxy(proxy)
    app = builder.build()
    if not isinstance(app, Application):
        raise TypeError("Failed to build Application")

    async with ChannelCore(session_socket, interval=interval, idle_drain=idle_drain) as core:
        app.bot_data["core"] = core
        app.bot_data["allowed_ids"] = allowed_user_ids
        app.bot_data["binding_path"] = str(await _binding_path(bot_token))

        app.add_handler(MessageHandler(filters.ALL, _handle_message))
        logger.debug("handler registered (all messages)")

        try:
            await app.initialize()
            await app.start()
            if app.updater is None:
                raise RuntimeError("Application has no updater")
            await app.updater.start_polling()
            logger.info(f"Telegram bot polling started (session={session_socket} interval={interval})")
            await anyio.sleep_forever()
        finally:
            logger.info("Shutting down Telegram bot")
            with anyio.CancelScope(shield=True):
                if app.updater is not None:
                    try:
                        await app.updater.stop()
                    except Exception as e:
                        logger.warning(f"Telegram updater.stop failed: {e}")
                try:
                    await app.stop()
                except Exception as e:
                    logger.warning(f"Telegram app.stop failed: {e}")
                try:
                    await app.shutdown()
                except Exception as e:
                    logger.warning(f"Telegram app.shutdown failed: {e}")
            logger.info("Telegram bot shutdown complete")
