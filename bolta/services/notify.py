"""Outbox уведомлений и журнал событий."""
from __future__ import annotations

from typing import Any

from aiogram.types import InlineKeyboardMarkup, ReplyKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from bolta.db.models import Attachment, AuditEvent, Notification, Task, User
from bolta.domain.statuses import UserStatus


def media_item(a: Attachment) -> dict[str, Any]:
    return {"kind": a.kind, "file_id": a.file_id, "caption": a.caption, "file_name": a.file_name}


def dump_markup(markup: InlineKeyboardMarkup | ReplyKeyboardMarkup | None) -> dict[str, Any] | None:
    if markup is None:
        return None
    kind = "reply" if isinstance(markup, ReplyKeyboardMarkup) else "inline"
    return {"type": kind, "data": markup.model_dump(mode="json", exclude_none=True)}


def load_markup(data: dict[str, Any] | None) -> InlineKeyboardMarkup | ReplyKeyboardMarkup | None:
    if not data:
        return None
    cls = ReplyKeyboardMarkup if data.get("type") == "reply" else InlineKeyboardMarkup
    return cls.model_validate(data["data"])


def enqueue(
    session: AsyncSession,
    user: User | None,
    text: str,
    markup: InlineKeyboardMarkup | ReplyKeyboardMarkup | None = None,
    media: list[dict[str, Any]] | None = None,
) -> None:
    """Поставить сообщение в очередь. Отправка — фоновым воркером после коммита транзакции."""
    if user is None or user.status not in (UserStatus.ACTIVE, UserStatus.PENDING):
        return
    session.add(
        Notification(
            user_id=user.id,
            chat_id=user.tg_id,
            text=text,
            markup=dump_markup(markup),
            media=media or None,
        )
    )


def log_event(
    session: AsyncSession,
    type_: str,
    *,
    task: Task | None = None,
    actor: User | None = None,
    user_id: int | None = None,
    **data: Any,
) -> None:
    clean = {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in data.items() if v is not None}
    session.add(
        AuditEvent(
            task_id=task.id if task else None,
            actor_id=actor.id if actor else None,
            user_id=user_id,
            type=type_,
            data=clean,
        )
    )
