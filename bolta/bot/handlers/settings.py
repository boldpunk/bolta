"""Админ-настройки."""
from __future__ import annotations

import re

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select

from bolta.bot.base import ask_input, on_input, safe_edit
from bolta.config import get_config
from bolta.db.base import Database
from bolta.db.models import User
from bolta.domain import permissions as P
from bolta.domain.statuses import Perm, Role, UserStatus
from bolta.domain.timeutil import is_valid_tz
from bolta.i18n import _, variants
from bolta.services.notify import log_event
from bolta.services.settings import REMINDER_LABELS, get_all, get_timezone_name, set_setting
from bolta.ui import keyboards as K
from bolta.ui.callbacks import SetCb, UserCb
from bolta.ui.render import h

router = Router(name="settings")

OVERDUE_CYCLE = [0, 6, 12, 24, 48]
WEEKDAYS_FULL = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
NAG_CYCLE = [0, 2, 4, 8, 24]
TIME_RE = re.compile(r"^([01]?\d|2[0-3])[:.]([0-5]\d)$")


def _require(me: User) -> None:
    P.require(P.has_perm(me, Perm.SETTINGS), _("Нет права менять настройки."))


async def render(db: Database) -> tuple[str, object]:
    async with db.session() as s:
        st = await get_all(s)
        tz = await get_timezone_name(s)
    rem = ", ".join(_(lbl) for k, lbl in REMINDER_LABELS.items() if st["reminders"].get(k)) or _("выключены")
    if get_config().ai_disabled:
        ai_line = _("выключен на сервере (AI_DISABLED)")
    elif st["ai_enabled"]:
        ai_line = _("включён — голосовые, тексты команд и данные для сводок передаются в OpenAI") + (
            _("; выводы в отчётах") if st["ai_summaries"] else "")
    else:
        ai_line = _("выключен")
    q = st.get("quiet_hours")
    quiet = f"{q['start']}–{q['end']}" if q else _("нет")
    text = (
        _("<b>⚙️ Настройки</b>\n\n🌍 Часовой пояс: <b>{0}</b>\n🔔 Напоминания до дедлайна: {1}\n⏰ Повтор при просрочке: {2}\n📣 Сообщать руководителю о просрочке: {3}\n📨 Напоминать о непринятой задаче: {4}\n🌙 Тихие часы: {5}\n🏷 Категории: {6}\n📷 Фото/видео при сдаче обязательно для: {7}\n✅ Принимает результат: {8} (+ админы с правом «Принимать любые задачи»)\n☀️ Ежедневная сводка: {9}\n📅 Недельный отчёт: {10}\n🤖 ИИ (OpenAI): {11}", h(tz), rem, (_('каждые ') + str(st['overdue_repeat_hours']) + _(' ч')) if st['overdue_repeat_hours'] else _('выкл.'), _('да') if st['notify_admin_overdue'] else _('нет'), (_('через ') + str(st['accept_nag_hours']) + _(' ч')) if st['accept_nag_hours'] else _('выкл.'), quiet, h(', '.join(st['categories'])), h(', '.join(st['media_required_categories']) or _('никаких категорий')), _('автор задачи') if st['review_policy'] == 'author' else _('любой менеджер'), st['daily_report_time'] or _('выкл.'), _(WEEKDAYS_FULL[st['weekly_report_day']]) if st['weekly_report_day'] is not None else _('выкл.'), ai_line)
    )
    b = InlineKeyboardBuilder()
    b.button(text=_("🌍 Часовой пояс"), callback_data=SetCb(a="tz"))
    for k, lbl in REMINDER_LABELS.items():
        b.button(text=("✅ " if st["reminders"].get(k) else "▫️ ") + _(lbl), callback_data=SetCb(a="rem", x=k))
    b.button(text=_("⏰ Повтор при просрочке"), callback_data=SetCb(a="overdue"))
    b.button(text=_("📣 Руководителю о просрочке"), callback_data=SetCb(a="adm_overdue"))
    b.button(text=_("📨 Напоминание о принятии"), callback_data=SetCb(a="nag"))
    b.button(text=_("🌙 Тихие часы"), callback_data=SetCb(a="quiet"))
    b.button(text=_("🏷 Категории"), callback_data=SetCb(a="cats"))
    b.button(text=_("📷 Обязательность фото/видео"), callback_data=SetCb(a="media"))
    b.button(text=_("✅ Кто принимает результат"), callback_data=SetCb(a="policy"))
    b.button(text=_("☀️ Ежедневная сводка"), callback_data=SetCb(a="report"))
    b.button(text=_("📅 День недельного отчёта"), callback_data=SetCb(a="weekly"))
    b.button(text=("✅ " if st["ai_enabled"] else "▫️ ") + _("ИИ (OpenAI)"), callback_data=SetCb(a="ai"))
    b.button(text=("✅ " if st["ai_summaries"] else "▫️ ") + _("Выводы ИИ в отчётах"), callback_data=SetCb(a="ai_sum"))
    b.button(text=_("🛡 Супер-админы и менеджеры"), callback_data=SetCb(a="admins"))
    b.button(text="🌐 Til / Язык", callback_data=SetCb(a="lang"))
    b.adjust(1, 3, 1, 1, 1, 1, 2, 1, 1, 1, 2, 1, 1)
    return text, b.as_markup()


