"""Карточки и списки задач, действия сотрудника и проверяющего."""
from __future__ import annotations

import logging
import re
from typing import Any

from aiogram import F, Router
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bolta.bot.base import Flow, ask_input, on_collect_done, on_input, safe_edit
from bolta.bot.handlers.deadline import show_picker
from bolta.bot.sender import send_media
from bolta.db.base import Database
from bolta.db.models import User
from bolta.domain import permissions as P
from bolta.domain.statuses import TaskStatus, task_code
from bolta.domain.timeutil import fmt_dt
from bolta.i18n import _, variants
from bolta.services import queries as Q
from bolta.services import tasks as T
from bolta.services import users as U
from bolta.services.notify import media_item
from bolta.services.settings import get_setting
from bolta.ui import keyboards as K
from bolta.ui.callbacks import ListCb, TaskCb
from bolta.ui.render import h, history_text, task_card, task_line

log = logging.getLogger(__name__)
router = Router(name="tasks")

MENU_SCOPES = {
    K.BTN_ALL: "all",
    K.BTN_ACTIVE: "active",
    K.BTN_OVERDUE: "overdue",
    K.BTN_REVIEW: "review",
    K.BTN_MY: "my",
    K.BTN_MY_ACTIVE: "my_active",
    K.BTN_MY_ACTION: "my_action",
    K.BTN_MY_REWORK: "my_rework",
    K.BTN_MY_DONE: "my_done",
}
ADMIN_EXTRA_SCOPES = [("📨 Ждут принятия", "pending"), ("✋ Отклонённые", "rejected"), ("✅ Выполненные", "done")]


# --- карточка ------------------------------------------------------------------------


async def render_card(db: Database, me: User, task_id: int) -> tuple[str, Any]:
    async with db.session() as s:
        task = await T.get_task(s, task_id)
        P.require(P.can_view_task(me, task), _("Задача вам недоступна."))
        tz = await T.tz_for(s, me)
        att, com = await T.counts(s, task.id)
        policy = await get_setting(s, "review_policy")
        text = task_card(task, tz, attachments=att, comments=com)
        markup = K.task_actions(task, me, review_policy=policy, has_attachments=att > 0)
    return text, markup


async def send_card(message: Message, db: Database, me: User, task_id: int) -> None:
    text, markup = await render_card(db, me, task_id)
    await message.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.callback_query(TaskCb.filter(F.a == "open"))
async def open_task(cb: CallbackQuery, callback_data: TaskCb, db: Database, me: User, state: FSMContext) -> None:
    text, markup = await render_card(db, me, callback_data.id)
    await cb.answer()
    # Карточку в уведомлении с медиа не редактируем — шлём новую
    if cb.message.text and cb.message.text.startswith(task_code(callback_data.id)):
        await safe_edit(cb, text, markup)
    else:
        await cb.message.answer(text, reply_markup=markup, disable_web_page_preview=True)


@router.message(StateFilter(None), F.text.regexp(r"^(?:BOL-)?0*(\d{1,9})$", flags=re.I).as_("m"))
async def open_by_number(message: Message, m, db: Database, me: User, state: FSMContext) -> None:
    """Номер задачи сообщением: «123» или «BOL-000123»."""
    await send_card(message, db, me, int(m.group(1)))


@router.callback_query(TaskCb.filter(F.a == "history"))
async def history(cb: CallbackQuery, callback_data: TaskCb, db: Database, me: User) -> None:
    async with db.session() as s:
        task = await T.get_task(s, callback_data.id)
        P.require(P.can_view_task(me, task))
        tz = await T.tz_for(s, me)
        events = await T.task_events(s, task.id)
        subs = await T.submissions(s, task.id)
        text = history_text(task, events, tz)
        if subs:
            text += _("\n\n<b>Версии результата:</b>")
            labels = {"accepted": _("принята"), "returned": _("возвращена"), "materials_requested": _("запрошены материалы")}
            for sb in subs:
                text += (_("\n• v{0} от {1} — {2}", sb.version, fmt_dt(sb.submitted_at, tz), labels.get(sb.decision, _('на проверке'))))
                if sb.decision_note:
                    text += f": «{h(sb.decision_note[:150])}»"
    await cb.answer()
    await cb.message.answer(text[:4000], reply_markup=K.open_task_kb(callback_data.id, _("⬅️ К задаче")))


