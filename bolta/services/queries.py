"""Списки задач с учётом прав и фильтров."""
from __future__ import annotations

from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from bolta.db.models import Task, TaskParticipant, User
from bolta.domain import permissions as P
from bolta.domain.statuses import OPEN_STATUSES, WORKING_STATUSES, Perm, TaskStatus
from bolta.domain.timeutil import utcnow

SCOPE_TITLES = {
    "all": "📋 Все задачи",
    "active": "🔧 Активные задачи",
    "overdue": "⏰ Просроченные",
    "review": "🔍 Ожидают проверки",
    "pending": "📨 Ожидают принятия",
    "rejected": "✋ Отклонённые",
    "done": "✅ Выполненные",
    "my": "📌 Мои задачи",
    "my_active": "🔧 Мои активные",
    "my_action": "❗️ Ожидают моего действия",
    "my_rework": "↩️ На доработке",
    "my_done": "✅ Выполненные",
    "user": "Задачи сотрудника",
}

_ACTIVE = [s.value for s in OPEN_STATUSES if s != TaskStatus.REJECTED]


def _visible(stmt: Select, user: User) -> Select:
    if P.has_perm(user, Perm.VIEW_ALL):
        return stmt
    return stmt.where(Task.author_id == user.id)


def _mine(stmt: Select, user: User) -> Select:
    part = select(TaskParticipant.task_id).where(TaskParticipant.user_id == user.id)
    return stmt.where(or_(Task.assignee_id == user.id, Task.id.in_(part)))


def build(scope: str, user: User, x: str = "") -> Select:
    now = utcnow()
    stmt = select(Task).where(Task.status != TaskStatus.DRAFT)
    order = [Task.deadline.is_(None), Task.deadline, Task.id.desc()]
    if scope.startswith("my"):
        stmt = _mine(stmt, user)
        if scope == "my":
            stmt = stmt.where(Task.status.in_([s.value for s in OPEN_STATUSES]))
        elif scope == "my_active":
            stmt = stmt.where(Task.status.in_([s.value for s in WORKING_STATUSES]))
        elif scope == "my_action":
            stmt = stmt.where(Task.assignee_id == user.id, or_(
                Task.status.in_([TaskStatus.PENDING_ACCEPTANCE.value, TaskStatus.REWORK.value]),
                (Task.status == TaskStatus.IN_PROGRESS.value) & (Task.deadline < now),
            ))
        elif scope == "my_rework":
            stmt = stmt.where(Task.status == TaskStatus.REWORK.value)
        elif scope == "my_done":
            stmt = stmt.where(Task.status == TaskStatus.DONE.value)
            order = [Task.completed_at.desc()]
        return stmt.order_by(*order)

    P.require(P.is_admin(user))
    stmt = _visible(stmt, user)
    if scope == "all":
        order = [Task.id.desc()]
    elif scope == "active":
        stmt = stmt.where(Task.status.in_(_ACTIVE))
    elif scope == "overdue":
        stmt = stmt.where(Task.status.in_([s.value for s in WORKING_STATUSES]), Task.deadline < now)
    elif scope == "review":
        stmt = stmt.where(Task.status == TaskStatus.REVIEW.value)
        order = [Task.submitted_at]
    elif scope == "pending":
        stmt = stmt.where(Task.status.in_([TaskStatus.PENDING_ACCEPTANCE.value, TaskStatus.DEADLINE_APPROVAL.value]))
        order = [Task.sent_at]
    elif scope == "rejected":
        stmt = stmt.where(Task.status == TaskStatus.REJECTED.value)
    elif scope == "done":
        stmt = stmt.where(Task.status == TaskStatus.DONE.value)
        order = [Task.completed_at.desc()]
    elif scope == "user":
        stmt = stmt.where(Task.assignee_id == int(x), Task.status.in_([s.value for s in OPEN_STATUSES]))
    return stmt.order_by(*order)


async def page(session: AsyncSession, scope: str, user: User, page_no: int, size: int, x: str = "") -> tuple[list[Task], int]:
    stmt = build(scope, user, x)
    total = await session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    items = (await session.scalars(stmt.offset(page_no * size).limit(size))).unique().all()
    return list(items), total or 0


async def admin_counters(session: AsyncSession, user: User) -> dict[str, int]:
    result = {}
    for scope in ("active", "overdue", "review", "pending", "rejected"):
        stmt = build(scope, user)
        result[scope] = await session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
    return result


async def find_tasks(session: AsyncSession, user: User, ref: str, limit: int = 6) -> list[Task]:
    """Найти задачу по номеру («123», «BOL-000123») или словам из названия среди видимых пользователю."""
    ref = (ref or "").strip()
    digits = "".join(ch for ch in ref if ch.isdigit())
    if digits and (ref.isdigit() or ref.upper().startswith("BOL")):
        task = await session.get(Task, int(digits))
        if task and task.status != TaskStatus.DRAFT and (P.has_perm(user, Perm.VIEW_ALL) or task.author_id == user.id
                                                         or task.assignee_id == user.id):
            return [task]
        return []
    words = [w for w in ref.lower().replace("ё", "е").split() if len(w) >= 3]
    if not words:
        return []
    stmt = build("active", user) if P.is_admin(user) else build("my", user)
    candidates = (await session.scalars(stmt)).unique().all()

    def score(t: Task) -> int:
        title = t.title.lower().replace("ё", "е")
        # совпадение по основе слова: «шкафу» ~ «шкаф»
        return sum(1 for w in words if w[: max(3, len(w) - 2)] in title)

    scored = sorted(((score(t), t) for t in candidates), key=lambda x: -x[0])
    best = scored[0][0] if scored else 0
    return [t for sc, t in scored if sc == best and sc > 0][:limit]
