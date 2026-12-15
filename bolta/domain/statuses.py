"""Статусы задач, приоритеты, роли и допустимые переходы."""
from __future__ import annotations

from enum import StrEnum


class TaskStatus(StrEnum):
    DRAFT = "draft"
    PENDING_ACCEPTANCE = "pending_acceptance"
    DEADLINE_APPROVAL = "deadline_approval"
    IN_PROGRESS = "in_progress"
    REVIEW = "review"
    REWORK = "rework"
    DONE = "done"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


STATUS_LABELS: dict[TaskStatus, str] = {
    TaskStatus.DRAFT: "Черновик",
    TaskStatus.PENDING_ACCEPTANCE: "Ожидает принятия",
    TaskStatus.DEADLINE_APPROVAL: "Ожидает согласования срока",
    TaskStatus.IN_PROGRESS: "Выполняется",
    TaskStatus.REVIEW: "Ожидает проверки",
    TaskStatus.REWORK: "На доработке",
    TaskStatus.DONE: "Выполнена",
    TaskStatus.CANCELLED: "Отменена",
    TaskStatus.REJECTED: "Отклонена",
}

STATUS_ICONS: dict[TaskStatus, str] = {
    TaskStatus.DRAFT: "📝",
    TaskStatus.PENDING_ACCEPTANCE: "📨",
    TaskStatus.DEADLINE_APPROVAL: "⏳",
    TaskStatus.IN_PROGRESS: "🔧",
    TaskStatus.REVIEW: "🔍",
    TaskStatus.REWORK: "↩️",
    TaskStatus.DONE: "✅",
    TaskStatus.CANCELLED: "🚫",
    TaskStatus.REJECTED: "✋",
}

# Статусы, в которых по задаче идёт работа и может наступить просрочка
WORKING_STATUSES = frozenset({TaskStatus.IN_PROGRESS, TaskStatus.REWORK})
# Незавершённые (отправленные) статусы
OPEN_STATUSES = frozenset(
    {
        TaskStatus.PENDING_ACCEPTANCE,
        TaskStatus.DEADLINE_APPROVAL,
        TaskStatus.IN_PROGRESS,
        TaskStatus.REVIEW,
        TaskStatus.REWORK,
        TaskStatus.REJECTED,
    }
)
FINAL_STATUSES = frozenset({TaskStatus.DONE, TaskStatus.CANCELLED})

# Допустимые переходы. Любой переход проверяется на сервере.
TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.DRAFT: frozenset({TaskStatus.PENDING_ACCEPTANCE}),
    TaskStatus.PENDING_ACCEPTANCE: frozenset(
        {TaskStatus.IN_PROGRESS, TaskStatus.DEADLINE_APPROVAL, TaskStatus.REJECTED, TaskStatus.CANCELLED,
         TaskStatus.PENDING_ACCEPTANCE}  # переназначение
    ),
    TaskStatus.DEADLINE_APPROVAL: frozenset(
        {TaskStatus.IN_PROGRESS, TaskStatus.PENDING_ACCEPTANCE, TaskStatus.CANCELLED}
    ),
    TaskStatus.IN_PROGRESS: frozenset(
        {TaskStatus.REVIEW, TaskStatus.CANCELLED, TaskStatus.PENDING_ACCEPTANCE}
    ),
    TaskStatus.REVIEW: frozenset(
        {TaskStatus.DONE, TaskStatus.REWORK, TaskStatus.CANCELLED, TaskStatus.PENDING_ACCEPTANCE}
    ),
    TaskStatus.REWORK: frozenset(
        {TaskStatus.REVIEW, TaskStatus.CANCELLED, TaskStatus.PENDING_ACCEPTANCE}
    ),
    TaskStatus.REJECTED: frozenset({TaskStatus.PENDING_ACCEPTANCE, TaskStatus.CANCELLED}),
    TaskStatus.DONE: frozenset(),
    TaskStatus.CANCELLED: frozenset(),
}


def can_transition(src: TaskStatus | str, dst: TaskStatus | str) -> bool:
    return TaskStatus(dst) in TRANSITIONS[TaskStatus(src)]


class Priority(StrEnum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"


PRIORITY_LABELS: dict[Priority, str] = {
    Priority.LOW: "🟢 Низкий",
    Priority.NORMAL: "⚪️ Обычный",
    Priority.HIGH: "🟠 Высокий",
    Priority.URGENT: "🔴 Срочный",
}


class Role(StrEnum):
    OWNER = "owner"
    ADMIN = "admin"
    EMPLOYEE = "employee"


ROLE_LABELS = {Role.OWNER: "Главный администратор", Role.ADMIN: "Администратор", Role.EMPLOYEE: "Сотрудник"}


class UserStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    BLOCKED = "blocked"
    ARCHIVED = "archived"
    DECLINED = "declined"


USER_STATUS_LABELS = {
    UserStatus.PENDING: "ожидает подтверждения",
    UserStatus.ACTIVE: "активен",
    UserStatus.BLOCKED: "заблокирован",
    UserStatus.ARCHIVED: "архив",
    UserStatus.DECLINED: "запрос отклонён",
}


class Perm(StrEnum):
    CREATE_TASKS = "create_tasks"
    REVIEW_ALL = "review_all"
    MANAGE_ALL = "manage_all"
    VIEW_ALL = "view_all"
    MANAGE_USERS = "manage_users"
    SETTINGS = "settings"


PERM_LABELS = {
    Perm.CREATE_TASKS: "Создавать задачи",
    Perm.REVIEW_ALL: "Принимать любые задачи",
    Perm.MANAGE_ALL: "Управлять любыми задачами",
    Perm.VIEW_ALL: "Видеть все задачи и аналитику",
    Perm.MANAGE_USERS: "Управлять сотрудниками",
    Perm.SETTINGS: "Менять настройки",
}

DEFAULT_ADMIN_PERMS = [Perm.CREATE_TASKS.value]


def task_code(task_id: int) -> str:
    return f"BOL-{task_id:06d}"
