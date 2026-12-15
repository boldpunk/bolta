"""Создание задачи администратором: сбор материалов → предпросмотр → отправка."""
from __future__ import annotations

from typing import Any

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select

from bolta.bot.base import Flow, albums, ask_input, on_collect_done, on_input, safe_edit
from bolta.db.base import Database
from bolta.db.models import Task, User
from bolta.domain import permissions as P
from bolta.domain.statuses import Perm, Priority, TaskStatus, task_code
from bolta.i18n import _, variants
from bolta.services import tasks as T
from bolta.services import users as U
from bolta.services.settings import get_setting
from bolta.ui import keyboards as K
from bolta.ui.callbacks import DraftCb
from bolta.ui.render import h, task_card

router = Router(name="drafts")

COLLECT_HINT = ("Отправляйте текст, фото, видео, кружки, голосовые или файлы — всё войдёт в одну задачу.\n"
                "Когда закончите, нажмите «Готово».")


async def show_hub(target: Message, db: Database, me: User, draft_id: int, *, edit: CallbackQuery | None = None,
                   note: str | None = None) -> None:
    async with db.session() as s:
        task = await T.get_draft(s, me, draft_id)
        tz = await T.tz_for(s, me)
        atts = len(await T.draft_attachments(s, task.id))
        text = task_card(task, tz, attachments=atts, header=_("👁 Предпросмотр задачи"))
        if not task.assignee_id:
            text += _("\n\n⚠️ Исполнитель не выбран")
        if note:
            text = f"{note}\n\n{text}"
        markup = K.draft_kb(task)
    if edit:
        await safe_edit(edit, text, markup)
    else:
        await target.answer(text, reply_markup=markup, disable_web_page_preview=True)


async def start_collect(message: Message, state: FSMContext, draft_id: int, first: bool = True) -> None:
    await state.set_state(Flow.collect)
    await state.set_data({"purpose": "draft", "id": draft_id})
    if first:
        await message.answer(_("📝 Черновик задачи создан.\n{0}", _(COLLECT_HINT)), reply_markup=K.collect_kb())


@router.message(Command("new"))
@router.message(F.text.in_(variants(K.BTN_CREATE)))
async def new_task(message: Message, state: FSMContext, db: Database, me: User) -> None:
    P.require(P.has_perm(me, Perm.CREATE_TASKS), _("У вас нет права создавать задачи."))
    await state.clear()
    async with db.session() as s:
        drafts = (await s.scalars(select(Task).where(Task.author_id == me.id, Task.status == TaskStatus.DRAFT)
                                  .order_by(Task.id.desc()).limit(5))).unique().all()
        if drafts:
            b = InlineKeyboardBuilder()
            for d in drafts:
                b.button(text=f"📝 {d.title or (d.description[:30] or _('Без названия'))}", callback_data=DraftCb(a="open", id=d.id))
            b.button(text=_("➕ Новая задача"), callback_data=DraftCb(a="new", id=0))
            b.adjust(1)
            await message.answer(_("Есть незавершённые черновики. Продолжить или начать новую?"), reply_markup=b.as_markup())
            return
        draft = await T.create_draft(s, me)
    await message.answer(_("Опишите задачу: отправьте текст, голосовое, фото, видео или перешлите сообщение.\n"
                         "Можно несколько сообщений подряд, затем «Готово»."), reply_markup=K.collect_kb())
    await start_collect(message, state, draft.id, first=False)


@router.callback_query(DraftCb.filter(F.a == "new"))
async def new_from_cb(cb: CallbackQuery, state: FSMContext, db: Database, me: User) -> None:
    async with db.session() as s:
        draft = await T.create_draft(s, me)
    await cb.answer()
    await cb.message.answer(_("Опишите задачу: текст, голосовое, фото, видео или пересланное сообщение."),
                            reply_markup=K.collect_kb())
    await start_collect(cb.message, state, draft.id, first=False)


@router.callback_query(DraftCb.filter(F.a == "open"))
async def open_draft(cb: CallbackQuery, callback_data: DraftCb, state: FSMContext, db: Database, me: User) -> None:
    await state.clear()
    await cb.answer()
    await show_hub(cb.message, db, me, callback_data.id)


# --- сбор материалов -----------------------------------------------------------------


async def collect_draft_item(message: Message, state: FSMContext, db: Database, me: User, data: dict[str, Any],
                             text: str | None, att: dict[str, Any] | None) -> None:
    async with db.session() as s:
        draft = await T.get_draft(s, me, data["id"])
        await T.append_to_draft(s, me, draft, T.Content(text or "", [att] if att else []))
    if albums.first(message):
        await message.answer(_("➕ Добавлено. Можно отправить ещё или нажать «Готово»."), reply_markup=K.collect_kb())


