"""Сквозной сценарий через диспетчер aiogram с подменённым Telegram API."""
from __future__ import annotations

import itertools
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import TelegramMethod
from aiogram.types import CallbackQuery, Chat, File, Message, PhotoSize, Sticker, Update, Voice
from aiogram.types import User as TgUser
from sqlalchemy import select

from bolta.__main__ import build_dispatcher
from bolta.db.models import Task, User
from bolta.domain.statuses import TaskStatus, UserStatus
from bolta.scheduler import deliver_pending
from bolta.services.settings import set_setting
from bolta.ui.callbacks import DlCb, DraftCb, LangCb, TaskCb, UserCb
from tests.conftest import make_db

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
            return [self._msg(method.chat_id).as_(bot) for _ in method.media]
        if name == "SendSticker":
            m = self._msg(method.chat_id)
            m = m.model_copy(update={"sticker": Sticker(file_id="STICKER_FID", file_unique_id="s", type="regular",
                                                        width=512, height=195, is_animated=False, is_video=False)})
            return m.as_(bot)
        if name == "GetFile":
            return File(file_id=method.file_id, file_unique_id="u", file_path="voice/file.oga")
        if name.startswith("Send") or name.startswith("Edit"):
            return self._msg(getattr(method, "chat_id", 0) or 0, getattr(method, "text", None)).as_(bot)
        return True

    async def close(self):
        pass

    async def stream_content(self, *a, **kw):  # pragma: no cover
        yield b""

    def texts(self, chat_id=None):
        return [c.text if hasattr(c, "text") else c.caption for c in self.calls
                if type(c).__name__ in ("SendMessage", "EditMessageText", "SendPhoto")
                and (chat_id is None or c.chat_id == chat_id)]


