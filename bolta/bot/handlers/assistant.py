"""ИИ-помощник в чате: голосовые → текст, задачи и команды на естественном языке."""
from __future__ import annotations

import logging
from typing import Any

from aiogram.fsm.context import FSMContext
from aiogram.types import Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bolta.bot.base import extract
from bolta.db.base import Database
from bolta.db.models import User
from bolta.domain import permissions as P
from bolta.domain.statuses import Perm, task_code
from bolta.domain.timeutil import fmt_dt
from bolta.i18n import _
from bolta.services import ai as AI
from bolta.services import queries as Q
from bolta.services import stats as S
from bolta.services import stt
from bolta.services import tasks as T
from bolta.services import users as U
from bolta.services.openai_http import AIError, AINotConfigured
from bolta.services.settings import ai_on, get_setting
from bolta.ui import keyboards as K
from bolta.ui.callbacks import TaskCb
from bolta.ui.render import h

log = logging.getLogger(__name__)

AUDIO_KINDS = {"voice", "audio", "video_note"}


def audio_of(message: Message):
    return message.voice or message.audio or message.video_note


async def ai_enabled(db: Database) -> bool:
    async with db.session() as s:
        return await ai_on(s)


async def transcribe(message: Message, db: Database) -> str:
    """Скачать голосовое/кружок из Telegram и распознать через OpenAI."""
    media = audio_of(message)
    if media is None:
        raise AIError(_("нет аудио"))
    if getattr(media, "duration", 0) and media.duration > stt.MAX_DURATION:
        raise AIError(_("голосовое длиннее 5 минут — разбейте на несколько сообщений"))
    async with db.session() as s:
        names = [u.name for u in await U.active_users(s)]
    buf = await message.bot.download(media)
    filename = "voice.ogg" if message.voice else ("audio.mp4" if message.video_note else "audio.mp3")
    return await stt.transcribe(buf.read(), filename, prompt=stt.build_prompt(names))


async def extract_with_transcript(message: Message, db: Database) -> tuple[str | None, dict[str, Any] | None]:
    """Как extract(), но голосовое/кружок дополнительно расшифровывается (аудио сохраняется как файл)."""
    text, att = extract(message)
    if att is None or att["kind"] not in AUDIO_KINDS or not await ai_enabled(db):
        return text, att
    try:
        t = await transcribe(message, db)
    except AINotConfigured:
        await message.answer(_("⚠️ Голосовое сохранено, но не расшифровано: не задан ключ OpenAI (OPENAI_API_KEY)."))
        return text, att
    except Exception as e:  # noqa: BLE001 — сеть, таймаут, ошибка сервиса
        log.warning("transcription failed: %s", e)
        await message.answer(_("⚠️ Голосовое сохранено, но не расшифровано: {0}", h(str(e))[:200]))
        return text, att
    att["transcript"] = t
    text = f"{text}\n🎙 {t}".strip() if text else f"🎙 {t}"
    return text, att


async def voice_as_text(message: Message, db: Database) -> str | None:
    """Для полей, где ждём текст: голосовое → текст. None — если не получилось (пользователю уже ответили)."""
    if not await ai_enabled(db):
        await message.answer(_("Отправьте ответ текстом — распознавание голоса выключено в настройках."))
        return None
    status = await message.answer(_("🎙 Распознаю голосовое…"))
    try:
        text = await transcribe(message, db)
    except AINotConfigured:
        await status.edit_text(_("⚠️ Распознавание голоса не настроено: нужен API-ключ OpenAI (OPENAI_API_KEY)."))
        return None
    except Exception as e:  # noqa: BLE001
        await status.edit_text(_("⚠️ Не удалось распознать голосовое: {0}\nОтправьте текстом.", h(str(e))[:300]))
        return None
    await status.edit_text(_("🎙 Распознано: «<i>{0}</i>»", h(text)))
    return text


# --- свободные сообщения руководителя ---------------------------------------------------


async def _context(db: Database, me: User):
    async with db.session() as s:
        employees = [AI.Employee(u.id, u.name, u.position) for u in await U.active_users(s, assignable_by=me)]
        categories = await get_setting(s, "categories") or []
        tz = await T.tz_for(s, me)
    return employees, categories, tz


async def handle_admin_message(message: Message, state: FSMContext, db: Database, me: User) -> bool:
    """Текст или голосовое руководителя вне сценария. True — обработано ИИ; False — обычный путь (черновик)."""
    if message.forward_origin is not None or not await ai_enabled(db):
        return False
    is_voice = audio_of(message) is not None
    if not is_voice and not message.text:
        return False  # фото/видео/файлы — обычный сбор материалов в черновик
    text, att = (await extract_with_transcript(message, db)) if is_voice else (message.text, None)
    if is_voice and not (att or {}).get("transcript"):
        return False  # не расшифровалось — пусть станет черновиком с аудио
    spoken = att["transcript"] if is_voice else text
    employees, categories, tz = await _context(db, me)
    thinking = await message.answer(_("🤖 Разбираю…"))
    try:
        interp = await AI.interpret(spoken, employees=employees, categories=categories, tz=tz)
    except Exception as e:  # noqa: BLE001
        log.warning("interpret failed: %s", e)
        note = _("не задан ключ OpenAI") if isinstance(e, AINotConfigured) else h(str(e))[:200]
        await thinking.edit_text(_("⚠️ ИИ недоступен ({0}). Делаю черновик задачи из сообщения.", note))
        return await _plain_draft(message, state, db, me, text, att)
    await thinking.delete()
    intent = interp.intent
    if intent in ("create_task", "unknown"):
        if intent == "unknown" and interp.clarification and not interp.task:
            await message.answer(_("🤔 {0}\n\nИли нажмите «➕ Создать задачу».", h(interp.clarification)))
            return True
        await create_from_ai(message, state, db, me, text or "", att, interp)
        return True
    return await run_command(message, db, me, interp)