async def idle_admin_message(message: Message, state: FSMContext, db: Database, me: User,
                             text: str | None, att: dict[str, Any] | None) -> None:
    """Сообщение администратора вне сценария (пересылка, фото, файл) → черновик задачи из него."""
    async with db.session() as s:
        draft = await T.create_draft(s, me, T.Content(text or "", [att] if att else []))
    await start_collect(message, state, draft.id, first=False)
    await message.answer(_("📝 Создаю задачу из этого сообщения.\n") + _(COLLECT_HINT), reply_markup=K.collect_kb())


@on_collect_done("draft")
async def draft_done(cb: CallbackQuery, state: FSMContext, db: Database, me: User, data: dict[str, Any]) -> None:
    await state.clear()
    draft_id = data["id"]
    async with db.session() as s:
        draft = await T.get_draft(s, me, draft_id)
        atts = await T.draft_attachments(s, draft.id)
        if not draft.description and not atts:
            await cb.answer(_("Сначала отправьте описание или материалы задачи."), show_alert=True)
            await state.set_state(Flow.collect)
            await state.set_data(data)
            return
        if not draft.title:
            draft.title = T.suggest_title(draft.description, [{"kind": a.kind} for a in atts])
        need_assignee = not draft.assignee_id
    await cb.answer()
    if need_assignee:
        await pick_assignee(cb, db, me, draft_id)
    else:
        await show_hub(cb.message, db, me, draft_id)


async def draft_cancel(cb: CallbackQuery, db: Database, me: User, data: dict[str, Any]) -> None:
    async with db.session() as s:
        draft = await T.get_draft(s, me, data["id"])
        empty = not draft.description and not await T.draft_attachments(s, draft.id)
        if empty:
            await T.delete_draft(s, me, draft.id)
    if empty:
        await cb.message.answer(_("Создание задачи отменено."))
    else:
        b = InlineKeyboardBuilder()
        b.button(text=_("🗑 Удалить черновик"), callback_data=DraftCb(a="drop", id=data["id"]))
        b.button(text=_("👁 К предпросмотру"), callback_data=DraftCb(a="open", id=data["id"]))
        b.adjust(1)
        await cb.message.answer(_("Сбор материалов остановлен. Черновик сохранён."), reply_markup=b.as_markup())


# --- редактирование черновика -------------------------------------------------------


async def pick_assignee_msg(message: Message, db: Database, me: User, draft_id: int) -> None:
    async with db.session() as s:
        users = await U.active_users(s, assignable_by=me)
    if not users:
        await message.answer(_("Нет сотрудников, которым вы можете поставить задачу. "
                             "Подключите сотрудников в разделе «Сотрудники»."))
        return
    await message.answer(_("🎯 Выберите ответственного исполнителя:"),
                         reply_markup=K.user_pick_kb(users, "set_assignee", draft_id))


async def pick_assignee(cb: CallbackQuery, db: Database, me: User, draft_id: int) -> None:
    await pick_assignee_msg(cb.message, db, me, draft_id)


