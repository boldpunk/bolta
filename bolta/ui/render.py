"""Текстовое представление задач, сотрудников и истории (HTML-разметка Telegram)."""
from __future__ import annotations

from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from bolta.db.models import AuditEvent, Task, User
from bolta.domain.statuses import (
    PRIORITY_LABELS,
    ROLE_LABELS,
    STATUS_ICONS,
    STATUS_LABELS,
    USER_STATUS_LABELS,
    WORKING_STATUSES,
    Priority,
    Role,
    TaskStatus,
    UserStatus,
    task_code,
)
from bolta.domain.timeutil import fmt_dt, fmt_duration, utcnow

MAX_DESC = 1500


def h(s: str | None) -> str:
    return escape(s or "")


def is_overdue(task: Task, now: datetime | None = None) -> bool:
    now = now or utcnow()
    return task.status in WORKING_STATUSES and task.deadline is not None and task.deadline < now


def status_text(task: Task, now: datetime | None = None) -> str:
    st = TaskStatus(task.status)
    if is_overdue(task, now):
        return f"⏰ Просрочена — {STATUS_LABELS[st].lower()}"
    return f"{STATUS_ICONS[st]} {STATUS_LABELS[st]}"


def deadline_line(task: Task, tz: ZoneInfo, now: datetime | None = None) -> str:
    now = now or utcnow()
    if not task.deadline:
        return "не установлен"
    s = fmt_dt(task.deadline, tz, with_weekday=True)
    if task.status in WORKING_STATUSES:
        delta = task.deadline - now
        if delta.total_seconds() >= 0:
            s += f" (осталось {fmt_duration(delta)})"
        else:
            s += f" (просрочено на {fmt_duration(delta)})"
    return s


def task_card(
    task: Task,
    tz: ZoneInfo,
    *,
    attachments: int = 0,
    comments: int = 0,
    header: str | None = None,
    full: bool = True,
) -> str:
    now = utcnow()
    lines = []
    if header:
        lines.append(f"<b>{header}</b>\n")
    lines.append(f"<b>{task_code(task.id)} · {h(task.title) or 'Без названия'}</b>")
    lines.append(status_text(task, now))
    if full and task.description:
        desc = task.description
        if len(desc) > MAX_DESC:
            desc = desc[:MAX_DESC] + "…"
        lines.append(f"\n{h(desc)}\n")
    if full and task.criteria:
        lines.append(f"✅ <b>Критерии приёмки:</b> {h(task.criteria)}")
    lines.append(f"👤 Постановщик: {h(task.author.name)}")
    if task.assignee:
        lines.append(f"🎯 Ответственный: {h(task.assignee.name)}")
    if task.participants:
        lines.append("👥 Участники: " + ", ".join(h(p.user.name) for p in task.participants))
    lines.append(f"Приоритет: {PRIORITY_LABELS[Priority(task.priority)]}")
    if task.category:
        lines.append(f"Категория: {h(task.category)}")
    if task.location:
        lines.append(f"📍 {h(task.location)}")
    if full:
        lines.append(f"Создана: {fmt_dt(task.sent_at or task.created_at, tz)}")
        if task.accepted_at:
            lines.append(f"Принята: {fmt_dt(task.accepted_at, tz)}")
    if task.desired_deadline and not task.deadline:
        kind = "предельный срок" if task.deadline_is_hard else "желаемый срок"
        lines.append(f"🗓 {kind.capitalize()}: {fmt_dt(task.desired_deadline, tz, with_weekday=True)}")
    elif task.desired_deadline and task.deadline_is_hard and full:
        lines.append(f"Предельный срок: {fmt_dt(task.desired_deadline, tz)}")
    lines.append(f"⏱ Дедлайн: {deadline_line(task, tz, now)}")
    if task.status == TaskStatus.PENDING_ACCEPTANCE and task.sent_at:
        lines.append(f"Ожидает принятия: {fmt_duration(now - task.sent_at)}")
    if task.status == TaskStatus.DONE and task.completed_at:
        lines.append(f"Принята работа: {fmt_dt(task.completed_at, tz)}")
    if task.status == TaskStatus.CANCELLED and task.cancel_reason:
        lines.append(f"Причина отмены: {h(task.cancel_reason)}")
    if full and (attachments or comments):
        extra = []
        if attachments:
            extra.append(f"📎 вложений: {attachments}")
        if comments:
            extra.append(f"💬 комментариев: {comments}")
        lines.append(" · ".join(extra))
    if task.rework_count and full:
        lines.append(f"Возвратов на доработку: {task.rework_count}")
    return "\n".join(lines)


