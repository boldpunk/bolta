"""Отправка медиа: альбомы фото/видео пачками до 10, остальное — по одному."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from aiogram import Bot
from aiogram.types import FSInputFile, InputMediaDocument, InputMediaPhoto, InputMediaVideo, Message

CAPTION_LIMIT = 1000
ASSETS = Path(__file__).resolve().parent.parent / "assets"
# file_id загруженных файлов из assets: после первой отправки файл не загружается повторно
_asset_ids: dict[str, str] = {}


async def send_asset(bot: Bot, chat_id: int, kind: str, name: str, **kw: Any) -> Message:
    """Файл из assets (sticker / photo / document): первый раз загружается, дальше — по file_id."""
    send = {"sticker": bot.send_sticker, "photo": bot.send_photo, "document": bot.send_document}[kind]
    if name in _asset_ids:
        return await send(chat_id, _asset_ids[name], **kw)
    msg = await send(chat_id, FSInputFile(ASSETS / name), **kw)
    obj = msg.sticker or msg.document or (msg.photo[-1] if msg.photo else None)
    if obj:
        _asset_ids[name] = obj.file_id
    return msg


async def _send_sticker(bot: Bot, chat_id: int, i: dict[str, Any]) -> None:
    if i.get("file_id"):
        await bot.send_sticker(chat_id, i["file_id"])
        return
    await send_asset(bot, chat_id, "sticker", i["asset"])


def _cap(c: str | None) -> str | None:
    if not c:
        return None
    return c if len(c) <= CAPTION_LIMIT else c[:CAPTION_LIMIT] + "…"


async def send_media(bot: Bot, chat_id: int, items: list[dict[str, Any]]) -> None:
    visual = [i for i in items if i["kind"] in ("photo", "video")]
    docs = [i for i in items if i["kind"] == "document"]
    others = [i for i in items if i["kind"] not in ("photo", "video", "document")]

    for chunk in _chunks(visual, 10):
        if len(chunk) == 1:
            await _single(bot, chat_id, chunk[0])
            continue
        media = [
            (InputMediaPhoto if i["kind"] == "photo" else InputMediaVideo)(media=i["file_id"], caption=_cap(i.get("caption")))
            for i in chunk
        ]
        await bot.send_media_group(chat_id, media=media)
    for chunk in _chunks(docs, 10):
        if len(chunk) == 1:
            await _single(bot, chat_id, chunk[0])
            continue
        await bot.send_media_group(
            chat_id, media=[InputMediaDocument(media=i["file_id"], caption=_cap(i.get("caption"))) for i in chunk]
        )
    for i in others:
        await _single(bot, chat_id, i)


async def _single(bot: Bot, chat_id: int, i: dict[str, Any]) -> None:
    if i["kind"] == "sticker":
        await _send_sticker(bot, chat_id, i)
        return
    kind, fid, cap = i["kind"], i["file_id"], _cap(i.get("caption"))
    if kind == "photo":
        await bot.send_photo(chat_id, fid, caption=cap)
    elif kind == "video":
        await bot.send_video(chat_id, fid, caption=cap)
    elif kind == "video_note":
        await bot.send_video_note(chat_id, fid)
    elif kind == "voice":
        await bot.send_voice(chat_id, fid, caption=cap)
    elif kind == "audio":
        await bot.send_audio(chat_id, fid, caption=cap)
    elif kind == "animation":
        await bot.send_animation(chat_id, fid, caption=cap)
    else:
        await bot.send_document(chat_id, fid, caption=cap)


def _chunks(lst: list, n: int):
    for i in range(0, len(lst), n):
        yield lst[i:i + n]
