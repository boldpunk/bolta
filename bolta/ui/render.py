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
from bolta.i18n import _

MAX_DESC = 1500


def h(s: str | None) -> str:
    return escape(s or "")


def is_overdue(task: Task, now: datetime | None = None) -> bool:
    now = now or utcnow()
    return task.status in WORKING_STATUSES and task.deadline is not None and task.deadline < now


def status_text(task: Task, now: datetime | None = None) -> str:
    st = TaskStatus(task.status)
    if is_overdue(task, now):
        return _("⏰ Просрочена — {0}", _(STATUS_LABELS[st]).lower())
    return f"{STATUS_ICONS[st]} {_(STATUS_LABELS[st])}"


def deadline_line(task: Task, tz: ZoneInfo, now: datetime | None = None) -> str:
    now = now or utcnow()
    if not task.deadline:
        return _("не установлен")
    s = fmt_dt(task.deadline, tz, with_weekday=True)
    if task.status in WORKING_STATUSES:
        delta = task.deadline - now
        if delta.total_seconds() >= 0:
            s += _(" (осталось {0})", fmt_duration(delta))
        else:
            s += _(" (просрочено на {0})", fmt_duration(delta))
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
    lines.append(f"<b>{task_code(task.id)} · {h(task.title) or _('Без названия')}</b>")
    lines.append(status_text(task, now))
    if full and task.description:
        desc = task.description
        if len(desc) > MAX_DESC:
            desc = desc[:MAX_DESC] + "…"
        lines.append(f"\n{h(desc)}\n")
    if full and task.criteria:
        lines.append(_("✅ <b>Критерии приёмки:</b> {0}", h(task.criteria)))
    lines.append(_("👤 Постановщик: {0}", h(task.author.name)))
    if task.assignee:
        lines.append(_("🎯 Ответственный: {0}", h(task.assignee.name)))
    if task.participants:
        lines.append(_("👥 Участники: ") + ", ".join(h(p.user.name) for p in task.participants))
    lines.append(_("Приоритет: {0}", _(PRIORITY_LABELS[Priority(task.priority)])))
    if task.category:
        lines.append(_("Категория: {0}", h(task.category)))
    if task.location:
        lines.append(f"📍 {h(task.location)}")
    if full:
        lines.append(_("Создана: {0}", fmt_dt(task.sent_at or task.created_at, tz)))
        if task.accepted_at:
            lines.append(_("Принята: {0}", fmt_dt(task.accepted_at, tz)))
    if task.desired_deadline and not task.deadline:
        kind = _("предельный срок") if task.deadline_is_hard else _("желаемый срок")
        lines.append(f"🗓 {kind.capitalize()}: {fmt_dt(task.desired_deadline, tz, with_weekday=True)}")
    elif task.desired_deadline and task.deadline_is_hard and full:
        lines.append(_("Предельный срок: {0}", fmt_dt(task.desired_deadline, tz)))
    lines.append(_("⏱ Дедлайн: {0}", deadline_line(task, tz, now)))
    if task.status == TaskStatus.PENDING_ACCEPTANCE and task.sent_at:
        lines.append(_("Ожидает принятия: {0}", fmt_duration(now - task.sent_at)))
    if task.status == TaskStatus.DONE and task.completed_at:
        lines.append(_("Принята работа: {0}", fmt_dt(task.completed_at, tz)))
    if task.status == TaskStatus.CANCELLED and task.cancel_reason:
        lines.append(_("Причина отмены: {0}", h(task.cancel_reason)))
    if full and (attachments or comments):
        extra = []
        if attachments:
            extra.append(_("📎 вложений: {0}", attachments))
        if comments:
            extra.append(_("💬 комментариев: {0}", comments))
        lines.append(" · ".join(extra))
    if task.rework_count and full:
        lines.append(_("Возвратов на доработку: {0}", task.rework_count))
    return "\n".join(lines)


def task_line(task: Task, tz: ZoneInfo, now: datetime | None = None) -> str:
    """Краткая строка для кнопки списка (без HTML)."""
    now = now or utcnow()
    icon = "⏰" if is_overdue(task, now) else STATUS_ICONS[TaskStatus(task.status)]
    dl = ""
    if task.deadline:
        loc = task.deadline.astimezone(tz)
        dl = _(" · до {0:%d.%m %H:%M}", loc)
    who = f" · {task.assignee.name}" if task.assignee else ""
    title = task.title if len(task.title) <= 32 else task.title[:31] + "…"
    return f"{icon} {task.id} {title}{who}{dl}"


def user_card(user: User, tz: ZoneInfo, stats_line: str | None = None) -> str:
    lines = [f"<b>{h(user.name)}</b>"]
    lines.append(_("Роль: {0}", _(ROLE_LABELS[Role(user.role)])))
    lines.append(_("Статус: {0}", _(USER_STATUS_LABELS[UserStatus(user.status)])))
    if user.position:
        lines.append(_("Должность: {0}", h(user.position)))
    if user.department:
        lines.append(_("Отдел: {0}", h(user.department)))
    lines.append(f"Telegram ID: <code>{user.tg_id}</code>")
    if user.digest_off:
        lines.append(_("🔕 Сводки отключены"))
    tg = " ".join(x for x in [h(user.tg_name), f"@{h(user.tg_username)}" if user.tg_username else ""] if x)
    if tg:
        lines.append(f"Telegram: {tg}")
    lines.append(_("Внутренний ID: {0}", user.id))
    lines.append(_("Подключён: {0}", fmt_dt(user.activated_at or user.created_at, tz)))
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
    lines = [_("<b>История {0}</b>", task_code(task.id))]
    shown = events[-limit:]
    if len(events) > limit:
        lines.append(_("<i>…показаны последние {0} из {1}</i>", limit, len(events)))
    for ev in shown:
        who = ev.actor.name if ev.actor else _("система")
        label = _(EVENT_LABELS[ev.type]) if ev.type in EVENT_LABELS else ev.type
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
            detail += _(" (версия {0})", d['version'])
        lines.append(f"• {fmt_dt(ev.created_at, tz)} — {label}{detail} <i>({h(who)})</i>")
    return "\n".join(lines)