def task_line(task: Task, tz: ZoneInfo, now: datetime | None = None) -> str:
    """Краткая строка для кнопки списка (без HTML)."""
    now = now or utcnow()
    icon = "⏰" if is_overdue(task, now) else STATUS_ICONS[TaskStatus(task.status)]
    dl = ""
    if task.deadline:
        loc = task.deadline.astimezone(tz)
        dl = f" · до {loc:%d.%m %H:%M}"
    who = f" · {task.assignee.name}" if task.assignee else ""
    title = task.title if len(task.title) <= 32 else task.title[:31] + "…"
    return f"{icon} {task.id} {title}{who}{dl}"


def user_card(user: User, tz: ZoneInfo, stats_line: str | None = None) -> str:
    lines = [f"<b>{h(user.name)}</b>"]
    lines.append(f"Роль: {ROLE_LABELS[Role(user.role)]}")
    lines.append(f"Статус: {USER_STATUS_LABELS[UserStatus(user.status)]}")
    if user.position:
        lines.append(f"Должность: {h(user.position)}")
    if user.department:
        lines.append(f"Отдел: {h(user.department)}")
    lines.append(f"Telegram ID: <code>{user.tg_id}</code>")
    tg = " ".join(x for x in [h(user.tg_name), f"@{h(user.tg_username)}" if user.tg_username else ""] if x)
    if tg:
        lines.append(f"Telegram: {tg}")
    lines.append(f"Внутренний ID: {user.id}")
    lines.append(f"Подключён: {fmt_dt(user.activated_at or user.created_at, tz)}")
    if stats_line:
        lines.append("")
        lines.append(stats_line)
    return "\n".join(lines)


EVENT_LABELS = {
    "created": "Задача создана",
    "sent": "Отправлена исполнителю",
    "accepted": "Принята исполнителем",
    "rejected": "Отклонена исполнителем",
    "deadline_set": "Срок установлен",
    "deadline_proposed": "Предложен срок (требует согласования)",
    "deadline_changed": "Срок изменён",
    "extension_requested": "Запрошен перенос срока",
    "extension_approved": "Перенос согласован",
    "extension_declined": "Перенос отклонён",
    "deadline_approved": "Срок согласован",
    "deadline_declined": "Срок не согласован",
    "progress": "Отметка «В процессе»",
    "comment": "Комментарий",
    "question": "Вопрос",
    "answer": "Ответ",
    "submitted": "Отправлена на проверку",
    "work_accepted": "Работа принята",
    "returned": "Возвращена на доработку",
    "materials_requested": "Запрошены дополнительные материалы",
    "reassigned": "Исполнитель изменён",
    "cancelled": "Задача отменена",
    "overdue": "Задача просрочена",
    "notify_failed": "Не удалось доставить уведомление",
    "edited": "Задача изменена",
}


def history_text(task: Task, events: list[AuditEvent], tz: ZoneInfo, limit: int = 40) -> str:
    lines = [f"<b>История {task_code(task.id)}</b>"]
    shown = events[-limit:]
    if len(events) > limit:
        lines.append(f"<i>…показаны последние {limit} из {len(events)}</i>")
    for ev in shown:
        who = ev.actor.name if ev.actor else "система"
        label = EVENT_LABELS.get(ev.type, ev.type)
        detail = ""
        d = ev.data or {}
        if d.get("deadline"):
            detail = f": {fmt_dt(datetime.fromisoformat(d['deadline']), tz)}"
        if d.get("reason") or d.get("text") or d.get("note"):
            txt = d.get("reason") or d.get("text") or d.get("note")
            if len(txt) > 120:
                txt = txt[:120] + "…"
            detail += f" — «{h(txt)}»"
        if d.get("to"):
            detail += f" → {h(d['to'])}"
        if d.get("version"):
            detail += f" (версия {d['version']})"
        lines.append(f"• {fmt_dt(ev.created_at, tz)} — {label}{detail} <i>({h(who)})</i>")
    return "\n".join(lines)
