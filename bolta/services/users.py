"""Сотрудники: регистрация, активация, приглашения, блокировка."""
from __future__ import annotations

import secrets
from datetime import timedelta

from aiogram.types import User as TgUser
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bolta.config import get_config
from bolta.db.models import Invite, Task, User
from bolta.domain import permissions as P
from bolta.domain.statuses import DEFAULT_ADMIN_PERMS, OPEN_STATUSES, Perm, Role, UserStatus
from bolta.domain.timeutil import utcnow
from bolta.i18n import _, use_lang
from bolta.services.notify import enqueue, log_event
from bolta.ui import keyboards as K
from bolta.ui.render import h

INVITE_TTL = timedelta(hours=48)


async def get_by_tg(session: AsyncSession, tg_id: int) -> User | None:
    return await session.scalar(select(User).where(User.tg_id == tg_id))


async def sync_profile(user: User, tg: TgUser) -> None:
    """Обновить справочные поля Telegram. Привязка идёт по tg_id, username не влияет."""
    full = " ".join(x for x in [tg.first_name, tg.last_name] if x) or None
    if user.tg_username != tg.username:
        user.tg_username = tg.username
    if user.tg_name != full:
        user.tg_name = full


async def register(session: AsyncSession, tg: TgUser) -> tuple[User, bool]:
    """Вернуть (пользователь, создан_ли). Владельцы из OWNER_IDS активируются сразу."""
    user = await get_by_tg(session, tg.id)
    created = False
    if user is None:
        user = User(tg_id=tg.id, status=UserStatus.PENDING, role=Role.EMPLOYEE, perms=[])
        session.add(user)
        created = True
    await sync_profile(user, tg)
    if tg.id in get_config().owner_ids and (user.role != Role.OWNER or user.status != UserStatus.ACTIVE):
        user.role = Role.OWNER
        user.status = UserStatus.ACTIVE
        user.activated_at = user.activated_at or utcnow()
        user.display_name = user.display_name or user.tg_name
    await session.flush()
    return user, created


async def user_managers(session: AsyncSession) -> list[User]:
    users = (await session.scalars(
        select(User).where(User.status == UserStatus.ACTIVE, User.role.in_([Role.OWNER, Role.ADMIN]))
    )).all()
    return [u for u in users if P.has_perm(u, Perm.MANAGE_USERS)]


async def owners(session: AsyncSession) -> list[User]:
    return list((await session.scalars(
        select(User).where(User.status == UserStatus.ACTIVE, User.role == Role.OWNER)
    )).all())


async def notify_access_request(session: AsyncSession, user: User) -> None:
    """Заявки на доступ видят и решают только супер-админы."""
    for m in await owners(session):
        with use_lang(m):
            text = (
                _("🆕 <b>Запрос на доступ к Bolta</b>\n{0}", h(user.tg_name) or _('Без имени'))
                + (f" (@{h(user.tg_username)})" if user.tg_username else "")
                + f"\nTelegram ID: <code>{user.tg_id}</code>"
            )
            enqueue(session, m, text, K.pending_user_kb(user.id))


async def activate(session: AsyncSession, actor: User, user: User, display_name: str,
                   position: str | None, department: str | None, role: str = Role.EMPLOYEE) -> None:
    P.require(P.is_owner(actor), _("Подтверждать доступ и выбирать роль может только супер-админ."))
    user.display_name = display_name.strip()[:128]
    user.position = (position or "").strip()[:128] or None
    user.department = (department or "").strip()[:128] or None
    user.role = role
    if role == Role.ADMIN and not user.perms:
        user.perms = list(DEFAULT_ADMIN_PERMS)
    user.status = UserStatus.ACTIVE
    user.activated_at = utcnow()
    user.activated_by_id = actor.id
    log_event(session, "user_activated", actor=actor, user_id=user.id, name=user.display_name)
    with use_lang(user):
        enqueue(session, user, _("✅ Доступ открыт. Вы в системе как <b>{0}</b>.", h(user.display_name)),
                K.menu_for(user))


async def decline(session: AsyncSession, actor: User, user: User) -> None:
    P.require(P.is_owner(actor), _("Подтверждать доступ и выбирать роль может только супер-админ."))
    if user.status != UserStatus.PENDING:
        return
    with use_lang(user):
        enqueue(session, user, _("Запрос на доступ отклонён администратором."))
    user.status = UserStatus.DECLINED
    log_event(session, "user_declined", actor=actor, user_id=user.id)


