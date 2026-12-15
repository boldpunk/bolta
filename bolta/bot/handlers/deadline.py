"""Выбор срока: быстрые варианты, календарь, ручной ввод. Контексты:
accept — сотрудник принимает задачу; ext — запрос переноса; draft — желаемый срок в черновике;
admin — постановщик меняет срок."""
from __future__ import annotations

import logging
from datetime import UTC, date, datetime, time, timedelta

from aiogram import Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from bolta.bot.base import Flow, ask_input, on_input, safe_edit
from bolta.bot.handlers.drafts import show_hub
from bolta.db.base import Database
from bolta.db.models import User
from bolta.domain import permissions as P
from bolta.domain.dateparse import parse_deadline
from bolta.domain.statuses import TaskStatus, task_code
from bolta.domain.timeutil import fmt_dt, local_combine, to_local, utcnow
from bolta.i18n import _
from bolta.services import ai as AI
from bolta.services import tasks as T
from bolta.ui import keyboards as K
from bolta.ui.callbacks import DlCb
from bolta.ui.render import h

log = logging.getLogger(__name__)
router = Router(name="deadline")
VOICE_HINT = "\n\n✍️ Или просто напишите / надиктуйте голосом: «через 3 дня», «завтра в 15:00», «ertaga soat 18»."

TITLES = {
    "accept": "🗓 Укажите срок выполнения",
    "ext": "🗓 Выберите новый предлагаемый срок",
    "draft": "🗓 Желаемый срок",
    "admin": "🗓 Новый срок задачи",
}


async def _check_access(db: Database, me: User, ctx: str, target: int):
    """Права проверяются при каждом шаге, окончательно — в сервисе."""
    async with db.session() as s:
        tz = await T.tz_for(s, me)
        if ctx == "draft":
            await T.get_draft(s, me, target)
            return tz, None
        task = await T.get_task(s, target)
        if ctx in ("accept", "ext"):
            P.require(P.is_assignee(me, task))
        else:
            P.require(P.can_manage_task(me, task))
        return tz, task


async def show_picker(target: Message | CallbackQuery, db: Database, me: User, ctx: str, task_id: int,
                      state: FSMContext | None = None) -> None:
    tz, task = await _check_access(db, me, ctx, task_id)
    if state is not None:  # срок можно сразу написать или надиктовать, не нажимая «Ввести вручную»
        await state.set_state(Flow.input)
        await state.set_data({"purpose": "dl_manual", "ctx": ctx, "id": task_id})
    admin_dl = task.desired_deadline if task is not None and ctx == "accept" else None
    text = _(TITLES[ctx])
    if task is not None:
        text += f"\n<b>{task_code(task.id)} · {h(task.title)}</b>"
        if task.desired_deadline and ctx == "accept":
            kind = _("Предельный срок") if task.deadline_is_hard else _("Желаемый срок постановщика")
            text += f"\n{kind}: {fmt_dt(task.desired_deadline, tz, True)}"
        if task.deadline and ctx in ("ext", "admin"):
            text += _("\nТекущий срок: {0}", fmt_dt(task.deadline, tz, True))
    if state is not None:
        text += _(VOICE_HINT)
    markup = K.deadline_picker(ctx, task_id, admin_deadline=admin_dl, tz=tz, allow_clear=ctx == "draft")
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, markup)
    else:
        await target.answer(text, reply_markup=markup)


def quick_value(key: str, tz, now: datetime) -> datetime | None:
    today = to_local(now, tz).date()
    six = time(18, 0)
    match key:
        case "today":
            return local_combine(today, six, tz)
        case "tomorrow":
            return local_combine(today + timedelta(days=1), six, tz)
        case "d2":
            return local_combine(today + timedelta(days=2), six, tz)
        case "week":
            return local_combine(today + timedelta(days=7), six, tz)
    return None