class Harness:
    def __init__(self, db):
        self.db = db
        self.session = MockSession()
        self.bot = Bot("42:TEST", session=self.session)
        self.dp = build_dispatcher(db)
        self._upd = itertools.count(1)

    def user(self, tg_id, name, username=None):
        return TgUser(id=tg_id, is_bot=False, first_name=name, username=username)

    async def send(self, user: TgUser, text=None, photo=None, update_id=None, voice=None):
        msg = Message(message_id=next(self._upd) + 500, date=datetime.now(UTC),
                      chat=Chat(id=user.id, type="private"), from_user=user, text=text,
                      photo=[PhotoSize(file_id=photo, file_unique_id=photo + "u", width=10, height=10)] if photo else None,
                      voice=Voice(file_id=voice, file_unique_id=voice + "u", duration=4) if voice else None,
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
    db = await make_db(tmp_path_factory.mktemp("bot"))
    async with db.session() as s:
        await set_setting(s, "quiet_hours", None)
    yield Harness(db)
    await db.close()


async def test_end_to_end(h: Harness):
    owner = h.user(1000, "Шеф")
    sabina = h.user(5000, "Сабина", "sabina")

    await h.send(owner, "/start")
    assert "Выберите язык" in h.last_text(1000)  # первый вход — выбор языка
    await h.press(owner, LangCb(lang="ru", then="start"))
    assert "Здравствуйте" in h.last_text(1000)

    # регистрация сотрудника
    await h.send(sabina, "/start")
    await h.press(sabina, LangCb(lang="ru", then="start"))
    assert "отправлена супер-админу" in h.last_text(5000)
    await h.flush_outbox()
    assert "Запрос на доступ" in h.last_text(1000)
    async with h.db.session() as s:
        sab = await s.scalar(select(User).where(User.tg_id == 5000))
        assert sab.status == UserStatus.PENDING
    # неактивированный не видит задач
    await h.send(sabina, "📌 Мои задачи")
    assert "не подтверждён" in h.last_text(5000)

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

    # отправка на проверку: пустую нельзя, фото — по желанию
    await h.press(sabina, TaskCb(a="submit", id=tid))
    assert "по желанию" in h.last_text(5000)
    await h.press(sabina, TaskCb(a="c_done", id=0))
    assert any("Опишите результат" in a for a in h.alerts())
    await h.send(sabina, "Готово")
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
    h.session.calls.clear()
    await h.press(owner, TaskCb(a="approve", id=tid))
    async with h.db.session() as s:
        assert (await s.get(Task, tid)).status == TaskStatus.DONE
    # стикер «chopildi» — проверяющему сразу после подтверждения, исполнителю — после карточки
    owner_calls = [type(c).__name__ for c in h.session.calls if getattr(c, "chat_id", None) == 1000]
    assert owner_calls[-2:] == ["SendMessage", "SendSticker"]
    first = [c for c in h.session.calls if type(c).__name__ == "SendSticker"][0]
    assert first.sticker.path.name == "done_sticker.webp" and first.sticker.path.exists()
    h.session.calls.clear()
    await h.flush_outbox()
    sab_calls = [c for c in h.session.calls if getattr(c, "chat_id", None) == 5000]
    assert [type(c).__name__ for c in sab_calls] == ["SendMessage", "SendSticker"]
    assert "Работа принята" in sab_calls[0].text and sab_calls[1].sticker == "STICKER_FID"  # уже без загрузки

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


async def test_rename_and_give_task_from_card(h: Harness):
    owner = h.user(1000, "Шеф")
    sabina = h.user(5000, "Сабина", "sabina")
    sab_id = await _uid(h, 5000)
    owner_id = await _uid(h, 1000)

    # переименование сотрудника из карточки
    await h.press(owner, UserCb(a="card", id=sab_id))
    card = h.session.calls[-1]
    labels = [b.text for row in card.reply_markup.inline_keyboard for b in row]
    assert "📝 Дать задачу" in labels and "✏️ Имя" in labels
    await h.press(owner, UserCb(a="ed_name", id=sab_id))
    assert "сейчас: «Сабина — замеры»" in h.last_text(1000)
    await h.send(owner, "Сабина Каримова")
    assert any("Имя изменено" in t for t in h.session.texts(1000)[-3:])
    async with h.db.session() as s:
        assert (await s.get(User, sab_id)).display_name == "Сабина Каримова"

    # владелец может переименовать и себя
    await h.press(owner, UserCb(a="ed_name", id=owner_id))
    await h.send(owner, "Директор")
    async with h.db.session() as s:
        assert (await s.get(User, owner_id)).display_name == "Директор"

    # сотрудник без прав не может переименовывать
    await h.press(sabina, UserCb(a="ed_name", id=owner_id))
    async with h.db.session() as s:
        assert (await s.get(User, owner_id)).display_name == "Директор"

    # «Дать задачу»: исполнитель уже выбран, после «Готово» — сразу предпросмотр
    await h.press(owner, UserCb(a="give", id=sab_id))
    assert "Новая задача для <b>Сабина Каримова</b>" in h.last_text(1000)
    await h.send(owner, "Проверить фасады на складе")
    await h.press(owner, TaskCb(a="c_done", id=0))
    hub = h.last_text(1000)
    assert "Предпросмотр" in hub and "Сабина Каримова" in hub
    async with h.db.session() as s:
        d = await s.scalar(select(Task).where(Task.status == TaskStatus.DRAFT).order_by(Task.id.desc()))
        assert d.assignee_id == sab_id and "фасады" in d.description
    await h.press(owner, DraftCb(a="send", id=d.id))
    async with h.db.session() as s:
        assert (await s.get(Task, d.id)).status == TaskStatus.PENDING_ACCEPTANCE

    # вернуть имена для следующих тестов
    async with h.db.session() as s:
        (await s.get(User, sab_id)).display_name = "Сабина — замеры"
        (await s.get(User, owner_id)).display_name = "Шеф"


async def test_uzbek_interface(h: Harness):
    """Сотрудник выбирает узбекский: меню, кнопки и уведомления — по-узбекски, у руководителя — по-русски."""
    owner = h.user(1000, "Шеф")
    bobur = h.user(7000, "Bobur", "bobur")
    await h.send(bobur, "/start")
    await h.press(bobur, LangCb(lang="uz", then="start"))
    assert "arizangiz super-adminga yuborildi" in h.last_text(7000)
    await h.flush_outbox()
    assert "Запрос на доступ" in h.last_text(1000)  # руководителю — на его языке
    bob_id = await _uid(h, 7000)
    await h.press(owner, UserCb(a="activate", id=bob_id))
    await h.send(owner, "Бобур — доставка")
    await h.press(owner, UserCb(a="act_skip", id=0))
    await h.press(owner, UserCb(a="act_skip", id=0))
    await h.press(owner, UserCb(a="act_role", id=0, x="employee"))
    h.session.calls.clear()
    await h.flush_outbox()
    welcome = [c for c in h.session.calls if getattr(c, "chat_id", None) == 7000][-1]
    assert "Kirish ochildi" in welcome.text
    labels = [b.text for row in welcome.reply_markup.keyboard for b in row]
    assert "📌 Mening vazifalarim" in labels

    # кнопка меню на узбекском работает
    await h.send(bobur, "📌 Mening vazifalarim")
    assert "Mening vazifalarim" in h.last_text(7000)

    # задача от русскоязычного руководителя приходит по-узбекски
    await h.press(owner, UserCb(a="give", id=bob_id))
    assert "Новая задача для" in h.last_text(1000)
    await h.send(owner, "Отвезти фасады клиенту")
    await h.press(owner, TaskCb(a="c_done", id=0))
    async with h.db.session() as s:
        d = await s.scalar(select(Task).where(Task.status == TaskStatus.DRAFT).order_by(Task.id.desc()))
    await h.press(owner, DraftCb(a="send", id=d.id))
    h.session.calls.clear()
    await h.flush_outbox()
    card = [c for c in h.session.calls if getattr(c, "chat_id", None) == 7000][-1]
    assert "📨 Yangi vazifa" in card.text and "Qabul qilinishini kutmoqda" in card.text
    buttons = [b.text for row in card.reply_markup.inline_keyboard for b in row]
    assert "✅ Vazifani qabul qilish" in buttons

    # сотрудник принимает задачу — подсказка и срок по-узбекски
    await h.press(bobur, TaskCb(a="accept", id=d.id))
    assert "Bajarish muddatini ko'rsating" in h.last_text(7000)
    await h.send(bobur, "2 kun")
    assert "Tasdiqlaysizmi?" in h.last_text(7000)
    await h.press(bobur, DlCb(ctx="accept", id=d.id, a="cancel"))

    # смена языка через /lang
    await h.send(bobur, "/lang")
    await h.press(bobur, LangCb(lang="ru"))
    assert "Меню" in h.last_text(7000)
    async with h.db.session() as s:
        assert (await s.get(User, bob_id)).lang == "ru"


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


# --- ИИ (OpenAI подменён) ---------------------------------------------------------------


@pytest.fixture
def ai(monkeypatch):
    """Включить ИИ и подменить OpenAI: answers — очередь ответов chat_json, transcripts — расшифровок."""
    from bolta.config import get_config
    from bolta.services import ai as AI
    from bolta.services import stt

    monkeypatch.setattr(get_config(), "ai_disabled", False)
    state = {"answers": [], "transcripts": [], "prompts": []}

    async def fake_chat_json(system, user, name, schema):
        state["prompts"].append(user)
        return state["answers"].pop(0)

    async def fake_transcribe(audio, filename="voice.ogg", prompt=""):
        state["stt_prompt"] = prompt
        return state["transcripts"].pop(0)

    monkeypatch.setattr(AI, "chat_json", fake_chat_json)
    monkeypatch.setattr(stt, "transcribe", fake_transcribe)
    return state


def intent(name, task=None, **kw):
    base = {"intent": name, "task": task, "employee_id": None, "task_ref": None, "new_deadline_phrase": None,
            "new_deadline_iso": None, "period_days": None, "reason": None, "clarification": None}
    base.update(kw)
    return base


async def _uid(h, tg_id):
    async with h.db.session() as s:
        return (await s.scalar(select(User).where(User.tg_id == tg_id))).id


async def test_voice_task_creation(h: Harness, ai):
    owner = h.user(1000, "Шеф")
    sab_id = await _uid(h, 5000)
    ai["transcripts"].append("Сабине до завтра замерить шкаф, проверить стены и отправить мне фотографии")
    ai["answers"].append(intent("create_task", {
        "title": "Замер шкафа", "assignee_ids": [sab_id], "unresolved_assignees": [],
        "deadline_phrase": "до завтра", "deadline_iso": None, "time_specified": False, "priority": None,
        "category": "Замер", "checklist": ["замерить шкаф", "проверить стены"],
        "result_criteria": "фотографии замера", "location": None}))
    await h.send(owner, voice="VOICE1")
    hub = h.last_text(1000)
    assert "Распознал задачу" in hub and "Замер шкафа" in hub and "Сабина" in hub
    assert "Время срока не названо" in hub
    # имена сотрудников передаются в распознавание и в разбор
    assert "Сабина" in ai["stt_prompt"] and f"id={sab_id}" in ai["prompts"][-1]
    async with h.db.session() as s:
        d = await s.scalar(select(Task).where(Task.status == TaskStatus.DRAFT).order_by(Task.id.desc()))
        assert d.assignee_id == sab_id and d.category == "Замер" and "☐ проверить стены" in d.criteria
        assert d.desired_deadline is not None and "замерить шкаф" in d.description
        from bolta.services.tasks import draft_attachments
        atts = await draft_attachments(s, d.id)
        assert atts[0].kind == "voice" and atts[0].transcript.startswith("Сабине")
    # ничего не отправлено без подтверждения
    await h.press(owner, DraftCb(a="drop", id=d.id))


async def test_ambiguous_assignee_asks(h: Harness, ai):
    owner = h.user(1000, "Шеф")
    ai["answers"].append(intent("create_task", {
        "title": "Покраска фасадов", "assignee_ids": [], "unresolved_assignees": ["Рустам"],
        "deadline_phrase": None, "deadline_iso": None, "time_specified": False, "priority": "urgent",
        "category": None, "checklist": [], "result_criteria": None, "location": None}))
    await h.send(owner, "Рустаму срочно покрасить фасады")
    texts = h.session.texts(1000)
    assert "Рустам" in texts[-2] and "Выберите ответственного" in texts[-1]
    async with h.db.session() as s:
        d = await s.scalar(select(Task).where(Task.status == TaskStatus.DRAFT).order_by(Task.id.desc()))
        assert d.assignee_id is None and d.priority == "urgent"
    await h.press(owner, DraftCb(a="drop", id=d.id))


async def test_nl_commands(h: Harness, ai):
    from datetime import timedelta

    from bolta.domain.timeutil import utcnow
    from bolta.services import tasks as T

    owner = h.user(1000, "Шеф")
    ai["answers"].append(intent("list_overdue"))
    await h.send(owner, "Покажи просроченные задачи")
    assert "Просроченные" in h.last_text(1000)

    sab_id = await _uid(h, 5000)
    ai["answers"].append(intent("employee_tasks", employee_id=sab_id))
    await h.send(owner, "Какие задачи сейчас у Сабины?")
    assert "Сабина" in h.last_text(1000)

    # перенос срока: только после подтверждения кнопкой
    async with h.db.session() as s:
        me = await s.scalar(select(User).where(User.tg_id == 1000))
        sab = await s.get(User, sab_id)
        d = await T.create_draft(s, me, T.Content("Собрать шкаф-купе"))
        d.title, d.assignee_id = "Сборка шкафа-купе", sab_id
        await T.send_task(s, me, d.id)
        await T.accept_with_deadline(s, sab, d.id, utcnow() + timedelta(days=1))
        tid = d.id
    ai["answers"].append(intent("reschedule", task_ref="шкафу", new_deadline_phrase="послезавтра 12:00"))
    await h.send(owner, "Перенеси задачу по шкафу на послезавтра 12:00")
    assert "Перенести срок" in h.last_text(1000)
    async with h.db.session() as s:
        old = (await s.get(Task, tid)).deadline
    confirm = [c for c in h.session.calls if type(c).__name__ == "SendMessage" and c.chat_id == 1000][-1]
    ok = confirm.reply_markup.inline_keyboard[0][0].callback_data
    await h.dp.feed_update(h.bot, Update(update_id=9100, callback_query=CallbackQuery(
        id="r1", from_user=owner, chat_instance="ci", data=ok,
        message=Message(message_id=1, date=datetime.now(UTC), chat=Chat(id=1000, type="private"), text="c"))))
    async with h.db.session() as s:
        new = (await s.get(Task, tid)).deadline
    assert new != old and new.astimezone(ZoneInfo("Asia/Tashkent")).hour == 12


async def test_voice_deadline_and_ai_failure(h: Harness, ai, monkeypatch):
    from bolta.services import ai as AI
    from bolta.services.openai_http import AIError

    sabina = h.user(5000, "Сабина", "sabina_new")
    owner = h.user(1000, "Шеф")
    async with h.db.session() as s:
        tid = await s.scalar(select(Task.id).where(Task.title == "Сборка шкафа-купе"))
    # голосом в поле ручного ввода срока
    await h.press(sabina, TaskCb(a="extend", id=tid))
    await h.press(sabina, DlCb(ctx="ext", id=tid, a="manual"))
    ai["transcripts"].append("через неделю в 10:00")
    await h.send(sabina, voice="VOICE2")
    texts = h.session.texts(5000)
    assert any("Распознано" in t for t in texts[-3:]) and "Подтвердить" in texts[-1]

    await h.press(sabina, DlCb(ctx="ext", id=tid, a="cancel"))

    # срок можно написать сразу после открытия выбора, без «Написать или сказать»; ИИ понимает «2 кун»
    await h.press(sabina, TaskCb(a="extend", id=tid))
    assert "надиктуйте" in h.last_text(5000)
    ai["answers"].append({"found": True, "date": None, "days_from_today": 2, "weekday": None,
                          "minutes_from_now": None, "time": None, "understood": "через 2 дня"})
    await h.send(sabina, "2 кун")
    assert "Фраза: 2 кун" in ai["prompts"][-1]
    from zoneinfo import ZoneInfo

    from bolta.domain.timeutil import fmt_dt, local_combine, to_local, utcnow

    tz = ZoneInfo("Asia/Tashkent")
    expected = local_combine(to_local(utcnow(), tz).date() + timedelta(days=2), time(18, 0), tz)
    assert fmt_dt(expected, tz, with_weekday=True) in h.last_text(5000) and "Подтвердить" in h.last_text(5000)
    await h.press(sabina, DlCb(ctx="ext", id=tid, a="cancel"))

    # ИИ недоступен → сообщение руководителя всё равно становится черновиком
    async def broken(*a, **kw):
        raise AIError("timeout")

    monkeypatch.setattr(AI, "chat_json", broken)
    await h.send(owner, "Купить фурнитуру для кухни")
    assert "Готово" in h.last_text(1000) or "Добавьте материалы" in h.last_text(1000)
    await h.press(owner, TaskCb(a="c_cancel", id=0))


async def test_memo_button(h: Harness):
    """Кнопка «📘 Памятка»: картинка и PDF на языке пользователя; повторно — уже по file_id."""
    owner = h.user(1000, "Шеф")
    await h.send(owner, "/start")
    await h.press(owner, LangCb(lang="ru", then="start"))
    menu = [c for c in h.session.calls if getattr(c, "reply_markup", None) is not None and hasattr(c.reply_markup, "keyboard")][-1]
    assert any(b.text == "📘 Памятка" for row in menu.reply_markup.keyboard for b in row)
    h.session.calls.clear()
    await h.send(owner, "📘 Памятка")
    calls = [c for c in h.session.calls if type(c).__name__ in ("SendPhoto", "SendDocument")]
    assert [type(c).__name__ for c in calls] == ["SendPhoto", "SendDocument"]
    assert calls[0].photo.path.name == "Bolta-pamyatka-ru.png" and calls[0].photo.path.exists()
    assert calls[1].document.path.name == "Bolta-pamyatka-ru.pdf" and calls[1].document.path.exists()
    assert "Памятка сотрудника" in calls[0].caption

    await h.press(owner, LangCb(lang="uz"))
    h.session.calls.clear()
    await h.send(owner, "📘 Eslatma")
    photo = [c for c in h.session.calls if type(c).__name__ == "SendPhoto"][0]
    assert photo.photo.path.name == "Bolta-pamyatka-uz.png" and "Xodim uchun eslatma" in photo.caption


async def test_guest_sees_only_welcome_and_only_owner_approves(h: Harness):
    """Гость видит только приветствие с картинкой; заявку получает и решает супер-админ, не менеджер."""
    from bolta.bot import commands as C
    from bolta.domain.statuses import Role

    C._synced.clear()
    owner, boss, guest = h.user(1000, "Шеф"), h.user(6000, "Менеджер"), h.user(8000, "Гость", "guest")
    await h.send(owner, "/start")
    await h.press(owner, LangCb(lang="ru", then="start"))
    await h.send(boss, "/start")
    await h.press(boss, LangCb(lang="ru", then="start"))
    boss_id = await _uid(h, 6000)
    await h.press(owner, UserCb(a="activate", id=boss_id))
    await h.send(owner, "Менеджер Олег")
    await h.press(owner, UserCb(a="act_skip", id=0))
    await h.press(owner, UserCb(a="act_skip", id=0))
    await h.press(owner, UserCb(a="act_role", id=0, x="admin"))
    async with h.db.session() as s:
        assert (await s.get(User, boss_id)).role == Role.ADMIN
    await h.flush_outbox()
    h.session.calls.clear()

    # гость: картинка + текст о боте, больше ничего
    await h.send(guest, "/start")
    await h.press(guest, LangCb(lang="ru", then="start"))
    photo = [c for c in h.session.calls if type(c).__name__ == "SendPhoto" and c.chat_id == 8000][-1]
    assert photo.photo.path.name == "welcome.png" and "Bolta" in photo.caption and "супер-админу" in photo.caption
    for cmd in ("/memo", "/menu", "/help", "📌 Мои задачи", "📘 Памятка", "/new"):
        await h.send(guest, cmd)
        assert "не подтверждён" in h.last_text(8000), cmd
    assert not [c for c in h.session.calls if type(c).__name__ == "SendDocument"]

    # заявка — только супер-админу
    await h.flush_outbox()
    assert "Запрос на доступ" in h.last_text(1000)
    assert not any("Запрос на доступ" in t for t in h.session.texts(6000))

    # менеджер не может одобрить, не видит очередь и не создаёт приглашения
    guest_id = await _uid(h, 8000)
    for a in ("activate", "pending", "invite", "decline"):
        await h.press(boss, UserCb(a=a, id=guest_id))
        assert "только супер-админ" in h.alerts()[-1], a
    async with h.db.session() as s:
        assert (await s.get(User, guest_id)).status == UserStatus.PENDING

    # супер-админ одобряет и выбирает роль; после этого у пользователя полный список команд
    await h.press(owner, UserCb(a="activate", id=guest_id))
    await h.send(owner, "Гость — склад")
    await h.press(owner, UserCb(a="act_skip", id=0))
    await h.press(owner, UserCb(a="act_skip", id=0))
    await h.press(owner, UserCb(a="act_role", id=0, x="employee"))
    await h.flush_outbox()
    assert "Доступ открыт" in h.last_text(8000)
    h.session.calls.clear()
    await h.send(guest, "/menu")
    cmds = [c for c in h.session.calls if type(c).__name__ == "SetMyCommands"]
    assert cmds and cmds[-1].scope.chat_id == 8000 and any(b.command == "memo" for b in cmds[-1].commands)


async def test_default_commands_are_guest_only():
    from bolta.bot.commands import guest_commands

    assert [c.command for c in guest_commands()] == ["start", "lang"]


async def test_owner_toggles_digest_in_card(h: Harness):
    owner = h.user(1000, "Шеф")
    await h.send(owner, "/start")
    await h.press(owner, LangCb(lang="ru", then="start"))
    oid = await _uid(h, 1000)
    await h.press(owner, UserCb(a="card", id=oid))
    card = [c for c in h.session.calls if type(c).__name__ in ("EditMessageText", "SendMessage")][-1]
    assert any(b.text == "🔕 Отключить сводки" for row in card.reply_markup.inline_keyboard for b in row)
    await h.press(owner, UserCb(a="digest", id=oid))
    assert h.alerts()[-1] == "Сводки отключены" and "🔕 Сводки отключены" in h.last_text(1000)
    async with h.db.session() as s:
        assert (await s.get(User, oid)).digest_off is True
    await h.press(owner, UserCb(a="digest", id=oid))
    async with h.db.session() as s:
        assert (await s.get(User, oid)).digest_off is False
