"""Статистика и экспорт."""
from __future__ import annotations

import csv
import io
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from statistics import mean
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bolta.db.models import Submission, Task, User
from bolta.domain import permissions as P
from bolta.domain.statuses import (
    PRIORITY_LABELS,
    STATUS_LABELS,
    WORKING_STATUSES,
    Perm,
    Priority,
    TaskStatus,
    task_code,
)
from bolta.domain.timeutil import fmt_duration, to_local, utcnow


@dataclass
class Metrics:
    total: int = 0
    done: int = 0
    in_progress: int = 0
    pending: int = 0
    review: int = 0
    rework: int = 0
    overdue_now: int = 0
    was_overdue: int = 0
    cancelled: int = 0
    rejected: int = 0
    accepted_by_employee: int = 0
    on_time: int = 0
    first_time: int = 0
    returns: int = 0
    to_accept: list[float] = field(default_factory=list)
    execution: list[float] = field(default_factory=list)
    review_time: list[float] = field(default_factory=list)

    @property
    def on_time_pct(self) -> float | None:
        return round(100 * self.on_time / self.done) if self.done else None

    @property
    def first_time_pct(self) -> float | None:
        return round(100 * self.first_time / self.done) if self.done else None

    @property
    def open_load(self) -> int:
        return self.pending + self.in_progress + self.review + self.rework


def _avg(values: list[float]) -> str:
    return fmt_duration(timedelta(seconds=mean(values))) if values else "—"


def period_start(period: str) -> datetime | None:
    if period == "all":
        return None
    return utcnow() - timedelta(days=int(period))


async def load(session: AsyncSession, viewer: User, since: datetime | None, *,
               assignee_id: int | None = None, category: str | None = None,
               priority: str | None = None) -> tuple[list[Task], dict[int, list[Submission]]]:
    stmt = select(Task).where(Task.status != TaskStatus.DRAFT)
    if not P.has_perm(viewer, Perm.VIEW_ALL):
        if P.is_admin(viewer) and assignee_id != viewer.id:
            stmt = stmt.where(Task.author_id == viewer.id)
        else:
            stmt = stmt.where(Task.assignee_id == viewer.id)
    if since:
        stmt = stmt.where(Task.sent_at >= since)
    if assignee_id:
        stmt = stmt.where(Task.assignee_id == assignee_id)
    if category:
        stmt = stmt.where(Task.category == category)
    if priority:
        stmt = stmt.where(Task.priority == priority)
    tasks = list((await session.scalars(stmt)).unique().all())
    subs: dict[int, list[Submission]] = defaultdict(list)
    if tasks:
        ids = [t.id for t in tasks]
        for chunk in range(0, len(ids), 500):
            rows = (await session.scalars(
                select(Submission).where(Submission.task_id.in_(ids[chunk:chunk + 500])).order_by(Submission.version)
            )).all()
            for s in rows:
                subs[s.task_id].append(s)
    return tasks, subs


def compute(tasks: list[Task], subs: dict[int, list[Submission]], now: datetime | None = None) -> Metrics:
    now = now or utcnow()
    m = Metrics()
    for t in tasks:
        m.total += 1
        st = TaskStatus(t.status)
        if st == TaskStatus.DONE:
            m.done += 1
        elif st == TaskStatus.IN_PROGRESS:
            m.in_progress += 1
        elif st in (TaskStatus.PENDING_ACCEPTANCE, TaskStatus.DEADLINE_APPROVAL):
            m.pending += 1
        elif st == TaskStatus.REVIEW:
            m.review += 1
        elif st == TaskStatus.REWORK:
            m.rework += 1
        elif st == TaskStatus.CANCELLED:
            m.cancelled += 1
        elif st == TaskStatus.REJECTED:
            m.rejected += 1
        overdue_now = st in WORKING_STATUSES and t.deadline and t.deadline < now
        if overdue_now:
            m.overdue_now += 1
        if t.was_overdue or overdue_now:
            m.was_overdue += 1
        if t.accepted_at:
            m.accepted_by_employee += 1
            if t.sent_at:
                m.to_accept.append((t.accepted_at - t.sent_at).total_seconds())
        m.returns += t.rework_count
        ts = subs.get(t.id, [])
        for s in ts:
            if s.decided_at:
                m.review_time.append((s.decided_at - s.submitted_at).total_seconds())
        if st == TaskStatus.DONE:
            final = next((s for s in reversed(ts) if s.decision == "accepted"), ts[-1] if ts else None)
            if final:
                limit = final.deadline_at_submit or t.deadline
                if limit is None or final.submitted_at <= limit:
                    m.on_time += 1
                if t.started_at:
                    m.execution.append((final.submitted_at - t.started_at).total_seconds())
            if t.rework_count == 0:
                m.first_time += 1
    return m