async def propose(target: Message | CallbackQuery, state: FSMContext, db: Database, me: User, ctx: str,
                  task_id: int, value: datetime, *, time_given: bool = True) -> None:
    """Показать выбранный срок и попросить подтверждения (для черновика — сразу сохранить)."""
    tz, task = await _check_access(db, me, ctx, task_id)
    msg = target.message if isinstance(target, CallbackQuery) else target
    if value <= utcnow():
        await msg.answer(_("⚠️ Этот момент уже прошёл. Выберите срок в будущем."))
        return
    if ctx == "draft":
        async with db.session() as s:
            draft = await T.get_draft(s, me, task_id)
            draft.desired_deadline = value
        await state.clear()
        await show_hub(msg, db, me, task_id, edit=target if isinstance(target, CallbackQuery) else None)
        return
    await state.clear()
    warn = ""
    if not time_given:
        warn = _("\n<i>Время не указано — по умолчанию 18:00. Можно выбрать другое.</i>")
    if ctx == "accept" and task.deadline_is_hard and task.desired_deadline and value > task.desired_deadline:
        warn += (_("\n⚠️ Срок позже предельного (") + fmt_dt(task.desired_deadline, tz) +
                 _("). Задача уйдёт постановщику на согласование."))
    text = _("Срок: <b>{0}</b>{1}\n\nПодтвердить?", fmt_dt(value, tz, with_weekday=True), warn)
    markup = K.deadline_confirm_kb(ctx, task_id, value)
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, markup)
    else:
        await target.answer(text, reply_markup=markup)


@router.callback_query(DlCb.filter())
async def on_dl(cb: CallbackQuery, callback_data: DlCb, state: FSMContext, db: Database, me: User) -> None:
    ctx, tid, a, x = callback_data.ctx, callback_data.id, callback_data.a, callback_data.x
    tz, task = await _check_access(db, me, ctx, tid)
    now = utcnow()
    if a == "noop":
        await cb.answer()
        return
    if a == "quick":
        value = task.desired_deadline if x == "admin" and task else quick_value(x, tz, now)
        await cb.answer()
        if value:
            await propose(cb, state, db, me, ctx, tid, value)
        return
    if a == "cal":
        today = to_local(now, tz).date()
        y, m = (int(x[:4]), int(x[4:6])) if x else (today.year, today.month)
        await cb.answer()
        await safe_edit(cb, _("📅 Выберите дату:"), K.calendar_kb(ctx, tid, y, m, today))
        return
    if a == "day":
        d = date(int(x[:4]), int(x[4:6]), int(x[6:8]))
        await cb.answer()
        await safe_edit(cb, _("🕒 Время на {0:%d.%m.%Y}:", d), K.time_kb(ctx, tid, x))
        return
    if a == "time":
        d = date(int(x[:4]), int(x[4:6]), int(x[6:8]))
        t = time(int(x[8:10]), int(x[10:12]))
        await cb.answer()
        await propose(cb, state, db, me, ctx, tid, local_combine(d, t, tz))
        return
    if a == "mtime":
        await cb.answer()
        await ask_input(cb.message, state, "dl_time", _("Введите время в формате ЧЧ:ММ, например 15:30:"), K.cancel_kb(),
                        ctx=ctx, id=tid, day=x)
        return
    if a == "manual":
        await cb.answer()
        await ask_input(cb.message, state, "dl_manual",
                        _("Напишите срок или надиктуйте голосом, например:\n• <code>25.12 18:00</code>\n"
                        "• <code>завтра до 6 вечера</code>\n• <code>в пятницу 10:00</code>\n• <code>через 3 дня</code>\n"
                        "• <code>ertaga soat 18</code> / <code>2 kun</code>"),
                        K.cancel_kb(), ctx=ctx, id=tid)
        return
    if a == "back":
        await cb.answer()
        await state.clear()
        await show_picker(cb, db, me, ctx, tid, state)
        return
    if a == "cancel":
        await cb.answer(_("Отменено"))
        await state.clear()
        try:
            await cb.message.delete()
        except Exception:  # noqa: BLE001
            pass
        return
    if a == "clear" and ctx == "draft":
        async with db.session() as s:
            draft = await T.get_draft(s, me, tid)
            draft.desired_deadline = None
            draft.deadline_is_hard = False
        await cb.answer()
        await show_hub(cb.message, db, me, tid, edit=cb)
        return
    if a == "ok":
        value = datetime.strptime(x, "%Y%m%d%H%M").replace(tzinfo=UTC)
        await finalize(cb, state, db, me, ctx, tid, value)
        return
    await cb.answer()