async def _plain_draft(message, state, db, me, text, att) -> bool:
    from bolta.bot.handlers.drafts import start_collect

    async with db.session() as s:
        draft = await T.create_draft(s, me, T.Content(text or "", [att] if att else []))
    await start_collect(message, state, draft.id, first=False)
    await message.answer(_("📝 Добавьте материалы или нажмите «Готово»."), reply_markup=K.collect_kb())
    return True


async def create_from_ai(message: Message, state: FSMContext, db: Database, me: User, text: str,
                         att: dict | None, interp: AI.Interpretation) -> None:
    from bolta.bot.handlers.drafts import pick_assignee_msg, show_hub

    P.require(P.has_perm(me, Perm.CREATE_TASKS), _("У вас нет права создавать задачи."))
    await state.clear()
    async with db.session() as s:
        tz = await T.tz_for(s, me)
        draft = await T.create_draft(s, me, T.Content(text, [att] if att else []))
        if interp.intent == "create_task":
            notes = await T.fill_draft_from_ai(s, draft, interp, tz)
        else:
            draft.title = T.suggest_title(text)
            notes = [_("Не распознал команду — сделал черновик задачи из сообщения.")]
        draft_id, has_assignee = draft.id, bool(draft.assignee_id)
    head = _("🤖 <b>Распознал задачу — проверьте перед отправкой</b>")
    if notes:
        head += "\n" + "\n".join(f"⚠️ {n}" for n in notes)
    await show_hub(message, db, me, draft_id, note=head)
    if not has_assignee:
        await pick_assignee_msg(message, db, me, draft_id)


async def run_command(message: Message, db: Database, me: User, interp: AI.Interpretation) -> bool:
    from bolta.bot.handlers.tasks import send_card, show_list

    intent = interp.intent
    scopes = {"list_overdue": "overdue", "list_review": "review", "list_active": "active", "list_pending": "pending"}
    if intent in scopes:
        await show_list(message, db, me, scopes[intent])
        return True
    if intent == "my_tasks":
        await show_list(message, db, me, "my")
        return True
    if intent == "employee_tasks":
        if not interp.employee_id:
            await message.answer(_("🤔 Не понял, о каком сотруднике речь. Откройте «👥 Сотрудники» или назовите имя точнее."))
            return True
        await show_list(message, db, me, "user", x=str(interp.employee_id))
        return True
    if intent == "employee_stats":
        if not P.can_view_stats(me):
            await message.answer(_("📊 Аналитика доступна только супер-админам."))
            return True
        days = interp.period_days or 30
        async with db.session() as s:
            tasks, subs = await S.load(s, me, S.period_start(str(days)), assignee_id=interp.employee_id)
        rows = S.by_employee(tasks, subs)
        if not rows:
            await message.answer(_("За {0} дн. данных нет.", days))
            return True
        text = _("<b>👥 Статистика за {0} дн.</b>\n\n", days) + "\n\n".join(S.employee_text(m, h(u.name)) for u, m in rows)
        await message.answer(text[:4000])
        return True
    if intent in ("reschedule", "cancel_task"):
        async with db.session() as s:
            found = await Q.find_tasks(s, me, interp.task_ref or "")
            tz = await T.tz_for(s, me)
            found = [t for t in found if P.can_manage_task(me, t)]
            items = [(t.id, t.title) for t in found]
        if not items:
            await message.answer(_("🤔 Не нашёл такую задачу среди ваших активных. Укажите номер, например «перенеси 123 на завтра»."))
            return True
        if len(items) > 1:
            b = InlineKeyboardBuilder()
            for tid, title in items:
                b.button(text=f"{tid} · {title[:40]}", callback_data=TaskCb(a="open", id=tid))
            b.adjust(1)
            await message.answer(_("Нашёл несколько задач — откройте нужную и выберите действие:"), reply_markup=b.as_markup())
            return True
        tid, title = items[0]
        if intent == "cancel_task":
            await send_card(message, db, me, tid)
            await message.answer(_("Чтобы отменить задачу, нажмите «🚫 Отменить задачу» в карточке и укажите причину."))
            return True
        if not interp.new_deadline:
            await message.answer(_("🤔 Не понял новый срок для «{0}». Откройте задачу и нажмите «🗓 Изменить срок».", h(title)),
                                 reply_markup=K.open_task_kb(tid))
            return True
        await message.answer(
            _("🗓 Перенести срок задачи <b>{0} · {1}</b> на <b>{2}</b>?", task_code(tid), h(title), fmt_dt(interp.new_deadline, tz, with_weekday=True)),
            reply_markup=K.deadline_confirm_kb("admin", tid, interp.new_deadline))
        return True
    return False


async def handle_employee_message(message: Message, db: Database, me: User) -> bool:
    """Сотрудник пишет/говорит вне сценария: понимаем только вопросы о своих задачах."""
    if not await ai_enabled(db) or not (message.text or message.voice):
        return False
    text = message.text or await voice_as_text(message, db)
    if not text:
        return True
    employees, categories, tz = await _context(db, me)
    try:
        interp = await AI.interpret(text, employees=employees, categories=categories, tz=tz)
    except Exception as e:  # noqa: BLE001
        log.warning("interpret failed: %s", e)
        return False
    if interp.intent in ("my_tasks", "list_active", "list_overdue", "list_pending", "employee_tasks"):
        from bolta.bot.handlers.tasks import show_list

        scope = {"list_overdue": "my_action", "list_pending": "my_action"}.get(interp.intent, "my")
        await show_list(message, db, me, scope)
        return True
    return False
