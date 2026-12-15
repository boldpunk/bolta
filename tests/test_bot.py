"""Сквозной сценарий через диспетчер aiogram с подменённым Telegram API."""
from __future__ import annotations

import itertools
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import TelegramMethod
from aiogram.types import CallbackQuery, Chat, Message, PhotoSize, Update
from aiogram.types import User as TgUser
from sqlalchemy import select

from bolta.__main__ import build_dispatcher
from bolta.db.base import Database
from bolta.db.models import Task, User
from bolta.domain.statuses import TaskStatus, UserStatus
from bolta.scheduler import deliver_pending
from bolta.services.settings import set_setting
from bolta.ui.callbacks import DlCb, DraftCb, TaskCb, UserCb

BOT_ID = 42


class MockSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls: list[TelegramMethod] = []
        self._ids = itertools.count(1000)

    def _msg(self, chat_id, text=None):
        return Message(message_id=next(self._ids), date=datetime.now(UTC),
                       chat=Chat(id=chat_id, type="private"), text=text)

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        name = type(method).__name__
        if name == "GetMe":
            return TgUser(id=BOT_ID, is_bot=True, first_name="Bolta", username="bolta_test_bot")
        if name == "SendMediaGroup":
            return [self._msg(method.chat_id) for _ in method.media]
        if name.startswith("Send") or name.startswith("Edit"):
            return self._msg(getattr(method, "chat_id", 0) or 0, getattr(method, "text", None))
        return True

    async def close(self):
        pass

    async def stream_content(self, *a, **kw):  # pragma: no cover
        yield b""

    def texts(self, chat_id=None):
        return [c.text for c in self.calls
                if type(c).__name__ in ("SendMessage", "EditMessageText") and (chat_id is None or c.chat_id == chat_id)]


class Harness:
    def __init__(self, db):
        self.db = db
        self.session = MockSession()
        self.bot = Bot("42:TEST", session=self.session)
        self.dp = build_dispatcher(db)
        self._upd = itertools.count(1)

    def user(self, tg_id, name, username=None):
        return TgUser(id=tg_id, is_bot=False, first_name=name, username=username)

    async def send(self, user: TgUser, text=None, photo=None, update_id=None):
        msg = Message(message_id=next(self._upd) + 500, date=datetime.now(UTC),
                      chat=Chat(id=user.id, type="private"), from_user=user, text=text,
                      photo=[PhotoSize(file_id=photo, file_unique_id=photo + "u", width=10, height=10)] if photo else None,
                      entities=None)
        upd = Update(update_id=update_id or next(self._upd), message=msg)
        await self.dp.feed_update(self.bot, upd)
        return upd

    async def press(self, user: TgUser, data):
        cq = CallbackQuery(id=str(next(self._upd)), from_user=user, chat_instance="ci", data=data.pack(),
                           message=Message(message_id=1, date=datetime.now(UTC), chat=Chat(id=user.id, type="private"),
                                           text="card"))
        await self.dp.feed_update(self.bot, Update(update_id=next(self._upd), callback_query=cq))

    async def flush_outbox(self):
        await deliver_pending(self.db, self.bot)

    def last_text(self, chat_id):
        t = self.session.texts(chat_id)
        return t[-1] if t else ""

    def alerts(self):
        return [c.text for c in self.session.calls if type(c).__name__ == "AnswerCallbackQuery" and c.text]


# Роутеры aiogram подключаются к диспетчеру один раз за процесс, поэтому
# диспетчер и база — общие для всех тестов модуля.
pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def h(tmp_path_factory):
    db = Database(f"sqlite+aiosqlite:///{tmp_path_factory.mktemp('bot') / 'bot.db'}")
    await db.init()
    async with db.session() as s:
        await set_setting(s, "quiet_hours", None)
    yield Harness(db)
    await db.close()