@router.callback_query(DraftCb.filter())
async def draft_action(cb: CallbackQuery, callback_data: DraftCb, state: FSMContext, db: Database, me: User) -> None:
    a, did, x = callback_data.a, callback_data.id, callback_data.x
    if a == "assignee":
        await cb.answer()
        await pick_assignee(cb, db, me, did)
        return
    if a == "set_assignee":
        async with db.session() as s:
            draft = await T.get_draft(s, me, did)
            user = await s.get(User, int(x))
            if not P.is_active(user):
                await cb.answer(_("Сотрудник не активен"), show_alert=True)
                return
            P.require(P.can_assign_to(me, user), _("Менеджер может ставить задачи только сотрудникам."))
            draft.assignee_id = user.id
            await T.set_participants(s, draft, draft.participant_ids)
        await cb.answer(_("Исполнитель: {0}", user.name))
        await show_hub(cb.message, db, me, did, edit=cb)
        return
    if a in ("parts", "toggle_part"):
        async with db.session() as s:
            draft = await T.get_draft(s, me, did)
            if a == "toggle_part":
                ids = set(draft.participant_ids) ^ {int(x)}
                await T.set_participants(s, draft, sorted(ids))
                await s.flush()
            selected = set(draft.participant_ids)
            users = await U.active_users(s, exclude={draft.assignee_id} if draft.assignee_id else None,
                                         assignable_by=me)
        markup = K.user_pick_kb(users, "toggle_part", did, selected=selected,
                                extra=[(_("✅ Готово"), DraftCb(a="open_edit", id=did))])
        text = _("👥 Отметьте дополнительных участников (ответственный остаётся один):")
        await cb.answer()
        if a == "parts":
            await cb.message.answer(text, reply_markup=markup)
        else:
            await cb.message.edit_reply_markup(reply_markup=markup)
        return
    if a == "open_edit":
        await cb.answer()
        await show_hub(cb.message, db, me, did, edit=cb)
        return
    if a == "prio":
        await cb.answer()
        await cb.message.answer(_("⚡️ Приоритет:"), reply_markup=K.priority_kb(did))
        return
    if a == "set_prio":
        async with db.session() as s:
            draft = await T.get_draft(s, me, did)
            draft.priority = Priority(x).value
        await cb.answer()
        await show_hub(cb.message, db, me, did, edit=cb)
        return
    if a == "cat":
        async with db.session() as s:
            cats = await get_setting(s, "categories")
        await cb.answer()
        await cb.message.answer(_("🏷 Категория:"), reply_markup=K.category_kb(did, cats))
        return
    if a == "set_cat":
        async with db.session() as s:
            draft = await T.get_draft(s, me, did)
            cats = await get_setting(s, "categories")
            draft.category = None if x == "-" else cats[int(x)] if int(x) < len(cats) else None
        await cb.answer()
        await show_hub(cb.message, db, me, did, edit=cb)
        return
    if a == "dl":
        async with db.session() as s:
            tz = await T.tz_for(s, me)
        await cb.answer()
        await state.set_state(Flow.input)
        await state.set_data({"purpose": "dl_manual", "ctx": "draft", "id": did})
        await cb.message.answer(_("🗓 Желаемый срок выполнения (сотрудник сможет выбрать свой)."
                                "\n\n✍️ Можно написать или надиктовать: «через 3 дня», «в пятницу к 12»."),
                                reply_markup=K.deadline_picker("draft", did, admin_deadline=None, tz=tz, allow_clear=True))
        return
    if a == "hard":
        async with db.session() as s:
            draft = await T.get_draft(s, me, did)
            draft.deadline_is_hard = not draft.deadline_is_hard
            hard = draft.deadline_is_hard
        await cb.answer(_("Срок предельный: сотрудник не сможет поставить позже без согласования") if hard
                        else _("Срок желаемый: сотрудник может выбрать любой"), show_alert=True)
        await show_hub(cb.message, db, me, did, edit=cb)
        return
    prompts = {
        "title": ("draft_title", _("✏️ Введите название задачи:")),
        "desc": ("draft_desc", _("📝 Введите новое описание (заменит текущее):")),
        "crit": ("draft_crit", _("✅ Опишите критерии приёмки / чек-лист (каждый пункт с новой строки).\n«-» — очистить.")),
        "loc": ("draft_loc", _("📍 Укажите место выполнения. «-» — очистить.")),
    }
    if a in prompts:
        purpose, prompt = prompts[a]
        await cb.answer()
        await ask_input(cb.message, state, purpose, prompt, K.cancel_kb(), id=did)
        return
    if a == "more":
        await cb.answer()
        await start_collect(cb.message, state, did, first=False)
        await cb.message.answer(_(COLLECT_HINT), reply_markup=K.collect_kb())
        return
    if a == "drop":
        async with db.session() as s:
            await T.delete_draft(s, me, did)
        await state.clear()
        await cb.answer(_("Черновик удалён"))
        await safe_edit(cb, _("🗑 Черновик удалён."))
        return
    if a == "send":
        async with db.session() as s:
            task = await T.send_task(s, me, did)
            code, title, who = task_code(task.id), task.title, task.assignee.name
        await cb.answer(_("Задача отправлена"))
        await safe_edit(cb, _("🚀 Задача <b>{0} · {1}</b> отправлена: {2}.\nВы получите уведомление, когда сотрудник примет её.", code, h(title), h(who)), K.open_task_kb(task.id))
        return
    await cb.answer()


@on_input("draft_title")
async def in_title(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    async with db.session() as s:
        (await T.get_draft(s, me, data["id"])).title = text[:256]
    await state.clear()
    await show_hub(message, db, me, data["id"])


@on_input("draft_desc")
async def in_desc(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    async with db.session() as s:
        (await T.get_draft(s, me, data["id"])).description = text
    await state.clear()
    await show_hub(message, db, me, data["id"])


@on_input("draft_crit")
async def in_crit(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    async with db.session() as s:
        (await T.get_draft(s, me, data["id"])).criteria = None if text.strip() == "-" else text
    await state.clear()
    await show_hub(message, db, me, data["id"])


@on_input("draft_loc")
async def in_loc(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    async with db.session() as s:
        (await T.get_draft(s, me, data["id"])).location = None if text.strip() == "-" else text[:256]
    await state.clear()
    await show_hub(message, db, me, data["id"])

