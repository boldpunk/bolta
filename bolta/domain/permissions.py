"""Проверка прав. Вызывается на сервере перед каждым действием, а не только при показе кнопок."""
from __future__ import annotations

from bolta.db.models import Task, User
from bolta.domain.statuses import Perm, Role, UserStatus
from bolta.i18n import _


class AccessDenied(Exception):
    def __init__(self, message: str = _("Недостаточно прав для этого действия.")):
        super().__init__(message)
        self.message = message


def is_active(user: User | None) -> bool:
    return user is not None and user.status == UserStatus.ACTIVE


def is_owner(user: User | None) -> bool:
    return is_active(user) and user.role == Role.OWNER


def is_admin(user: User | None) -> bool:
    return is_active(user) and user.role in (Role.OWNER, Role.ADMIN)


def has_perm(user: User | None, perm: Perm) -> bool:
    if not is_admin(user):
        return False
    if user.role == Role.OWNER:
        return True
    return perm.value in (user.perms or [])


def can_view_stats(user: User | None) -> bool:
    """Аналитика и недельные отчёты — только супер-админам."""
    return is_owner(user)


def can_assign_to(actor: User, target: User | None) -> bool:
    """Супер-админ ставит задачи кому угодно, менеджер — только обычным сотрудникам."""
    if not is_active(target) or not has_perm(actor, Perm.CREATE_TASKS):
        return False
    return is_owner(actor) or target.role == Role.EMPLOYEE


def can_view_task(user: User, task: Task) -> bool:
    if not is_active(user):
        return False
    return (
        has_perm(user, Perm.VIEW_ALL)
        or task.author_id == user.id
        or task.assignee_id == user.id
        or user.id in task.participant_ids
    )


def can_manage_task(user: User, task: Task) -> bool:
    """Отмена, переназначение, изменение срока, согласование переноса."""
    if not is_admin(user):
        return False
    return task.author_id == user.id or has_perm(user, Perm.MANAGE_ALL)


def can_review_task(user: User, task: Task, policy: str = "author") -> bool:
    if not is_admin(user):
        return False
    if task.assignee_id == user.id:
        return False  # нельзя принять собственную работу
    if has_perm(user, Perm.REVIEW_ALL):
        return True
    if policy == "any_admin":
        return True
    return task.author_id == user.id


def is_assignee(user: User, task: Task) -> bool:
    return is_active(user) and task.assignee_id == user.id


def is_member(user: User, task: Task) -> bool:
    return is_active(user) and (task.assignee_id == user.id or user.id in task.participant_ids)


def require(condition: bool, message: str = _("Недостаточно прав для этого действия.")) -> None:
    if not condition:
        raise AccessDenied(message)
