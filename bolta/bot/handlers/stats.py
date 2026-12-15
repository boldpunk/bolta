"""Аналитика и экспорт."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bolta.bot.base import safe_edit
from bolta.db.base import Database
from bolta.db.models import User
from bolta.domain import permissions as P
from bolta.domain.statuses import PRIORITY_LABELS, Priority
from bolta.domain.timeutil import to_local, utcnow
from bolta.i18n import _, variants
from bolta.services import stats as S
from bolta.services import tasks as T
from bolta.services.settings import get_setting
from bolta.ui import keyboards as K
from bolta.ui.callbacks import StatCb
from bolta.ui.render import h

router = Router(name="stats")

PERIODS = [("7", "7 дней"), ("30", "30 дней"), ("90", "90 дней"), ("all", "Всё время")]


def _period_label(p: str) -> str:
    return _(dict(PERIODS)[p]) if p in dict(PERIODS) else p


async def _filters(db: Database, x: str) -> tuple[str | None, str | None, str]:
    """x: «c<индекс категории>» или «p<приоритет>»."""
    category = priority = None
    label = ""
    if x.startswith("c"):
        async with db.session() as s:
            cats = await get_setting(s, "categories")
        idx = int(x[1:])
        if idx < len(cats):
            category = cats[idx]
            label = _(" · категория «{0}»", category)
    elif x.startswith("p"):
        priority = x[1:]
        label = _(" · приоритет {0}", _(PRIORITY_LABELS[Priority(priority)]))
    return category, priority, label


async def dashboard(db: Database, me: User, period: str, x: str = "") -> tuple[str, object]:
    category, priority, flabel = await _filters(db, x)
    async with db.session() as s:
        tasks, subs = await S.load(s, me, S.period_start(period), category=category, priority=priority)
    m = S.compute(tasks, subs)
    text = S.dashboard_text(m, _("📊 Аналитика за {0}{1}", _period_label(period).lower(), h(flabel)))
    b = InlineKeyboardBuilder()
    for p, label in PERIODS:
        b.button(text=("• " if p == period else "") + _(label), callback_data=StatCb(a="dash", period=p, x=x))
    b.button(text=_("👥 По сотрудникам"), callback_data=StatCb(a="emp", period=period, x=x))
    b.button(text=_("🔎 Фильтр"), callback_data=StatCb(a="filter", period=period))
    b.button(text="📄 CSV", callback_data=StatCb(a="csv", period=period, x=x))
    b.button(text="📗 Excel", callback_data=StatCb(a="xlsx", period=period, x=x))
    b.adjust(4, 2, 2)
    return text, b.as_markup()


@router.message(F.text.in_(variants(K.BTN_STATS)))
async def stats_menu(message: Message, db: Database, me: User, state: FSMContext) -> None:
    P.require(P.can_view_stats(me), _("Аналитика доступна только супер-админам."))
    await state.clear()
    text, markup = await dashboard(db, me, "30")
    await message.answer(text, reply_markup=markup)


@router.message(F.text.in_(variants(K.BTN_MY_STATS)))
async def my_stats(message: Message, db: Database, me: User, state: FSMContext) -> None:
    await state.clear()
    async with db.session() as s:
        month, msubs = await S.load(s, me, S.period_start("30"), assignee_id=me.id)
        total, tsubs = await S.load(s, me, None, assignee_id=me.id)
    text = (_("<b>📈 Моя статистика</b>\n\n<b>За 30 дней</b>\n") + S.employee_text(S.compute(month, msubs), "")
            + _("\n\n<b>За всё время</b>\n") + S.employee_text(S.compute(total, tsubs), ""))
    await message.answer(text)


@router.callback_query(StatCb.filter())
async def on_stat(cb: CallbackQuery, callback_data: StatCb, db: Database, me: User) -> None:
    P.require(P.can_view_stats(me), _("Аналитика доступна только супер-админам."))
    a, period, x = callback_data.a, callback_data.period, callback_data.x
    if a == "dash":
        text, markup = await dashboard(db, me, period, x)
        await cb.answer()
        await safe_edit(cb, text, markup)
        return
    if a == "filter":
        async with db.session() as s:
            cats = await get_setting(s, "categories")
        b = InlineKeyboardBuilder()
        b.button(text=_("Без фильтра"), callback_data=StatCb(a="dash", period=period))
        for i, c in enumerate(cats):
            b.button(text=f"🏷 {c}", callback_data=StatCb(a="dash", period=period, x=f"c{i}"))
        for p in Priority:
            b.button(text=_(PRIORITY_LABELS[p]), callback_data=StatCb(a="dash", period=period, x=f"p{p.value}"))
        b.adjust(1, 2)
        await cb.answer()
        await safe_edit(cb, _("Фильтр аналитики:"), b.as_markup())
        return
    category, priority, flabel = await _filters(db, x)
    async with db.session() as s:
        tasks, subs = await S.load(s, me, S.period_start(period), category=category, priority=priority)
        tz = await T.tz_for(s, me)
    if a == "emp":
        rows = S.by_employee(tasks, subs)
        if not rows:
            text = _("Нет данных за период.")
        else:
            text = (_("<b>👥 По сотрудникам за {0}{1}</b>\n<i>Сравнивайте с учётом категорий и сложности — не только по количеству задач.</i>\n\n", _period_label(period).lower(), h(flabel)))
            text += "\n\n".join(S.employee_text(m, h(u.name)) for u, m in rows)
        b = InlineKeyboardBuilder()
        b.button(text=_("⬅️ Назад"), callback_data=StatCb(a="dash", period=period, x=x))
        await cb.answer()
        await safe_edit(cb, text[:4000], b.as_markup())
        return
    if a in ("csv", "xlsx"):
        stamp = to_local(utcnow(), tz).strftime("%Y%m%d_%H%M")
        if a == "csv":
            data, name = S.export_csv(tasks, subs, tz), f"bolta_tasks_{stamp}.csv"
        else:
            data, name = S.export_xlsx(tasks, subs, tz), f"bolta_tasks_{stamp}.xlsx"
        await cb.answer()
        await cb.message.answer_document(BufferedInputFile(data, filename=name),
                                         caption=_("Задачи за {0}{1}: {2}", _period_label(period).lower(), flabel, len(tasks)))
        return
    await cb.answer()
