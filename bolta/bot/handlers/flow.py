"""Диспетчер ввода и сбора материалов + обработка «свободных» сообщений. Регистрируется последним."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from bolta.bot.base import COLLECT_DONE, INPUT_HANDLERS, Flow, albums
from bolta.bot.handlers.assistant import (
    audio_of,
    extract_with_transcript,
    handle_admin_message,
    handle_employee_message,
    voice_as_text,
)
from bolta.bot.handlers.drafts import collect_draft_item, draft_cancel, idle_admin_message
from bolta.db.base import Database
from bolta.db.models import User
from bolta.domain import permissions as P
from bolta.domain.statuses import Perm
from bolta.i18n import _
from bolta.services.tasks import VISUAL_KINDS
from bolta.ui import keyboards as K
from bolta.ui.callbacks import TaskCb

router = Router(name="flow")


@router.message(Flow.input)
async def on_input(message: Message, state: FSMContext, db: Database, me: User) -> None:
    data = await state.get_data()
    handler = INPUT_HANDLERS.get(data.get("purpose", ""))
    if handler is None:
        await state.clear()
        await message.answer(_("Действие устарело. Начните заново."), reply_markup=K.menu_for(me))
        return
    text = (message.text or "").strip()
    if not text and audio_of(message) is not None:
        text = (await voice_as_text(message, db) or "").strip()
        if not text:
            return
    if not text:
        await message.answer(_("Пожалуйста, отправьте ответ текстом или голосовым."), reply_markup=K.cancel_kb())
        return
    await handler(message, state, db, me, text, data)


@router.message(Flow.collect)
async def on_collect(message: Message, state: FSMContext, db: Database, me: User) -> None:
    data = await state.get_data()
    purpose = data.get("purpose")
    text, att = await extract_with_transcript(message, db)
    if purpose == "draft":
        await collect_draft_item(message, state, db, me, data, text, att)
        return
    items = data.get("items") or {"text": "", "attachments": []}
    if text:
        items["text"] = f"{items['text']}\n{text}".strip()
    if att:
        items["attachments"].append(att)
    data["items"] = items
    await state.set_data(data)
    if not albums.first(message):
        return
    n = len(items["attachments"])
    visual = sum(1 for a in items["attachments"] if a["kind"] in VISUAL_KINDS)
    if purpose == "submit":
        status = _("Загружено файлов: {0} (фото/видео: {1})", n, visual) + (_(", есть комментарий") if items["text"] else "")
        done = _("📤 Подтвердить отправку на проверку")
    else:
        status = _("Добавлено") + (_(" · файлов: {0}", n) if n else "")
        done = _("📨 Отправить") if purpose in ("answer", "question") else _("✅ Готово")
    await message.answer(_("➕ {0}. Можно добавить ещё.", status), reply_markup=K.collect_kb(done))


@router.callback_query(TaskCb.filter(F.a == "c_done"))
async def collect_done(cb: CallbackQuery, state: FSMContext, db: Database, me: User) -> None:
    if await state.get_state() != Flow.collect.state:
        await cb.answer(_("Нечего отправлять — действие уже завершено."), show_alert=True)
        return
    data = await state.get_data()
    handler = COLLECT_DONE.get(data.get("purpose", ""))
    if handler is None:
        await state.clear()
        await cb.answer(_("Действие устарело."), show_alert=True)
        return
    await handler(cb, state, db, me, data)


@router.callback_query(TaskCb.filter(F.a == "c_cancel"))
async def collect_cancel(cb: CallbackQuery, state: FSMContext, db: Database, me: User) -> None:
    data = await state.get_data()
    current = await state.get_state()
    await state.clear()
    await cb.answer(_("Отменено"))
    if current == Flow.collect.state and data.get("purpose") == "draft":
        await draft_cancel(cb, db, me, data)
    elif current:
        await cb.message.answer(_("Действие отменено."))


@router.message(StateFilter(None))
async def idle(message: Message, state: FSMContext, db: Database, me: User) -> None:
    if message.text and message.text.startswith("/"):
        await message.answer(_("Неизвестная команда. /help — помощь."), reply_markup=K.menu_for(me))
        return
    if P.has_perm(me, Perm.CREATE_TASKS):
        if await handle_admin_message(message, state, db, me):
            return
        text, att = await extract_with_transcript(message, db)
        await idle_admin_message(message, state, db, me, text, att)
        return
    if await handle_employee_message(message, db, me):
        return
    await message.answer(
        _("Чтобы отправить отчёт или комментарий, откройте задачу («📌 Мои задачи») и нажмите нужную кнопку."),
        reply_markup=K.menu_for(me),
    )
