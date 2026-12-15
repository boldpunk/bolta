"""/start, помощь, меню, отмена — доступны всем (в т. ч. неактивированным)."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from bolta.db.base import Database
from bolta.db.models import User
from bolta.domain import permissions as P
from bolta.domain.statuses import UserStatus
from bolta.services import users as U
from bolta.services.settings import ai_on
from bolta.ui import keyboards as K
from bolta.ui.callbacks import TaskCb
from bolta.ui.render import h

router = Router(name="common")

HELP_ADMIN = """<b>Bolta — как работать</b>

<b>Создать задачу:</b> скажите или напишите боту, например: «Азизу до завтра собрать тумбу, проверить направляющие и прислать фото» — ИИ заполнит название, исполнителя, срок и чек-лист, вы проверите и нажмёте «Отправить». Можно также переслать сообщение, фото, видео, кружок или файл, или нажать «➕ Создать задачу».

<b>Команды словами:</b> «Покажи просроченные», «Какие задачи у Азиза?», «Перенеси задачу по шкафу на завтра», «Сколько задач за месяц выполнил каждый?». Изменения выполняются только после вашего подтверждения.

В предпросмотре выберите исполнителя, приоритет, категорию, срок и нажмите «🚀 Отправить задачу».

<b>Процесс:</b> сотрудник принимает задачу и ставит срок → работа → отправка фото/видео на проверку → вы принимаете или возвращаете на доработку. Выполненной задача становится только после вашей приёмки.

Команды: /new — новая задача, /menu — меню, /cancel — отменить текущее действие."""

HELP_EMPLOYEE = """<b>Bolta — как работать</b>

1. Получив задачу, нажмите «✅ Принять задачу» и выберите срок (или «Отклонить» с причиной).
2. Во время работы: «🔧 В процессе», «💬 Добавить комментарий» (текст, фото, видео, голосовые), «🗓 Запросить перенос срока».
3. Когда готово — «📤 Отправить на проверку»: приложите фото/видео результата и подтвердите отправку.
4. Задача считается выполненной после приёмки руководителем.

Комментарии, отчёты и сроки можно отправлять голосовыми — бот их расшифрует.
Бот напомнит о сроке за 24 часа. /menu — меню, /cancel — отменить текущее действие."""

AI_NOTICE = ("\n\n<i>Голосовые сообщения и текстовые команды обрабатываются сервисом OpenAI "
             "для расшифровки и разбора.</i>")


@router.message(CommandStart())
async def start(message: Message, command: CommandObject, db: Database, state: FSMContext) -> None:
    await state.clear()
    async with db.session() as s:
        user, created = await U.register(s, message.from_user)
        payload = (command.args or "").strip()
        if payload.startswith("inv_"):
            ok, text = await U.use_invite(s, user, payload[4:])
            if not ok:
                await message.answer(f"⚠️ {text}")
        if user.status == UserStatus.ACTIVE:
            await message.answer(
                f"Здравствуйте, <b>{h(user.name)}</b>! Это Bolta — постановка и контроль задач.",
                reply_markup=K.menu_for(user),
            )
            return
        if user.status in (UserStatus.BLOCKED, UserStatus.ARCHIVED):
            await message.answer("Доступ к Bolta закрыт. Обратитесь к администратору.")
            return
        if user.status == UserStatus.DECLINED:
            user.status = UserStatus.PENDING
            created = True
        if created:
            await U.notify_access_request(s, user)
    await message.answer(
        "👋 Это Bolta — бот для постановки и контроля задач.\n\n"
        "Ваш запрос на доступ отправлен администратору. Как только он подтвердит, вы получите уведомление.\n"
        f"Ваш Telegram ID: <code>{message.from_user.id}</code>"
    )


@router.message(Command("help"))
@router.message(F.text == K.BTN_HELP)
async def help_(message: Message, me: User | None, db: Database) -> None:
    if not P.is_active(me):
        await message.answer("Нажмите /start, чтобы запросить доступ.")
        return
    async with db.session() as s:
        notice = AI_NOTICE if await ai_on(s) else ""
    await message.answer((HELP_ADMIN if P.is_admin(me) else HELP_EMPLOYEE) + notice, reply_markup=K.menu_for(me))


@router.message(Command("menu"))
async def menu(message: Message, me: User | None, state: FSMContext) -> None:
    await state.clear()
    if not P.is_active(me):
        await message.answer("Нажмите /start, чтобы запросить доступ.")
        return
    await message.answer("Меню", reply_markup=K.menu_for(me))


@router.message(Command("cancel"))
@router.message(F.text == K.BTN_CANCEL)
async def cancel(message: Message, state: FSMContext, me: User | None) -> None:
    await state.clear()
    await message.answer("Действие отменено.", reply_markup=K.menu_for(me) if P.is_active(me) else None)


@router.message(Command("id"))
async def my_id(message: Message) -> None:
    await message.answer(f"Ваш Telegram ID: <code>{message.from_user.id}</code>")


@router.callback_query(TaskCb.filter(F.a == "noop"))
async def noop(cb: CallbackQuery) -> None:
    await cb.answer()
