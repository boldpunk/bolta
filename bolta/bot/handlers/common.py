"""/start, помощь, меню, отмена — доступны всем (в т. ч. неактивированным)."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bolta.bot.commands import forget as forget_commands
from bolta.bot.sender import send_asset
from bolta.db.base import Database
from bolta.db.models import User
from bolta.domain import permissions as P
from bolta.domain.statuses import UserStatus
from bolta.i18n import LANG_NAMES, _, get_lang, norm, set_lang, variants
from bolta.services import users as U
from bolta.services.settings import ai_on
from bolta.ui import keyboards as K
from bolta.ui.callbacks import LangCb, TaskCb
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
3. Когда готово — «📤 Отправить на проверку»: опишите результат, при желании приложите фото/видео, и подтвердите отправку.
4. Задача считается выполненной после приёмки руководителем.

Комментарии, отчёты и сроки можно отправлять голосовыми — бот их расшифрует.
Бот напомнит о сроке за 24 часа. /menu — меню, /cancel — отменить текущее действие."""

AI_NOTICE = ("\n\n<i>Голосовые сообщения и текстовые команды обрабатываются сервисом OpenAI "
             "для расшифровки и разбора.</i>")


def lang_kb(then: str = "") -> InlineKeyboardMarkup:
    b = InlineKeyboardBuilder()
    for code, name in LANG_NAMES.items():
        b.button(text=name, callback_data=LangCb(lang=code, then=then))
    b.adjust(2)
    return b.as_markup()


LANG_PROMPT = "🌐 Tilni tanlang / Выберите язык:"

# Гость видит только это: что за бот и что заявка ждёт решения супер-админа
WELCOME = ("👋 <b>Bolta</b> — бот для постановки и контроля задач в команде.\n\n"
           "Руководитель ставит задачу текстом или голосом, исполнитель принимает её, выбирает срок и отчитывается, "
           "а бот напоминает о сроках.\n\n"
           "⏳ Ваша заявка на доступ отправлена супер-админу. Когда он её подтвердит, придёт уведомление и откроется меню.\n"
           "Ваш Telegram ID: <code>{0}</code>")
NOT_ACTIVE = "⏳ Доступ ещё не подтверждён. Когда супер-админ одобрит заявку, придёт уведомление. Если вы ещё не отправляли заявку — нажмите /start."


@router.message(CommandStart())
async def start(message: Message, command: CommandObject, db: Database, state: FSMContext) -> None:
    await state.clear()
    payload = (command.args or "").strip()
    async with db.session() as s:
        user, created = await U.register(s, message.from_user)
        need_lang = not user.lang
    if need_lang:  # первый вход — сначала язык, затем обычный /start (приглашение сохраняем)
        await state.update_data(start_payload=payload, start_created=created)
        await message.answer(LANG_PROMPT, reply_markup=lang_kb("start"))
        return
    await start_flow(message, db, message.from_user, payload, created)


async def start_flow(message: Message, db: Database, tg_user, payload: str, created: bool) -> None:
    async with db.session() as s:
        user, created_now = await U.register(s, tg_user)
        created = created or created_now
        if payload.startswith("inv_"):
            ok, text = await U.use_invite(s, user, payload[4:])
            if not ok:
                await message.answer(f"⚠️ {text}")
        if user.status == UserStatus.ACTIVE:
            await message.answer(
                _("Здравствуйте, <b>{0}</b>! Это Bolta — постановка и контроль задач.", h(user.name)),
                reply_markup=K.menu_for(user),
            )
            return
        if user.status in (UserStatus.BLOCKED, UserStatus.ARCHIVED):
            await message.answer(_("Доступ к Bolta закрыт. Обратитесь к администратору."))
            return
        if user.status == UserStatus.DECLINED:
            user.status = UserStatus.PENDING
            created = True
        if created:
            await U.notify_access_request(s, user)
    await send_asset(message.bot, message.chat.id, "photo", "welcome.png", caption=_(WELCOME, tg_user.id))


@router.message(Command("lang"))
async def lang_cmd(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(LANG_PROMPT, reply_markup=lang_kb())


@router.callback_query(LangCb.filter())
async def on_lang(cb: CallbackQuery, callback_data: LangCb, db: Database, state: FSMContext) -> None:
    lang = norm(callback_data.lang)
    async with db.session() as s:
        user, created = await U.register(s, cb.from_user)
        user.lang = lang
    set_lang(lang)
    forget_commands(cb.from_user.id)
    await cb.answer()
    try:
        await cb.message.edit_text(_("✅ Язык: {0}", LANG_NAMES[lang]))
    except Exception:  # noqa: BLE001 — сообщение могло быть уже изменено
        pass
    if callback_data.then == "start":
        data = await state.get_data()
        await state.clear()
        await start_flow(cb.message, db, cb.from_user, data.get("start_payload") or "",
                         bool(data.get("start_created")) or created)
        return
    async with db.session() as s:
        user = await U.get_by_tg(s, cb.from_user.id)
    if P.is_active(user):
        await cb.message.answer(_("Меню"), reply_markup=K.menu_for(user))


@router.message(Command("help"))
@router.message(F.text.in_(variants(K.BTN_HELP)))
async def help_(message: Message, me: User | None, db: Database) -> None:
    if not P.is_active(me):
        await message.answer(_(NOT_ACTIVE))
        return
    async with db.session() as s:
        notice = _(AI_NOTICE) if await ai_on(s) else ""
    await message.answer(_(HELP_ADMIN if P.is_admin(me) else HELP_EMPLOYEE) + notice, reply_markup=K.menu_for(me))
    await message.answer(_("🌐 Язык интерфейса — /lang"), reply_markup=lang_kb())


MEMO_CAPTION = "📘 <b>Памятка сотрудника</b> — как работать с задачами в Bolta. Ниже — PDF для печати."


@router.message(Command("memo"))
@router.message(F.text.in_(variants(K.BTN_MEMO)))
async def memo(message: Message, me: User | None) -> None:
    """Памятка на языке пользователя: картинка для чтения в Telegram и PDF для печати."""
    if not P.is_active(me):
        await message.answer(_(NOT_ACTIVE))
        return
    name = f"memo/Bolta-pamyatka-{get_lang()}"
    await send_asset(message.bot, message.chat.id, "photo", f"{name}.png", caption=_(MEMO_CAPTION),
                     reply_markup=K.menu_for(me))
    await send_asset(message.bot, message.chat.id, "document", f"{name}.pdf")


@router.message(Command("menu"))
async def menu(message: Message, me: User | None, state: FSMContext) -> None:
    await state.clear()
    if not P.is_active(me):
        await message.answer(_(NOT_ACTIVE))
        return
    await message.answer(_("Меню"), reply_markup=K.menu_for(me))


@router.message(Command("cancel"))
@router.message(F.text.in_(variants(K.BTN_CANCEL)))
async def cancel(message: Message, state: FSMContext, me: User | None) -> None:
    await state.clear()
    await message.answer(_("Действие отменено."), reply_markup=K.menu_for(me) if P.is_active(me) else None)


@router.message(Command("id"))
async def my_id(message: Message) -> None:
    await message.answer(_("Ваш Telegram ID: <code>{0}</code>", message.from_user.id))


@router.callback_query(TaskCb.filter(F.a == "noop"))
async def noop(cb: CallbackQuery) -> None:
    await cb.answer()