@router.callback_query(TaskCb.filter(F.a == "files"))
async def files(cb: CallbackQuery, callback_data: TaskCb, db: Database, me: User) -> None:
    async with db.session() as s:
        task = await T.get_task(s, callback_data.id)
        P.require(P.can_view_task(me, task))
        atts = await T.task_attachments(s, task.id)
        groups: dict[str, list] = {"task": [], "comments": []}
        subs: dict[int, list] = {}
        for a in atts:
            if a.submission_id:
                subs.setdefault(a.submission_id, []).append(a)
            elif a.comment_id:
                groups["comments"].append(a)
            else:
                groups["task"].append(a)
        versions = {sb.id: sb.version for sb in await T.submissions(s, task.id)}
    await cb.answer()
    bot, chat = cb.bot, cb.message.chat.id
    if groups["task"]:
        await cb.message.answer(_("📎 <b>Материалы задачи</b>"))
        await send_media(bot, chat, [media_item(a) for a in groups["task"]])
    for sid, items in sorted(subs.items(), key=lambda kv: versions.get(kv[0], 0)):
        await cb.message.answer(_("📤 <b>Результат, версия {0}</b>", versions.get(sid, '?')))
        await send_media(bot, chat, [media_item(a) for a in items])
    if groups["comments"]:
        await cb.message.answer(_("💬 <b>Вложения из комментариев и отчётов</b>"))
        await send_media(bot, chat, [media_item(a) for a in groups["comments"]])
    await cb.message.answer("—", reply_markup=K.open_task_kb(callback_data.id, _("⬅️ К задаче")))


# --- списки --------------------------------------------------------------------------


async def show_list(target: Message | CallbackQuery, db: Database, me: User, scope: str, page: int = 0, x: str = "") -> None:
    async with db.session() as s:
        items, total = await Q.page(s, scope, me, page, K.PAGE_SIZE, x)
        tz = await T.tz_for(s, me)
        title = _(Q.SCOPE_TITLES[scope]) if scope in Q.SCOPE_TITLES else _("Задачи")
        if scope == "user":
            u = await s.get(User, int(x))
            title = _("Задачи: {0}", u.name) if u else title
    text = f"<b>{title}</b> — {total}"
    if not total:
        text += _("\n\nЗадач нет.")
    elif total > K.PAGE_SIZE:
        text += _("\nСтраница {0} из {1}", page + 1, (total - 1) // K.PAGE_SIZE + 1)
    markup = K.task_list_kb([(t.id, task_line(t, tz)) for t in items], scope, page, total, x)
    if P.is_admin(me) and not scope.startswith("my") and scope != "user":
        b = InlineKeyboardBuilder.from_markup(markup)
        b.row(*[
            InlineKeyboardButton(text=_(label), callback_data=ListCb(scope=sc).pack())
            for label, sc in ADMIN_EXTRA_SCOPES if sc != scope
        ])
        markup = b.as_markup()
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, markup)
    else:
        await target.answer(text, reply_markup=markup)


MENU_BY_TEXT = {v: scope for btn, scope in MENU_SCOPES.items() for v in variants(btn)}


@router.message(F.text.in_(MENU_BY_TEXT.keys()))
async def menu_list(message: Message, db: Database, me: User, state: FSMContext) -> None:
    await state.clear()
    await show_list(message, db, me, MENU_BY_TEXT[message.text])


@router.callback_query(ListCb.filter())
async def list_page(cb: CallbackQuery, callback_data: ListCb, db: Database, me: User) -> None:
    await cb.answer()
    await show_list(cb, db, me, callback_data.scope, callback_data.page, callback_data.x)


# --- действия сотрудника ----------------------------------------------------------------


