"""Общие элементы обработчиков: состояния, реестры ввода, извлечение вложений, ошибки."""
from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message, TelegramObject
from sqlalchemy.orm.exc import StaleDataError

from bolta.config import get_config
from bolta.db.base import Database
from bolta.db.models import User
from bolta.domain import permissions as P
from bolta.domain.permissions import AccessDenied
from bolta.i18n import _
from bolta.services.tasks import TaskError

log = logging.getLogger(__name__)


class Flow(StatesGroup):
    input = State()  # ожидаем одно текстовое значение; data["purpose"] определяет обработчик
    collect = State()  # собираем несколько сообщений (текст/медиа) до нажатия «Готово»


InputHandler = Callable[[Message, FSMContext, Database, User, str, dict[str, Any]], Awaitable[None]]
CollectHandler = Callable[[CallbackQuery, FSMContext, Database, User, dict[str, Any]], Awaitable[None]]

INPUT_HANDLERS: dict[str, InputHandler] = {}
COLLECT_DONE: dict[str, CollectHandler] = {}
COLLECT_ITEM: dict[str, Callable[..., Awaitable[None]]] = {}


def on_input(purpose: str):
    def deco(fn: InputHandler) -> InputHandler:
        INPUT_HANDLERS[purpose] = fn
        return fn

    return deco


def on_collect_done(purpose: str):
    def deco(fn: CollectHandler) -> CollectHandler:
        COLLECT_DONE[purpose] = fn
        return fn

    return deco


async def ask_input(target: Message, state: FSMContext, purpose: str, prompt: str,
                    markup: InlineKeyboardMarkup | None = None, **data: Any) -> None:
    await state.set_state(Flow.input)
    await state.set_data({"purpose": purpose, **data})
    await target.answer(prompt, reply_markup=markup)


# --- вложения -----------------------------------------------------------------------


class UnsupportedContent(Exception):
    pass


def extract(message: Message) -> tuple[str | None, dict[str, Any] | None]:
    """Текст/подпись и вложение из сообщения (в т. ч. пересланного)."""
    cfg = get_config()
    text = message.text or message.caption
    att: dict[str, Any] | None = None
    if message.photo:
        p = message.photo[-1]
        att = {"kind": "photo", "file_id": p.file_id, "file_unique_id": p.file_unique_id, "file_size": p.file_size}
    elif message.video:
        v = message.video
        att = {"kind": "video", "file_id": v.file_id, "file_unique_id": v.file_unique_id, "file_size": v.file_size,
               "mime_type": v.mime_type, "file_name": v.file_name}
    elif message.video_note:
        v = message.video_note
        att = {"kind": "video_note", "file_id": v.file_id, "file_unique_id": v.file_unique_id, "file_size": v.file_size}
    elif message.voice:
        v = message.voice
        att = {"kind": "voice", "file_id": v.file_id, "file_unique_id": v.file_unique_id, "file_size": v.file_size,
               "mime_type": v.mime_type}
    elif message.audio:
        a = message.audio
        att = {"kind": "audio", "file_id": a.file_id, "file_unique_id": a.file_unique_id, "file_size": a.file_size,
               "mime_type": a.mime_type, "file_name": a.file_name}
    elif message.animation:
        a = message.animation
        att = {"kind": "animation", "file_id": a.file_id, "file_unique_id": a.file_unique_id, "file_size": a.file_size}
    elif message.document:
        d = message.document
        ext = (d.file_name or "").rsplit(".", 1)[-1].lower() if d.file_name and "." in d.file_name else ""
        if ext in cfg.blocked_extensions:
            raise UnsupportedContent(_("Файлы .{0} не принимаются.", ext))
        if d.file_size and d.file_size > cfg.max_file_size:
            raise UnsupportedContent(_("Файл слишком большой."))
        att = {"kind": "document", "file_id": d.file_id, "file_unique_id": d.file_unique_id, "file_size": d.file_size,
               "mime_type": d.mime_type, "file_name": d.file_name}
    elif not text:
        raise UnsupportedContent(_("Этот тип сообщения не поддерживается. Отправьте текст, фото, видео, кружок, "
                                 "голосовое, аудио или файл."))
    # Подпись к медиа идёт в общий текст (описание / комментарий), а не дублируется на вложении
    return text, att


class AlbumTracker:
    """Чтобы на альбом из 10 фото не отвечать 10 раз."""

    def __init__(self, ttl: float = 30.0):
        self.ttl = ttl
        self._seen: dict[str, float] = {}

    def first(self, message: Message) -> bool:
        gid = message.media_group_id
        if not gid:
            return True
        now = time.monotonic()
        self._seen = {k: v for k, v in self._seen.items() if now - v < self.ttl}
        if gid in self._seen:
            self._seen[gid] = now
            return False
        self._seen[gid] = now
        return True


albums = AlbumTracker()


# --- доступ и ошибки ------------------------------------------------------------------


class AccessMiddleware(BaseMiddleware):
    """Для защищённых роутеров: только активированные пользователи; ошибки бизнес-логики — понятным текстом."""

    async def __call__(self, handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        me: User | None = data.get("me")
        if not P.is_active(me):
            await _reply(event, _("⏳ Доступ ещё не подтверждён супер-админом. Нажмите /start, если ещё не отправляли заявку."))
            return None
        try:
            return await handler(event, data)
        except (TaskError, AccessDenied) as e:
            await _reply(event, f"⚠️ {e.message}")
        except StaleDataError:
            await _reply(event, _("⚠️ Задачу только что изменил другой пользователь. Откройте карточку заново."))
        except UnsupportedContent as e:
            await _reply(event, f"⚠️ {e}")
        return None


async def _reply(event: TelegramObject, text: str) -> None:
    if isinstance(event, CallbackQuery):
        await event.answer(text[:200], show_alert=True)
    elif isinstance(event, Message):
        await event.answer(text)


async def safe_edit(cb: CallbackQuery, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    """Отредактировать сообщение с кнопкой, а если нельзя (медиа, старое) — отправить новое."""
    try:
        await cb.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except Exception:  # noqa: BLE001
        await cb.message.answer(text, reply_markup=markup, disable_web_page_preview=True)
