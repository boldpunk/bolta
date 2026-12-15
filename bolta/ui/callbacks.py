from __future__ import annotations

from aiogram.filters.callback_data import CallbackData


class TaskCb(CallbackData, prefix="t"):
    """Действие над задачей."""

    a: str  # action
    id: int
    x: str = ""  # аргумент


class ListCb(CallbackData, prefix="l"):
    scope: str
    page: int = 0
    x: str = ""


class DraftCb(CallbackData, prefix="d"):
    a: str
    id: int
    x: str = ""


class DlCb(CallbackData, prefix="dl"):
    """Выбор срока. ctx: accept | ext | draft | admin."""

    ctx: str
    id: int
    a: str  # quick | cal | day | time | manual | ok | back
    x: str = ""


class UserCb(CallbackData, prefix="u"):
    a: str
    id: int
    x: str = ""


class SetCb(CallbackData, prefix="s"):
    a: str
    x: str = ""


class StatCb(CallbackData, prefix="st"):
    a: str
    period: str = "30"
    x: str = ""


class LangCb(CallbackData, prefix="lg"):
    """Выбор языка интерфейса; then="start" — продолжить /start после выбора."""

    lang: str
    then: str = ""
