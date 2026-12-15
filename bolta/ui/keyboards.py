from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram.types import InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bolta.db.models import Task, User
from bolta.domain import permissions as P
from bolta.domain.statuses import PRIORITY_LABELS, Perm, Priority, TaskStatus
from bolta.domain.timeutil import months_nom, to_local, weekdays_short
from bolta.i18n import _
from bolta.ui.callbacks import DlCb, DraftCb, ListCb, TaskCb, UserCb

# --- Главное меню (reply-клавиатура) -------------------------------------------------

BTN_CREATE = "➕ Создать задачу"
BTN_ALL = "📋 Все задачи"
BTN_ACTIVE = "🔧 Активные задачи"
BTN_OVERDUE = "⏰ Просроченные"
BTN_REVIEW = "🔍 Ожидают проверки"
BTN_USERS = "👥 Сотрудники"
BTN_STATS = "📊 Аналитика"
BTN_SETTINGS = "⚙️ Настройки"
BTN_MY = "📌 Мои задачи"
BTN_MY_ACTIVE = "🔧 Активные"
BTN_MY_ACTION = "❗️ Ожидают моего действия"
BTN_MY_REWORK = "↩️ На доработке"
BTN_MY_DONE = "✅ Выполненные"
BTN_MY_STATS = "📈 Моя статистика"
BTN_HELP = "❓ Помощь"
BTN_MEMO = "📘 Памятка"
BTN_CANCEL = "✖️ Отмена"


def admin_menu(user: User) -> ReplyKeyboardMarkup:
    rows = []
    if P.has_perm(user, Perm.CREATE_TASKS):
        rows.append([BTN_CREATE])
    rows += [[BTN_ALL, BTN_ACTIVE], [BTN_OVERDUE, BTN_REVIEW]]
    third = []
    if P.has_perm(user, Perm.MANAGE_USERS):
        third.append(BTN_USERS)
    if P.can_view_stats(user):
        third.append(BTN_STATS)
    if third:
        rows.append(third)
    last = [BTN_MY]
    if P.has_perm(user, Perm.SETTINGS):
        last.append(BTN_SETTINGS)
    rows += [last, [BTN_MEMO, BTN_HELP]]
    return _reply(rows)


def employee_menu() -> ReplyKeyboardMarkup:
    return _reply(
        [[BTN_MY, BTN_MY_ACTIVE], [BTN_MY_ACTION, BTN_MY_REWORK], [BTN_MY_DONE, BTN_MY_STATS], [BTN_MEMO, BTN_HELP]]
    )


def menu_for(user: User) -> ReplyKeyboardMarkup:
    return admin_menu(user) if P.is_admin(user) else employee_menu()


def _reply(rows: list[list[str]]) -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=_(t)) for t in row] for row in rows], resize_keyboard=True, is_persistent=True
    )


# --- Карточка задачи -----------------------------------------------------------------