async def set_status(session: AsyncSession, actor: User, user: User, status: UserStatus) -> None:
    P.require(P.has_perm(actor, Perm.MANAGE_USERS))
    P.require(user.role != Role.OWNER or P.is_owner(actor), _("Нельзя изменить супер-админа."))
    P.require(user.id != actor.id, _("Нельзя изменить собственный статус."))
    if user.role == Role.ADMIN:
        P.require(P.is_owner(actor), _("Менеджерами управляет супер-админ."))
    old = user.status
    user.status = status
    log_event(session, "user_status", actor=actor, user_id=user.id, old=old, new=status.value)
    if status == UserStatus.ACTIVE:
        with use_lang(user):
            enqueue(session, user, _("✅ Ваш доступ к Bolta восстановлен."), K.menu_for(user))


async def set_role(session: AsyncSession, actor: User, user: User, role: Role) -> None:
    P.require(P.is_owner(actor), _("Роли назначает супер-админ."))
    P.require(user.id != actor.id, _("Нельзя изменить собственную роль."))
    P.require(user.tg_id not in get_config().owner_ids, _("Этот супер-админ задан в настройках сервера (OWNER_IDS)."))
    user.role = role
    if role == Role.ADMIN and not user.perms:
        user.perms = list(DEFAULT_ADMIN_PERMS)
    log_event(session, "user_role", actor=actor, user_id=user.id, role=role.value)


async def toggle_perm(session: AsyncSession, actor: User, user: User, perm: Perm) -> None:
    P.require(P.is_owner(actor), _("Права назначает супер-админ."))
    perms = set(user.perms or [])
    perms ^= {perm.value}
    user.perms = sorted(perms)
    log_event(session, "user_perms", actor=actor, user_id=user.id, perms=user.perms)


async def create_invite(session: AsyncSession, actor: User, display_name: str | None) -> Invite:
    P.require(P.is_owner(actor), _("Приглашения создаёт только супер-админ."))
    inv = Invite(
        token=secrets.token_urlsafe(16),
        created_by_id=actor.id,
        display_name=(display_name or "").strip()[:128] or None,
        expires_at=utcnow() + INVITE_TTL,
    )
    session.add(inv)
    await session.flush()
    log_event(session, "invite_created", actor=actor, invite=inv.id)
    return inv


async def use_invite(session: AsyncSession, user: User, token: str) -> tuple[bool, str]:
    """Одноразовое приглашение со сроком действия."""
    inv = await session.scalar(select(Invite).where(Invite.token == token).with_for_update())
    if inv is None:
        return False, _("Приглашение не найдено.")
    if inv.used_at is not None:
        return False, _("Приглашение уже использовано.")
    if inv.expires_at < utcnow():
        return False, _("Срок действия приглашения истёк.")
    if user.status == UserStatus.ACTIVE:
        return False, _("Вы уже подключены.")
    if user.status == UserStatus.BLOCKED:
        return False, _("Доступ заблокирован администратором.")
    inv.used_at = utcnow()
    inv.used_by_id = user.id
    user.status = UserStatus.ACTIVE
    user.role = inv.role
    user.display_name = inv.display_name or user.display_name or user.tg_name
    user.activated_at = utcnow()
    user.activated_by_id = inv.created_by_id
    log_event(session, "user_activated", actor=None, user_id=user.id, invite=inv.id, name=user.display_name)
    creator = await session.get(User, inv.created_by_id)
    with use_lang(creator):
        enqueue(session, creator, _("✅ {0} подключился по приглашению.", h(user.name)))
    return True, _("Приглашение принято.")


async def active_users(session: AsyncSession, exclude: set[int] | None = None, *,
                       assignable_by: User | None = None) -> list[User]:
    """Активные пользователи; с assignable_by — только те, кому этот человек может поставить задачу."""
    users = (await session.scalars(
        select(User).where(User.status == UserStatus.ACTIVE).order_by(User.display_name)
    )).all()
    users = [u for u in users if not exclude or u.id not in exclude]
    if assignable_by is not None:
        users = [u for u in users if P.can_assign_to(assignable_by, u)]
    return users


async def open_tasks_of(session: AsyncSession, user_id: int) -> list[Task]:
    return list((await session.scalars(
        select(Task).where(Task.assignee_id == user_id, Task.status.in_([s.value for s in OPEN_STATUSES]))
    )).unique().all())