@router.message(F.text.in_(variants(K.BTN_SETTINGS)))
async def settings_menu(message: Message, db: Database, me: User, state: FSMContext) -> None:
    _require(me)
    await state.clear()
    text, markup = await render(db)
    await message.answer(text, reply_markup=markup)


def _cycle(values: list[int], current: int) -> int:
    return values[(values.index(current) + 1) % len(values)] if current in values else values[0]


@router.callback_query(SetCb.filter())
async def on_setting(cb: CallbackQuery, callback_data: SetCb, state: FSMContext, db: Database, me: User) -> None:
    _require(me)
    a, x = callback_data.a, callback_data.x
    async with db.session() as s:
        st = await get_all(s)
        changed = None
        if a == "rem":
            st["reminders"][x] = not st["reminders"].get(x)
            changed = ("reminders", st["reminders"])
        elif a == "overdue":
            changed = ("overdue_repeat_hours", _cycle(OVERDUE_CYCLE, st["overdue_repeat_hours"]))
        elif a == "adm_overdue":
            changed = ("notify_admin_overdue", not st["notify_admin_overdue"])
        elif a == "nag":
            changed = ("accept_nag_hours", _cycle(NAG_CYCLE, st["accept_nag_hours"]))
        elif a == "ai":
            changed = ("ai_enabled", not st["ai_enabled"])
        elif a == "ai_sum":
            changed = ("ai_summaries", not st["ai_summaries"])
        elif a == "weekly":
            cur = st["weekly_report_day"]
            changed = ("weekly_report_day", None if cur == 6 else 0 if cur is None else cur + 1)
        elif a == "policy":
            changed = ("review_policy", "any_admin" if st["review_policy"] == "author" else "author")
        elif a == "media_t":
            cat = st["categories"][int(x)]
            req = set(st["media_required_categories"]) ^ {cat}
            changed = ("media_required_categories", sorted(req))
        elif a == "cat_del":
            cats = [c for i, c in enumerate(st["categories"]) if i != int(x)]
            changed = ("categories", cats)
        if changed:
            await set_setting(s, *changed)
            log_event(s, "settings_changed", actor=me, key=changed[0], value=changed[1])
            st[changed[0]] = changed[1]
    if a in ("media", "media_t"):
        b = InlineKeyboardBuilder()
        for i, c in enumerate(st["categories"]):
            req = c in st["media_required_categories"]
            b.button(text=f"{'📷 обязательно' if req else '▫️ необязательно'} — {c}", callback_data=SetCb(a="media_t", x=str(i)))
        b.button(text=_("⬅️ Назад"), callback_data=SetCb(a="back"))
        b.adjust(1)
        await cb.answer()
        await safe_edit(cb, _("Фото/видео при отправке на проверку по категориям.\n"
                            "По умолчанию необязательно — нажмите на категорию, чтобы сделать обязательным:"), b.as_markup())
        return
    if a in ("cats", "cat_del"):
        b = InlineKeyboardBuilder()
        for i, c in enumerate(st["categories"]):
            b.button(text=f"🗑 {c}", callback_data=SetCb(a="cat_del", x=str(i)))
        b.button(text=_("➕ Добавить категорию"), callback_data=SetCb(a="cat_add"))
        b.button(text=_("⬅️ Назад"), callback_data=SetCb(a="back"))
        b.adjust(2)
        await cb.answer()
        await safe_edit(cb, _("🏷 Категории (нажмите, чтобы удалить):"), b.as_markup())
        return
    if a == "lang":
        from bolta.bot.handlers.common import LANG_PROMPT, lang_kb

        await cb.answer()
        await cb.message.answer(LANG_PROMPT, reply_markup=lang_kb())
        return
    if a == "admins":
        async with db.session() as s:
            admins = (await s.scalars(select(User).where(
                User.role.in_([Role.OWNER, Role.ADMIN]), User.status == UserStatus.ACTIVE))).all()
        b = InlineKeyboardBuilder()
        for u in admins:
            b.button(text=("👑 " if u.role == Role.OWNER else "🧑‍💼 ") + u.name, callback_data=UserCb(a="card", id=u.id))
        b.button(text=_("⬅️ Назад"), callback_data=SetCb(a="back"))
        b.adjust(1)
        await cb.answer()
        await safe_edit(cb, _("🛡 Супер-админы и менеджеры. Изменить роль можно в карточке сотрудника "
                            "(роли назначает супер-админ)."), b.as_markup())
        return
    inputs = {
        "tz": ("set_tz", _("Введите часовой пояс в формате IANA, например <code>Asia/Tashkent</code>, "
                         "<code>Europe/Moscow</code>:")),
        "quiet": ("set_quiet", _("Тихие часы в формате <code>22:00-08:00</code> или «нет»:")),
        "report": ("set_report", _("Время ежедневной сводки, например <code>09:00</code>, или «нет»:")),
        "cat_add": ("cat_add", _("Название новой категории:")),
    }
    if a in inputs:
        await cb.answer()
        await ask_input(cb.message, state, inputs[a][0], inputs[a][1], K.cancel_kb())
        return
    await cb.answer(_("Сохранено") if a != "back" else None)
    text, markup = await render(db)
    await safe_edit(cb, text, markup)