def dashboard_text(m: Metrics, title: str) -> str:
    pct = f"{m.on_time_pct}%" if m.on_time_pct is not None else "—"
    return (
        f"<b>{title}</b>\n\n"
        f"Всего задач: <b>{m.total}</b>\n"
        f"✅ Выполнено и принято: {m.done}\n"
        f"🔧 Выполняется: {m.in_progress}\n"
        f"📨 Ожидает принятия: {m.pending}\n"
        f"🔍 Ожидает проверки: {m.review}\n"
        f"↩️ На доработке: {m.rework}\n"
        f"⏰ Просрочено сейчас: {m.overdue_now} (было просрочек всего: {m.was_overdue})\n"
        f"✋ Отклонено: {m.rejected} · 🚫 Отменено: {m.cancelled}\n\n"
        f"Выполнено в срок: <b>{pct}</b>\n"
        f"Среднее время до принятия: {_avg(m.to_accept)}\n"
        f"Среднее время выполнения: {_avg(m.execution)}\n"
        f"Среднее время проверки: {_avg(m.review_time)}\n"
        f"Возвратов на доработку: {m.returns}"
    )


def employee_text(m: Metrics, name: str) -> str:
    pct = f"{m.on_time_pct}%" if m.on_time_pct is not None else "—"
    ft = f"{m.first_time_pct}%" if m.first_time_pct is not None else "—"
    head = f"<b>{name}</b>\n" if name else ""
    return (
        head +
        f"Назначено: {m.total} · принято в работу: {m.accepted_by_employee} · выполнено: {m.done}\n"
        f"Просрочено: {m.was_overdue} · в срок: {pct}\n"
        f"Среднее время выполнения: {_avg(m.execution)}\n"
        f"Возвратов: {m.returns} · принято с первого раза: {ft}\n"
        f"Текущая нагрузка: {m.open_load} (просрочено сейчас: {m.overdue_now})"
    )


def by_employee(tasks: list[Task], subs: dict[int, list[Submission]]) -> list[tuple[User, Metrics]]:
    groups: dict[int, list[Task]] = defaultdict(list)
    users: dict[int, User] = {}
    for t in tasks:
        if t.assignee:
            groups[t.assignee.id].append(t)
            users[t.assignee.id] = t.assignee
    result = [(users[uid], compute(ts, subs)) for uid, ts in groups.items()]
    result.sort(key=lambda x: x[0].name.lower())
    return result


def export_csv(tasks: list[Task], subs: dict[int, list[Submission]], tz: ZoneInfo) -> bytes:
    def f(dt):
        return to_local(dt, tz).strftime("%Y-%m-%d %H:%M") if dt else ""

    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Номер", "Название", "Статус", "Просрочена сейчас", "Была просрочена", "Приоритет", "Категория",
                "Постановщик", "Ответственный", "Создана", "Принята", "Дедлайн", "Сдана", "Выполнена",
                "Возвратов", "Версий результата", "В срок"])
    now = utcnow()
    for t in sorted(tasks, key=lambda x: x.id):
        ts = subs.get(t.id, [])
        on_time = ""
        if t.status == TaskStatus.DONE and ts:
            final = ts[-1]
            limit = final.deadline_at_submit or t.deadline
            on_time = "да" if limit is None or final.submitted_at <= limit else "нет"
        overdue_now = t.status in WORKING_STATUSES and t.deadline and t.deadline < now
        w.writerow([
            task_code(t.id), t.title, STATUS_LABELS[TaskStatus(t.status)], "да" if overdue_now else "",
            "да" if t.was_overdue or overdue_now else "", PRIORITY_LABELS[Priority(t.priority)].split(" ", 1)[1],
            t.category or "", t.author.name, t.assignee.name if t.assignee else "", f(t.sent_at), f(t.accepted_at),
            f(t.deadline), f(t.submitted_at), f(t.completed_at), t.rework_count, len(ts), on_time,
        ])
    # BOM — чтобы Excel корректно открыл кириллицу
    return ("﻿" + buf.getvalue()).encode("utf-8")


def export_xlsx(tasks: list[Task], subs: dict[int, list[Submission]], tz: ZoneInfo) -> bytes:
    from openpyxl import Workbook

    rows = list(csv.reader(io.StringIO(export_csv(tasks, subs, tz).decode("utf-8-sig")), delimiter=";"))
    wb = Workbook()
    ws = wb.active
    ws.title = "Задачи"
    for r in rows:
        ws.append(r)
    for col in ws.columns:
        width = max(len(str(c.value or "")) for c in col)
        ws.column_dimensions[col[0].column_letter].width = min(max(10, width + 2), 50)
    ws.freeze_panes = "A2"
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()

