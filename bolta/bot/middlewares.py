from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.fsm.storage.base import BaseStorage, StorageKey
from aiogram.types import TelegramObject, Update
from sqlalchemy.exc import IntegrityError

from bolta.db.base import Database
from bolta.db.models import FsmRecord, ProcessedUpdate
from bolta.i18n import guess_lang, reset_lang, set_lang

log = logging.getLogger(__name__)


class DedupMiddleware(BaseMiddleware):
    """Повторная доставка того же update_id не обрабатывается дважды."""

    def __init__(self, db: Database):
        self.db = db

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        if isinstance(event, Update):
            try:
                async with self.db.session() as s:
                    s.add(ProcessedUpdate(update_id=event.update_id))
            except IntegrityError:
                log.info("duplicate update %s skipped", event.update_id)
                return None
        return await handler(event, data)


class UserLockMiddleware(BaseMiddleware):
    """Обрабатывать апдейты одного пользователя последовательно (альбомы, быстрые нажатия)."""

    def __init__(self, max_locks: int = 5000):
        self._locks: OrderedDict[int, asyncio.Lock] = OrderedDict()
        self._max = max_locks

    def _lock(self, uid: int) -> asyncio.Lock:
        lock = self._locks.get(uid)
        if lock is None:
            lock = self._locks[uid] = asyncio.Lock()
            while len(self._locks) > self._max:
                k, old = next(iter(self._locks.items()))
                if old.locked():
                    break
                self._locks.pop(k)
        else:
            self._locks.move_to_end(uid)
        return lock

    async def __call__(self, handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        user = data.get("event_from_user")
        if user is None:
            return await handler(event, data)
        async with self._lock(user.id):
            return await handler(event, data)


class DbMiddleware(BaseMiddleware):
    """Подставляет в обработчик db и текущего пользователя Bolta (или None)."""

    def __init__(self, db: Database):
        self.db = db

    async def __call__(self, handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        from bolta.services.users import get_by_tg, sync_profile

        data["db"] = self.db
        tg = data.get("event_from_user")
        user = None
        if tg is not None:
            async with self.db.session() as s:
                user = await get_by_tg(s, tg.id)
                if user is not None:
                    await sync_profile(user, tg)  # смена username не влияет на привязку
        data["me"] = user
        bot = data.get("bot")
        if bot is not None and user is not None:
            from bolta.bot.commands import sync_user_commands
            await sync_user_commands(bot, user)
        # язык ответа: выбранный пользователем, иначе — по языку Telegram
        token = set_lang(user.lang if user is not None and user.lang else guess_lang(getattr(tg, "language_code", None)))
        try:
            return await handler(event, data)
        finally:
            reset_lang(token)


class SqlStorage(BaseStorage):
    """FSM-состояния в БД — незавершённые диалоги переживают перезапуск."""

    def __init__(self, db: Database):
        self.db = db

    @staticmethod
    def _key(key: StorageKey) -> str:
        return f"{key.bot_id}:{key.chat_id}:{key.user_id}:{key.thread_id or 0}:{key.destiny}"

    async def set_state(self, key: StorageKey, state=None) -> None:
        value = state.state if hasattr(state, "state") else state
        async with self.db.session() as s:
            rec = await s.get(FsmRecord, self._key(key))
            if rec is None:
                s.add(FsmRecord(key=self._key(key), state=value, data={}))
            else:
                rec.state = value

    async def get_state(self, key: StorageKey) -> str | None:
        async with self.db.session() as s:
            rec = await s.get(FsmRecord, self._key(key))
            return rec.state if rec else None

    async def set_data(self, key: StorageKey, data) -> None:
        async with self.db.session() as s:
            rec = await s.get(FsmRecord, self._key(key))
            if rec is None:
                s.add(FsmRecord(key=self._key(key), state=None, data=dict(data)))
            else:
                rec.data = dict(data)

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        async with self.db.session() as s:
            rec = await s.get(FsmRecord, self._key(key))
            return dict(rec.data) if rec and rec.data else {}

    async def close(self) -> None:
        pass

