"""Админ-настройки, хранятся в таблице settings (ключ → JSON)."""
from __future__ import annotations

import copy
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bolta.config import get_config
from bolta.db.models import Setting

DEFAULT_CATEGORIES = ["Производство", "Замер", "Доставка", "Монтаж", "Закупка", "Офис", "Другое"]

DEFAULTS: dict[str, Any] = {
    "timezone": None,  # None → DEFAULT_TIMEZONE из окружения
    # Включённые напоминания до дедлайна
    "reminders": {"h24": True, "h3": False, "h1": True},
    # Повтор напоминаний после просрочки, часов (0 — выкл.)
    "overdue_repeat_hours": 24,
    # Уведомлять администратора о просрочке
    "notify_admin_overdue": True,
    # Напоминать о непринятой задаче через N часов (0 — выкл.), не более accept_nag_max раз
    "accept_nag_hours": 4,
    "accept_nag_max": 3,
    # Тихие часы (локальное время) — напоминания переносятся на их окончание
    "quiet_hours": {"start": "22:00", "end": "08:00"},
    "categories": DEFAULT_CATEGORIES,
    # Категории, для которых фото/видео при сдаче обязательно (по умолчанию — ни для каких)
    "media_required_categories": [],
    # Кто принимает результат: author — автор задачи и админы с правом «Принимать любые задачи»
    "review_policy": "author",
    # Ежедневная сводка руководителю (локальное время) или None
    "daily_report_time": "09:00",
    "daily_report_last": None,
    # Недельный отчёт: день недели (0 — понедельник) в то же время, что и ежедневная сводка; None — выкл.
    "weekly_report_day": 0,
    "weekly_report_last": None,
    # ИИ (OpenAI): голос → текст, понимание задач и команд, выводы в сводках
    "ai_enabled": True,
    "ai_summaries": True,
}

REMINDER_LABELS = {"h24": "за 24 часа", "h3": "за 3 часа", "h1": "за 1 час"}
REMINDER_OFFSETS_H = {"h24": 24, "h3": 3, "h1": 1}


async def get_setting(session: AsyncSession, key: str) -> Any:
    row = await session.get(Setting, key)
    if row is None:
        return copy.deepcopy(DEFAULTS.get(key))
    return row.value


async def set_setting(session: AsyncSession, key: str, value: Any) -> None:
    row = await session.get(Setting, key)
    if row is None:
        session.add(Setting(key=key, value=value))
    else:
        row.value = value


async def get_all(session: AsyncSession) -> dict[str, Any]:
    result = copy.deepcopy(DEFAULTS)
    for row in (await session.execute(select(Setting))).scalars():
        result[row.key] = row.value
    return result


async def get_timezone_name(session: AsyncSession) -> str:
    return (await get_setting(session, "timezone")) or get_config().default_timezone


async def ai_on(session: AsyncSession) -> bool:
    """ИИ разрешён и окружением (AI_DISABLED), и настройкой администратора."""
    return not get_config().ai_disabled and bool(await get_setting(session, "ai_enabled"))
