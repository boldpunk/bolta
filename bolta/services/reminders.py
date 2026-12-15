"""Планирование напоминаний. Напоминания хранятся в БД (переживают перезапуск),
уникальный индекс (task_id, kind, due_at) гарантирует однократность."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bolta.db.models import Reminder, Task
from bolta.domain.timeutil import utcnow
from bolta.services.settings import REMINDER_OFFSETS_H, get_setting

DEADLINE_KINDS = ("h24", "h3", "h1", "overdue")


async def cancel_reminders(session: AsyncSession, task_id: int, kinds: tuple[str, ...] | None = None) -> None:
    stmt = update(Reminder).where(
        Reminder.task_id == task_id, Reminder.sent_at.is_(None), Reminder.cancelled.is_(False)
    )
    if kinds:
        stmt = stmt.where(Reminder.kind.in_(kinds))
    await session.execute(stmt.values(cancelled=True))


async def schedule_deadline_reminders(session: AsyncSession, task: Task, now: datetime | None = None) -> list[Reminder]:
    """Пересоздать напоминания под текущий дедлайн задачи."""
    now = now or utcnow()
    await cancel_reminders(session, task.id, DEADLINE_KINDS)
    if not task.deadline:
        return []
    enabled = await get_setting(session, "reminders")
    created = []
    for kind, hours in REMINDER_OFFSETS_H.items():
        if not enabled.get(kind):
            continue
        due = task.deadline - timedelta(hours=hours)
        # Если срок ставится ближе, чем интервал напоминания, — это напоминание пропускается
        if due <= now:
            continue
        created.append(await _add_unique(session, task.id, kind, due, task.deadline))
    return [r for r in created if r]


async def schedule_accept_nag(session: AsyncSession, task: Task, base: datetime | None = None) -> Reminder | None:
    hours = await get_setting(session, "accept_nag_hours")
    if not hours:
        return None
    base = base or utcnow()
    return await _add_unique(session, task.id, "accept", base + timedelta(hours=hours), None)


async def schedule_overdue_repeat(session: AsyncSession, task: Task, base: datetime) -> Reminder | None:
    hours = await get_setting(session, "overdue_repeat_hours")
    if not hours or not task.deadline:
        return None
    return await _add_unique(session, task.id, "overdue", base + timedelta(hours=hours), task.deadline)


async def _add_unique(session: AsyncSession, task_id: int, kind: str, due: datetime, for_deadline) -> Reminder | None:
    exists = await session.scalar(
        select(Reminder.id).where(Reminder.task_id == task_id, Reminder.kind == kind, Reminder.due_at == due)
    )
    if exists:
        # Было отменено ранее (например, срок вернули к прежнему) — восстановить
        await session.execute(
            update(Reminder).where(Reminder.id == exists, Reminder.sent_at.is_(None)).values(cancelled=False)
        )
        return None
    r = Reminder(task_id=task_id, kind=kind, due_at=due, for_deadline=for_deadline)
    session.add(r)
    await session.flush()
    return r