async def finalize(cb: CallbackQuery, state: FSMContext, db: Database, me: User, ctx: str, tid: int,
                   value: datetime) -> None:
    if ctx == "accept":
        async with db.session() as s:
            task = await T.accept_with_deadline(s, me, tid, value)
            status = task.status
        await cb.answer(_("Готово"))
        if status == TaskStatus.DEADLINE_APPROVAL:
            await safe_edit(cb, _("⏳ Срок отправлен постановщику на согласование. Вы получите ответ в этом чате."))
        else:
            await safe_edit(cb, _("✅ Задача принята в работу. Напомню о сроке заранее."))
        from bolta.bot.handlers.tasks import send_card

        await send_card(cb.message, db, me, tid)
    elif ctx == "ext":
        await cb.answer()
        await ask_input(cb.message, state, "ext_reason", _("Укажите причину переноса срока:"), K.cancel_kb(),
                        id=tid, stamp=value.strftime("%Y%m%d%H%M"))
    elif ctx == "admin":
        async with db.session() as s:
            await T.admin_set_deadline(s, me, tid, value)
        await cb.answer(_("Срок изменён"))
        await safe_edit(cb, _("🗓 Срок изменён, исполнитель уведомлён."), K.open_task_kb(tid))


async def understand_deadline(db: Database, text: str, tz) -> tuple[datetime | None, bool]:
    """Срок из текста или расшифровки голоса: сначала ИИ (понимает живую речь, русский и узбекский),
    при недоступности ИИ — локальный разбор. Результат всегда показывается на подтверждение."""
    from bolta.bot.handlers.assistant import ai_enabled

    if await ai_enabled(db):
        try:
            value, given = await AI.parse_deadline_ai(text, tz)
            if value:
                return value, given
        except Exception:  # noqa: BLE001 — ИИ недоступен: локальный разбор ниже
            log.warning("AI deadline parse failed", exc_info=True)
    parsed = parse_deadline(text, tz)
    if parsed:
        return parsed.value, parsed.time_was_given
    return None, False


@on_input("dl_manual")
async def in_manual(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    async with db.session() as s:
        tz = await T.tz_for(s, me)
    value, given = await understand_deadline(db, text, tz)
    if value is None:
        await message.answer(_("Не удалось распознать срок. Напишите или скажите иначе, например: "
                             "<code>через 3 дня</code>, <code>25.12 18:00</code>, <code>завтра в 15:00</code>."),
                             reply_markup=K.cancel_kb())
        return
    await propose(message, state, db, me, data["ctx"], data["id"], value, time_given=given)


@on_input("dl_time")
async def in_time(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    async with db.session() as s:
        tz = await T.tz_for(s, me)
    try:
        hh, mm = text.strip().replace(".", ":").replace(" ", ":").split(":")[:2]
        t = time(int(hh), int(mm))
    except (ValueError, TypeError):
        await message.answer(_("Формат времени: ЧЧ:ММ, например 15:30"), reply_markup=K.cancel_kb())
        return
    d = data["day"]
    value = local_combine(date(int(d[:4]), int(d[4:6]), int(d[6:8])), t, tz)
    await propose(message, state, db, me, data["ctx"], data["id"], value)


@on_input("ext_reason")
async def in_ext_reason(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    value = datetime.strptime(data["stamp"], "%Y%m%d%H%M").replace(tzinfo=UTC)
    async with db.session() as s:
        await T.request_extension(s, me, data["id"], value, text)
    await state.clear()
    await message.answer(_("📨 Запрос на перенос срока отправлен постановщику. До согласования действует прежний срок."),
                         reply_markup=K.open_task_kb(data["id"]))

