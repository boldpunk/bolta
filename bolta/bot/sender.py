"""Отправка медиа: альбомы фото/видео пачками до 10, остальное — по одному."""
from __future__ import annotations

from typing import Any

from aiogram import Bot
from aiogram.types import InputMediaDocument, InputMediaPhoto, InputMediaVideo

CAPTION_LIMIT = 1000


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