def task_actions(
    task: Task, viewer: User, *, review_policy: str = "author", has_attachments: bool = False, compact: bool = False
) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    st = TaskStatus(task.status)
    tid = task.id
    assignee = P.is_assignee(viewer, task)
    member = P.is_member(viewer, task)
    manager = P.can_manage_task(viewer, task)
    reviewer = P.can_review_task(viewer, task, review_policy)

    if assignee:
        if st == TaskStatus.PENDING_ACCEPTANCE:
            b.button(text=_("✅ Принять задачу"), callback_data=TaskCb(a="accept", id=tid))
            b.button(text=_("✋ Отклонить"), callback_data=TaskCb(a="reject", id=tid))
            b.button(text=_("❓ Задать вопрос"), callback_data=TaskCb(a="ask", id=tid))
        elif st in (TaskStatus.IN_PROGRESS, TaskStatus.REWORK):
            b.button(text=_("🔧 В процессе"), callback_data=TaskCb(a="progress", id=tid))
            b.button(text=_("📤 Отправить на проверку"), callback_data=TaskCb(a="submit", id=tid))
            b.button(text=_("🗓 Запросить перенос срока"), callback_data=TaskCb(a="extend", id=tid))
            b.button(text=_("💬 Добавить комментарий"), callback_data=TaskCb(a="comment", id=tid))
        elif st in (TaskStatus.DEADLINE_APPROVAL, TaskStatus.REVIEW):
            b.button(text=_("💬 Добавить комментарий"), callback_data=TaskCb(a="comment", id=tid))
    elif member and st not in (TaskStatus.DONE, TaskStatus.CANCELLED):
        b.button(text=_("💬 Добавить комментарий"), callback_data=TaskCb(a="comment", id=tid))

    if reviewer and st == TaskStatus.REVIEW:
        b.button(text=_("✅ Принять работу"), callback_data=TaskCb(a="approve", id=tid))
        b.button(text=_("↩️ Вернуть на доработку"), callback_data=TaskCb(a="return", id=tid))
        b.button(text=_("📎 Запросить материалы"), callback_data=TaskCb(a="more", id=tid))
    if manager and not compact:
        if st in (TaskStatus.IN_PROGRESS, TaskStatus.REWORK, TaskStatus.REVIEW):
            b.button(text=_("🗓 Изменить срок"), callback_data=TaskCb(a="adl", id=tid))
        if st in (TaskStatus.REJECTED, TaskStatus.PENDING_ACCEPTANCE, TaskStatus.IN_PROGRESS,
                  TaskStatus.REWORK, TaskStatus.DEADLINE_APPROVAL):
            b.button(text=_("🔁 Переназначить"), callback_data=TaskCb(a="reassign", id=tid))
        if st not in (TaskStatus.DONE, TaskStatus.CANCELLED):
            b.button(text=_("🚫 Отменить задачу"), callback_data=TaskCb(a="cancel", id=tid))
    if (manager or reviewer) and not assignee and st not in (TaskStatus.DONE, TaskStatus.CANCELLED):
        b.button(text=_("💬 Комментарий исполнителю"), callback_data=TaskCb(a="comment", id=tid))
    if has_attachments:
        b.button(text=_("📎 Вложения"), callback_data=TaskCb(a="files", id=tid))
    b.button(text=_("📜 История"), callback_data=TaskCb(a="history", id=tid))
    b.button(text=_("🔄 Обновить"), callback_data=TaskCb(a="open", id=tid))
    b.adjust(1)
    return b.as_markup()


def open_task_kb(task_id: int, text: str = _("Открыть задачу")) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=text, callback_data=TaskCb(a="open", id=task_id))
    return b.as_markup()


def deadline_request_kb(task_id: int, req_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=_("✅ Согласовать"), callback_data=TaskCb(a="dr_ok", id=task_id, x=str(req_id)))
    b.button(text=_("❌ Отклонить"), callback_data=TaskCb(a="dr_no", id=task_id, x=str(req_id)))
    b.button(text=_("Открыть задачу"), callback_data=TaskCb(a="open", id=task_id))
    b.adjust(2, 1)
    return b.as_markup()


def rejected_kb(task_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=_("🔁 Переназначить"), callback_data=TaskCb(a="reassign", id=task_id))
    b.button(text=_("🚫 Отменить задачу"), callback_data=TaskCb(a="cancel", id=task_id))
    b.button(text=_("Открыть задачу"), callback_data=TaskCb(a="open", id=task_id))
    b.adjust(1)
    return b.as_markup()


def answer_kb(task_id: int, to_user_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=_("✍️ Ответить"), callback_data=TaskCb(a="answer", id=task_id, x=str(to_user_id)))
    b.button(text=_("Открыть задачу"), callback_data=TaskCb(a="open", id=task_id))
    b.adjust(1)
    return b.as_markup()


def collect_kb(done_text: str = _("✅ Готово")) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=done_text, callback_data=TaskCb(a="c_done", id=0))
    b.button(text=_("✖️ Отмена"), callback_data=TaskCb(a="c_cancel", id=0))
    b.adjust(1)
    return b.as_markup()


def cancel_kb() -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=_("✖️ Отмена"), callback_data=TaskCb(a="c_cancel", id=0))
    return b.as_markup()


def confirm_kb(yes: TaskCb | DlCb, no: TaskCb | DlCb, yes_text: str | None = None, no_text: str | None = None):
    yes_text = yes_text or _("✅ Подтвердить")
    no_text = no_text or _("✏️ Изменить")
    b = InlineKeyboardBuilder()
    b.button(text=yes_text, callback_data=yes)
    b.button(text=no_text, callback_data=no)
    b.adjust(1)
    return b.as_markup()


