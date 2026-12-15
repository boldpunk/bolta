"""Меню команд Telegram: гостю — только /start и /lang, подключённому — полный список."""
from __future__ import annotations

import logging

from aiogram import Bot
from aiogram.types import BotCommand, BotCommandScopeChat

from bolta.db.models import User
from bolta.domain import permissions as P
from bolta.i18n import LANGS, _, use_lang

log = logging.getLogger(__name__)
_synced: set[int] = set()  # кому в этом процессе уже выставлен полный список


def guest_commands() -> list[BotCommand]:
    return [
        BotCommand(command="start", description=_("Начать / запросить доступ")),
        BotCommand(command="lang", description=_("Язык / Til")),
    ]


def full_commands() -> list[BotCommand]:
    return [
        BotCommand(command="menu", description=_("Главное меню")),
        BotCommand(command="new", description=_("Создать задачу")),
        BotCommand(command="cancel", description=_("Отменить текущее действие")),
        BotCommand(command="memo", description=_("Памятка сотрудника")),
        BotCommand(command="lang", description=_("Язык / Til")),
        BotCommand(command="help", description=_("Помощь")),
    ]


async def set_default_commands(bot: Bot) -> None:
    for lang in LANGS:
        with use_lang(lang):
            await bot.set_my_commands(guest_commands(), language_code=None if lang == "ru" else lang)


async def sync_user_commands(bot: Bot, user: User | None) -> None:
    """Подключённому пользователю — полный список в его чате; заблокированному — снова гостевой."""
    if user is None:
        return
    active = P.is_active(user)
    if active == (user.tg_id in _synced):
        return
    scope = BotCommandScopeChat(chat_id=user.tg_id)
    try:
        if active:
            with use_lang(user):
                await bot.set_my_commands(full_commands(), scope=scope)
            _synced.add(user.tg_id)
        else:
            await bot.delete_my_commands(scope=scope)
            _synced.discard(user.tg_id)
    except Exception as e:  # noqa: BLE001 — список команд не критичен
        log.warning("set_my_commands for %s failed: %s", user.tg_id, e)


def forget(tg_id: int) -> None:
    """Сменился язык — при следующем сообщении список выставится заново."""
    _synced.discard(tg_id)