async def _save_and_show(message: Message, state: FSMContext, db: Database, me: User, key: str, value) -> None:
    _require(me)
    async with db.session() as s:
        await set_setting(s, key, value)
        log_event(s, "settings_changed", actor=me, key=key, value=value)
    await state.clear()
    text, markup = await render(db)
    await message.answer(_("✅ Сохранено.\n\n") + text, reply_markup=markup)


@on_input("set_tz")
async def in_tz(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    tz = text.strip()
    if not is_valid_tz(tz):
        await message.answer(_("Неизвестный часовой пояс. Пример: Asia/Tashkent"), reply_markup=K.cancel_kb())
        return
    await _save_and_show(message, state, db, me, "timezone", tz)


@on_input("set_quiet")
async def in_quiet(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    t = text.strip().lower()
    if t in ("нет", "-", "выкл", "yo'q", "yoq", "o'chiq"):
        await _save_and_show(message, state, db, me, "quiet_hours", None)
        return
    parts = re.split(r"\s*[-–—]\s*", t)
    if len(parts) != 2 or not all(TIME_RE.match(p) for p in parts):
        await message.answer(_("Формат: 22:00-08:00"), reply_markup=K.cancel_kb())
        return
    norm = [f"{int(TIME_RE.match(p).group(1)):02d}:{TIME_RE.match(p).group(2)}" for p in parts]
    await _save_and_show(message, state, db, me, "quiet_hours", {"start": norm[0], "end": norm[1]})


@on_input("set_report")
async def in_report(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    t = text.strip().lower()
    if t in ("нет", "-", "выкл", "yo'q", "yoq", "o'chiq"):
        await _save_and_show(message, state, db, me, "daily_report_time", None)
        return
    m = TIME_RE.match(t)
    if not m:
        await message.answer(_("Формат: 09:00"), reply_markup=K.cancel_kb())
        return
    await _save_and_show(message, state, db, me, "daily_report_time", f"{int(m.group(1)):02d}:{m.group(2)}")


@on_input("cat_add")
async def in_cat(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    name = text.strip()[:40]
    async with db.session() as s:
        st = await get_all(s)
    cats = st["categories"]
    if name and name not in cats:
        cats.append(name)
    await _save_and_show(message, state, db, me, "categories", cats)