# --- Списки --------------------------------------------------------------------------

PAGE_SIZE = 8


def task_list_kb(items: list[tuple[int, str]], scope: str, page: int, total: int, x: str = "") -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for tid, label in items:
        b.button(text=label, callback_data=TaskCb(a="open", id=tid))
    nav = []
    if page > 0:
        nav.append(("◀️", ListCb(scope=scope, page=page - 1, x=x)))
    if (page + 1) * PAGE_SIZE < total:
        nav.append(("▶️", ListCb(scope=scope, page=page + 1, x=x)))
    for t, cb in nav:
        b.button(text=t, callback_data=cb)
    b.adjust(*([1] * len(items)), len(nav) or 1)
    return b.as_markup()


def user_pick_kb(users: list[User], action: str, target_id: int, *, selected: set[int] | None = None,
                 extra: list[tuple[str, DraftCb | TaskCb]] | None = None, cb_cls=DraftCb) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for u in users:
        mark = "☑️ " if selected and u.id in selected else ""
        label = f"{mark}{u.name}" + (f" · {u.position}" if u.position else "")
        b.button(text=label[:60], callback_data=cb_cls(a=action, id=target_id, x=str(u.id)))
    for text, cb in extra or []:
        b.button(text=text, callback_data=cb)
    b.adjust(1)
    return b.as_markup()


# --- Черновик задачи (предпросмотр) -------------------------------------------------


def draft_kb(task: Task) -> InlineKeyboardMarkup:
    d = task.id
    b = InlineKeyboardBuilder()
    b.button(text=_("🚀 Отправить задачу"), callback_data=DraftCb(a="send", id=d))
    b.button(text=_("✏️ Название"), callback_data=DraftCb(a="title", id=d))
    b.button(text=_("📝 Описание"), callback_data=DraftCb(a="desc", id=d))
    b.button(text=_("🎯 Исполнитель"), callback_data=DraftCb(a="assignee", id=d))
    b.button(text=_("👥 Участники"), callback_data=DraftCb(a="parts", id=d))
    b.button(text=_("⚡️ Приоритет"), callback_data=DraftCb(a="prio", id=d))
    b.button(text=_("🏷 Категория"), callback_data=DraftCb(a="cat", id=d))
    b.button(text=_("🗓 Срок"), callback_data=DraftCb(a="dl", id=d))
    hard = _("🔒 Срок предельный") if task.deadline_is_hard else _("🔓 Срок желаемый")
    if task.desired_deadline:
        b.button(text=hard, callback_data=DraftCb(a="hard", id=d))
    b.button(text=_("✅ Критерии приёмки"), callback_data=DraftCb(a="crit", id=d))
    b.button(text=_("📍 Место"), callback_data=DraftCb(a="loc", id=d))
    b.button(text=_("📎 Добавить материалы"), callback_data=DraftCb(a="more", id=d))
    b.button(text=_("🗑 Удалить черновик"), callback_data=DraftCb(a="drop", id=d))
    b.adjust(1, 2, 2, 2, 2, *([1] * 5))
    return b.as_markup()