@router.callback_query(TaskCb.filter(F.a == "accept"))
async def accept(cb: CallbackQuery, callback_data: TaskCb, state: FSMContext, db: Database, me: User) -> None:
    async with db.session() as s:
        task = await T.get_task(s, callback_data.id)
        P.require(P.is_assignee(me, task), _("Принять задачу может только назначенный исполнитель."))
        if task.status != TaskStatus.PENDING_ACCEPTANCE:
            raise T.TaskError(_("Задача уже принята или изменена."))
    await cb.answer()
    await show_picker(cb.message, db, me, "accept", callback_data.id, state)


@router.callback_query(TaskCb.filter(F.a == "reject"))
async def reject(cb: CallbackQuery, callback_data: TaskCb, state: FSMContext, db: Database, me: User) -> None:
    async with db.session() as s:
        task = await T.get_task(s, callback_data.id)
        P.require(P.is_assignee(me, task))
    await cb.answer()
    await ask_input(cb.message, state, "reject_reason", _("✋ Напишите причину, по которой вы отклоняете задачу:"),
                    K.cancel_kb(), id=callback_data.id)


@on_input("reject_reason")
async def in_reject(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    async with db.session() as s:
        await T.reject_task(s, me, data["id"], text)
    await state.clear()
    await message.answer(_("Задача отклонена. Постановщик получил вашу причину."))


@router.callback_query(TaskCb.filter(F.a == "progress"))
async def progress(cb: CallbackQuery, callback_data: TaskCb, db: Database, me: User) -> None:
    async with db.session() as s:
        await T.mark_progress(s, me, callback_data.id)
    b = InlineKeyboardBuilder()
    b.button(text=_("📝 Добавить отчёт (фото/видео/текст)"), callback_data=TaskCb(a="report", id=callback_data.id))
    await cb.answer(_("Отмечено: работа продолжается"))
    await cb.message.answer(_("👍 Постановщик уведомлён. Можно приложить промежуточный отчёт:"), reply_markup=b.as_markup())


@router.callback_query(TaskCb.filter(F.a == "extend"))
async def extend(cb: CallbackQuery, callback_data: TaskCb, state: FSMContext, db: Database, me: User) -> None:
    await cb.answer()
    await show_picker(cb.message, db, me, "ext", callback_data.id, state)


@router.callback_query(TaskCb.filter(F.a == "adl"))
async def admin_deadline(cb: CallbackQuery, callback_data: TaskCb, state: FSMContext, db: Database, me: User) -> None:
    await cb.answer()
    await show_picker(cb.message, db, me, "admin", callback_data.id, state)


COLLECT_PROMPTS = {
    "comment": "💬 Напишите комментарий. Можно приложить фото, видео, голосовое или файл. Затем «Готово».",
    "report": "📝 Отправьте промежуточный отчёт: фото, видео, кружки, голосовые, текст. Затем «Готово».",
    "question": "❓ Напишите вопрос постановщику (текст или голосовое). Затем «Готово».",
    "answer": "✍️ Напишите ответ (текст, голосовое, фото…). Затем «Отправить».",
}


async def start_collect(cb: CallbackQuery, state: FSMContext, purpose: str, task_id: int, prompt: str,
                        done_text: str = _("✅ Готово"), **extra: Any) -> None:
    await state.set_state(Flow.collect)
    await state.set_data({"purpose": purpose, "id": task_id, "items": {"text": "", "attachments": []}, **extra})
    await cb.message.answer(prompt, reply_markup=K.collect_kb(done_text))


@router.callback_query(TaskCb.filter(F.a.in_({"comment", "report", "ask", "answer"})))
async def comment_start(cb: CallbackQuery, callback_data: TaskCb, state: FSMContext, db: Database, me: User) -> None:
    a = "question" if callback_data.a == "ask" else callback_data.a
    async with db.session() as s:
        task = await T.get_task(s, callback_data.id)
        P.require(P.can_view_task(me, task))
        if task.status in (TaskStatus.DONE, TaskStatus.CANCELLED):
            raise T.TaskError(_("Задача закрыта."))
    await cb.answer()
    extra = {"to": int(callback_data.x)} if a == "answer" and callback_data.x else {}
    await start_collect(cb, state, a, callback_data.id, _(COLLECT_PROMPTS[a]),
                        _("📨 Отправить") if a in ("answer", "question") else _("✅ Готово"), **extra)


async def _finish_comment(cb: CallbackQuery, state: FSMContext, db: Database, me: User, data: dict, kind: str) -> None:
    content = T.Content.from_dict(data.get("items"))
    if content.empty:
        await cb.answer(_("Сначала отправьте текст или материалы."), show_alert=True)
        return
    async with db.session() as s:
        await T.add_comment(s, me, data["id"], content, kind=kind, to_user_id=data.get("to"))
    await state.clear()
    await cb.answer(_("Отправлено"))
    await cb.message.answer(_("✅ Отправлено."), reply_markup=K.open_task_kb(data["id"], _("⬅️ К задаче")))


@on_collect_done("comment")
async def comment_done(cb, state, db, me, data):
    await _finish_comment(cb, state, db, me, data, "comment")


@on_collect_done("report")
async def report_done(cb, state, db, me, data):
    await _finish_comment(cb, state, db, me, data, "progress")


@on_collect_done("question")
async def question_done(cb, state, db, me, data):
    await _finish_comment(cb, state, db, me, data, "question")


@on_collect_done("answer")
async def answer_done(cb, state, db, me, data):
    await _finish_comment(cb, state, db, me, data, "answer")


@router.callback_query(TaskCb.filter(F.a == "submit"))
async def submit_start(cb: CallbackQuery, callback_data: TaskCb, state: FSMContext, db: Database, me: User) -> None:
    async with db.session() as s:
        task = await T.get_task(s, callback_data.id)
        P.require(P.is_assignee(me, task), _("Отправить на проверку может ответственный исполнитель."))
        if task.status not in (TaskStatus.IN_PROGRESS, TaskStatus.REWORK):
            raise T.TaskError(_("Сейчас задачу нельзя отправить на проверку."))
        need_media = await T.media_required(s, task)
        crit = task.criteria
    prompt = _("📤 <b>Отправка на проверку</b>\n")
    prompt += (_("Для этой категории нужно минимум одно фото или видео результата. ") if need_media
               else _("Опишите результат текстом или голосом. Фото, видео и файлы — по желанию. "))
    prompt += _("Можно несколько сообщений, альбомов и файлов.\n")
    if crit:
        prompt += _("\n✅ Критерии приёмки: {0}\n", h(crit))
    prompt += _("\nКогда всё загружено, нажмите «Подтвердить отправку на проверку».")
    await cb.answer()
    await start_collect(cb, state, "submit", callback_data.id, prompt, _("📤 Подтвердить отправку на проверку"))


@on_collect_done("submit")
async def submit_done(cb: CallbackQuery, state: FSMContext, db: Database, me: User, data: dict) -> None:
    content = T.Content.from_dict(data.get("items"))
    async with db.session() as s:
        sub = await T.submit(s, me, data["id"], content)  # проверка обязательности медиа — внутри
        version = sub.version
    await state.clear()
    await cb.answer(_("Отправлено на проверку"))
    await cb.message.answer(_("📤 Результат (версия {0}) отправлен на проверку. Ожидайте решения постановщика.", version),
                            reply_markup=K.open_task_kb(data["id"], _("⬅️ К задаче")))


# --- действия проверяющего / постановщика ----------------------------------------------


@router.callback_query(TaskCb.filter(F.a == "approve"))
async def approve(cb: CallbackQuery, callback_data: TaskCb, db: Database, me: User) -> None:
    async with db.session() as s:
        task = await T.approve_work(s, me, callback_data.id)
        code, title = task_code(task.id), task.title
        got_sticker = me.id in {u.id for u in await T.members(s, task)}  # участникам стикер придёт из очереди
    await cb.answer(_("Работа принята"))
    await cb.message.answer(_("✅ <b>{0} · {1}</b> — работа принята, задача выполнена.", code, h(title)))
    if not got_sticker:
        try:
            await send_media(cb.bot, cb.message.chat.id, [T.DONE_STICKER])
        except Exception:  # noqa: BLE001 — стикер не важнее самой приёмки
            log.warning("done sticker failed", exc_info=True)


@router.callback_query(TaskCb.filter(F.a.in_({"return", "more", "cancel"})))
async def ask_note(cb: CallbackQuery, callback_data: TaskCb, state: FSMContext, db: Database, me: User) -> None:
    async with db.session() as s:
        task = await T.get_task(s, callback_data.id)
        policy = await get_setting(s, "review_policy")
        if callback_data.a == "cancel":
            P.require(P.can_manage_task(me, task), _("Отменить задачу может постановщик."))
        else:
            P.require(P.can_review_task(me, task, policy), _("Вы не можете проверять эту задачу."))
            if task.status != TaskStatus.REVIEW:
                raise T.TaskError(_("Задача уже не на проверке."))
    prompts = {
        "return": ("return_note", _("↩️ Напишите замечания — что нужно исправить:")),
        "more": ("more_note", _("📎 Какие материалы нужно дослать?")),
        "cancel": ("cancel_reason", _("🚫 Укажите причину отмены задачи:")),
    }
    purpose, prompt = prompts[callback_data.a]
    await cb.answer()
    await ask_input(cb.message, state, purpose, prompt, K.cancel_kb(), id=callback_data.id)


@on_input("return_note")
async def in_return(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    async with db.session() as s:
        await T.return_work(s, me, data["id"], text)
    await state.clear()
    await message.answer(_("↩️ Задача возвращена на доработку, исполнитель уведомлён."), reply_markup=K.open_task_kb(data["id"]))


@on_input("more_note")
async def in_more(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    async with db.session() as s:
        await T.return_work(s, me, data["id"], text, materials_only=True)
    await state.clear()
    await message.answer(_("📎 Запрос материалов отправлен исполнителю."), reply_markup=K.open_task_kb(data["id"]))


@on_input("cancel_reason")
async def in_cancel(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    async with db.session() as s:
        await T.cancel_task(s, me, data["id"], text)
    await state.clear()
    await message.answer(_("🚫 Задача отменена, участники уведомлены."))


@router.callback_query(TaskCb.filter(F.a == "reassign"))
async def reassign(cb: CallbackQuery, callback_data: TaskCb, db: Database, me: User) -> None:
    async with db.session() as s:
        task = await T.get_task(s, callback_data.id)
        P.require(P.can_manage_task(me, task), _("Переназначать может постановщик задачи."))
        users = await U.active_users(s, exclude={task.assignee_id} if task.assignee_id else None,
                                     assignable_by=me)
    await cb.answer()
    await cb.message.answer(_("🔁 Кому переназначить задачу?"),
                            reply_markup=K.user_pick_kb(users, "reassign_to", callback_data.id, cb_cls=TaskCb))


@router.callback_query(TaskCb.filter(F.a == "reassign_to"))
async def reassign_to(cb: CallbackQuery, callback_data: TaskCb, db: Database, me: User) -> None:
    async with db.session() as s:
        task = await T.reassign(s, me, callback_data.id, int(callback_data.x))
        who = task.assignee.name
    await cb.answer(_("Переназначено"))
    await safe_edit(cb, _("🔁 Задача переназначена: {0}.", h(who)), K.open_task_kb(callback_data.id))


@router.callback_query(TaskCb.filter(F.a.in_({"dr_ok", "dr_no"})))
async def deadline_decision(cb: CallbackQuery, callback_data: TaskCb, db: Database, me: User) -> None:
    approve_ = callback_data.a == "dr_ok"
    async with db.session() as s:
        task, req = await T.decide_deadline_request(s, me, callback_data.id, int(callback_data.x), approve_)
        tz = await T.tz_for(s, me)
        text = (_("{0}: срок {1} по задаче {2}.", _('✅ Согласовано') if approve_ else _('❌ Отклонено'), fmt_dt(req.proposed, tz, True), task_code(task.id)))
    await cb.answer(_("Готово"))
    await safe_edit(cb, text, K.open_task_kb(callback_data.id))