async def test_end_to_end(h: Harness):
    owner = h.user(1000, "Шеф")
    sabina = h.user(5000, "Сабина", "sabina")

    await h.send(owner, "/start")
    assert "Здравствуйте" in h.last_text(1000)

    # регистрация сотрудника
    await h.send(sabina, "/start")
    assert "отправлен администратору" in h.last_text(5000)
    await h.flush_outbox()
    assert "Запрос на доступ" in h.last_text(1000)
    async with h.db.session() as s:
        sab = await s.scalar(select(User).where(User.tg_id == 5000))
        assert sab.status == UserStatus.PENDING
    # неактивированный не видит задач
    await h.send(sabina, "📌 Мои задачи")
    assert "не активирован" in h.last_text(5000)

    await h.press(owner, UserCb(a="activate", id=sab.id))
    await h.send(owner, "Сабина — замеры")
    await h.send(owner, "Замерщик")
    await h.press(owner, UserCb(a="act_skip", id=0))
    await h.press(owner, UserCb(a="act_role", id=0, x="employee"))
    assert "активирован" in h.last_text(1000)
    async with h.db.session() as s:
        sab = await s.get(User, sab.id)
        assert sab.status == UserStatus.ACTIVE and sab.display_name == "Сабина — замеры" and sab.position == "Замерщик"
    await h.flush_outbox()
    assert "Доступ открыт" in h.last_text(5000)

    # создание задачи свободным сообщением + фото
    await h.send(owner, "Завтра замерить кухню у клиента. Взять лазерную рулетку")
    assert "Создаю задачу" in h.last_text(1000)
    await h.send(owner, photo="KITCHEN")
    await h.press(owner, TaskCb(a="c_done", id=0))
    assert "Выберите ответственного" in h.last_text(1000)
    async with h.db.session() as s:
        draft = await s.scalar(select(Task).where(Task.status == TaskStatus.DRAFT))
    await h.press(owner, DraftCb(a="set_assignee", id=draft.id, x=str(sab.id)))
    assert "Предпросмотр" in h.last_text(1000) and "Сабина" in h.last_text(1000)
    await h.press(owner, DraftCb(a="set_prio", id=draft.id, x="high"))
    await h.press(owner, DraftCb(a="send", id=draft.id))
    assert "отправлена" in h.last_text(1000)
    tid = draft.id

    h.session.calls.clear()
    await h.flush_outbox()
    kinds = [type(c).__name__ for c in h.session.calls if getattr(c, "chat_id", None) == 5000]
    assert kinds == ["SendPhoto", "SendMessage"]
    assert "Новая задача" in h.last_text(5000) and "замерить кухню" in h.last_text(5000)

    # сотрудник принимает и выбирает «завтра 18:00»
    await h.press(sabina, TaskCb(a="accept", id=tid))
    assert "Укажите срок" in h.last_text(5000)
    await h.press(sabina, DlCb(ctx="accept", id=tid, a="quick", x="tomorrow"))
    assert "Подтвердить" in h.last_text(5000)
    async with h.db.session() as s:
        assert (await s.get(Task, tid)).status == TaskStatus.PENDING_ACCEPTANCE  # до подтверждения ничего не меняется
    # кнопка подтверждения несёт UTC-метку
    confirm = [c for c in h.session.calls if type(c).__name__ == "EditMessageText"][-1]
    ok_data = confirm.reply_markup.inline_keyboard[0][0].callback_data
    await h.dp.feed_update(h.bot, Update(update_id=9000, callback_query=CallbackQuery(
        id="x1", from_user=sabina, chat_instance="ci", data=ok_data,
        message=Message(message_id=1, date=datetime.now(UTC), chat=Chat(id=5000, type="private"), text="c"))))
    async with h.db.session() as s:
        t = await s.get(Task, tid)
        assert t.status == TaskStatus.IN_PROGRESS and t.deadline is not None

    # отправка на проверку: сначала без фото нельзя
    await h.press(sabina, TaskCb(a="submit", id=tid))
    await h.send(sabina, "Готово")
    await h.press(sabina, TaskCb(a="c_done", id=0))
    assert any("фото или видео" in a for a in h.alerts())
    await h.send(sabina, photo="RESULT1")
    await h.send(sabina, photo="RESULT2")
    await h.press(sabina, TaskCb(a="c_done", id=0))
    assert "версия 1" in h.last_text(5000)

    h.session.calls.clear()
    await h.flush_outbox()
    owner_calls = [type(c).__name__ for c in h.session.calls if getattr(c, "chat_id", None) == 1000]
    assert "SendMediaGroup" in owner_calls

    # сотрудник не может принять собственную работу
    await h.press(sabina, TaskCb(a="approve", id=tid))
    async with h.db.session() as s:
        assert (await s.get(Task, tid)).status == TaskStatus.REVIEW
    await h.press(owner, TaskCb(a="approve", id=tid))
    async with h.db.session() as s:
        assert (await s.get(Task, tid)).status == TaskStatus.DONE

    # смена username не рвёт привязку
    sabina_new = h.user(5000, "Сабина", "sabina_new")
    await h.send(sabina_new, "📌 Мои задачи")
    async with h.db.session() as s:
        u = await s.scalar(select(User).where(User.tg_id == 5000))
        assert u.id == sab.id and u.tg_username == "sabina_new" and u.display_name == "Сабина — замеры"

    # история
    await h.press(owner, TaskCb(a="history", id=tid))
    hist = h.last_text(1000)
    assert "Работа принята" in hist and "Отправлена на проверку" in hist


async def test_duplicate_update_ignored(h: Harness):
    owner = h.user(1000, "Шеф")
    await h.send(owner, "/start", update_id=777)
    n = len(h.session.calls)
    await h.send(owner, "/start", update_id=777)
    assert len(h.session.calls) == n


async def test_stats_and_settings_screens(h: Harness):
    owner = h.user(1000, "Шеф")
    await h.send(owner, "/start")
    await h.send(owner, "📊 Аналитика")
    assert "Аналитика за 30 дней" in h.last_text(1000)
    await h.send(owner, "⚙️ Настройки")
    assert "Часовой пояс" in h.last_text(1000)
    await h.send(owner, "👥 Сотрудники")
    assert "Сотрудники" in h.last_text(1000)
    await h.send(owner, "⏰ Просроченные")
    assert "Просроченные" in h.last_text(1000)