def priority_kb(draft_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for p in Priority:
        b.button(text=_(PRIORITY_LABELS[p]), callback_data=DraftCb(a="set_prio", id=draft_id, x=p.value))
    b.adjust(2)
    return b.as_markup()


def category_kb(draft_id: int, categories: list[str]) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for i, c in enumerate(categories):
        b.button(text=c, callback_data=DraftCb(a="set_cat", id=draft_id, x=str(i)))
    b.button(text=_("Без категории"), callback_data=DraftCb(a="set_cat", id=draft_id, x="-"))
    b.adjust(2)
    return b.as_markup()


# --- Выбор срока --------------------------------------------------------------------

QUICK = [("today", "Сегодня 18:00"), ("tomorrow", "Завтра 18:00"), ("d2", "Через 2 дня"), ("week", "Через неделю")]


def deadline_picker(ctx: str, target: int, *, admin_deadline: datetime | None, tz: ZoneInfo,
                    allow_clear: bool = False) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    if admin_deadline:
        loc = to_local(admin_deadline, tz)
        b.button(text=_("Как у постановщика: {0:%d.%m %H:%M}", loc), callback_data=DlCb(ctx=ctx, id=target, a="quick", x="admin"))
    for key, label in QUICK:
        b.button(text=_(label), callback_data=DlCb(ctx=ctx, id=target, a="quick", x=key))
    b.button(text=_("📅 Календарь"), callback_data=DlCb(ctx=ctx, id=target, a="cal"))
    b.button(text=_("⌨️ Написать или сказать"), callback_data=DlCb(ctx=ctx, id=target, a="manual"))
    if allow_clear:
        b.button(text=_("Без срока"), callback_data=DlCb(ctx=ctx, id=target, a="clear"))
    b.button(text=_("✖️ Отмена"), callback_data=DlCb(ctx=ctx, id=target, a="cancel"))
    b.adjust(*([1] if admin_deadline else []), 2, 2, 1, 1, *([1] if allow_clear else []), 1)
    return b.as_markup()


def calendar_kb(ctx: str, target: int, year: int, month: int, today: date) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=f"{months_nom()[month - 1]} {year}", callback_data=DlCb(ctx=ctx, id=target, a="noop"))
    for wd in weekdays_short():
        b.button(text=wd, callback_data=DlCb(ctx=ctx, id=target, a="noop"))
    weeks = calendar.Calendar().monthdayscalendar(year, month)
    for week in weeks:
        for day in week:
            if day == 0 or date(year, month, day) < today:
                b.button(text=" " if day == 0 else "·", callback_data=DlCb(ctx=ctx, id=target, a="noop"))
            else:
                b.button(text=str(day), callback_data=DlCb(ctx=ctx, id=target, a="day", x=f"{year:04d}{month:02d}{day:02d}"))
    prev_m = (date(year, month, 1) - timedelta(days=1)).replace(day=1)
    next_m = (date(year, month, 28) + timedelta(days=4)).replace(day=1)
    if prev_m >= today.replace(day=1):
        b.button(text="◀️", callback_data=DlCb(ctx=ctx, id=target, a="cal", x=f"{prev_m:%Y%m}"))
    else:
        b.button(text=" ", callback_data=DlCb(ctx=ctx, id=target, a="noop"))
    b.button(text=_("Назад"), callback_data=DlCb(ctx=ctx, id=target, a="back"))
    b.button(text="▶️", callback_data=DlCb(ctx=ctx, id=target, a="cal", x=f"{next_m:%Y%m}"))
    b.adjust(1, 7, *([7] * len(weeks)), 3)
    return b.as_markup()


TIME_OPTIONS = ["0900", "1000", "1200", "1400", "1600", "1800", "2000", "2300"]


def time_kb(ctx: str, target: int, day: str) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for t in TIME_OPTIONS:
        b.button(text=f"{t[:2]}:{t[2:]}", callback_data=DlCb(ctx=ctx, id=target, a="time", x=day + t))
    b.button(text=_("⌨️ Другое время"), callback_data=DlCb(ctx=ctx, id=target, a="mtime", x=day))
    b.button(text=_("Назад"), callback_data=DlCb(ctx=ctx, id=target, a="cal", x=day[:6]))
    b.adjust(4, 4, 1, 1)
    return b.as_markup()


def deadline_confirm_kb(ctx: str, target: int, value: datetime) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    stamp = value.strftime("%Y%m%d%H%M")  # UTC
    b.button(text=_("✅ Подтвердить срок"), callback_data=DlCb(ctx=ctx, id=target, a="ok", x=stamp))
    b.button(text=_("✏️ Выбрать другой"), callback_data=DlCb(ctx=ctx, id=target, a="back"))
    b.adjust(1)
    return b.as_markup()


# --- Сотрудники ---------------------------------------------------------------------


def pending_user_kb(user_id: int) -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    b.button(text=_("✅ Активировать"), callback_data=UserCb(a="activate", id=user_id))
    b.button(text=_("❌ Отклонить"), callback_data=UserCb(a="decline", id=user_id))
    b.adjust(2)
    return b.as_markup()
