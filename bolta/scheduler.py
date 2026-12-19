"""Фоновые циклы: доставка уведомлений (outbox), напоминания, просрочки, ежедневная сводка.
Всё состояние в БД — после перезапуска работа продолжается с того же места."""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bolta.bot.sender import send_media
from bolta.config import get_config
from bolta.db.base import Database
from bolta.db.models import Notification, ProcessedUpdate, Reminder, Task, User
from bolta.domain.statuses import WORKING_STATUSES, Role, TaskStatus, UserStatus, task_code
from bolta.domain.timeutil import fmt_dt, get_tz, in_quiet_hours, to_local, utcnow
from bolta.i18n import _, set_lang, use_lang
from bolta.services import ai as AI
from bolta.services import queries as Q
from bolta.services import reminders as R
from bolta.services import stats as S
from bolta.services import tasks as T
from bolta.services.notify import enqueue, load_markup, log_event
from bolta.services.settings import REMINDER_LABELS, ai_on, get_all, get_setting, get_timezone_name, set_setting
from bolta.ui import keyboards as K
from bolta.ui.render import h, task_line

log = logging.getLogger(__name__)


# --- outbox ---------------------------------------------------------------------------


async def deliver_pending(db: Database, bot: Bot, limit: int = 30) -> int:
    cfg = get_config()
    now = utcnow()
    async with db.session() as s:
        ids = (await s.scalars(
            select(Notification.id).where(Notification.status == "pending", Notification.next_attempt_at <= now)
            .order_by(Notification.id).limit(limit)
        )).all()
    sent = 0
    for nid in ids:
        async with db.session() as s:
            n = await s.get(Notification, nid)
            if n is None or n.status != "pending":
                continue
            try:
                if n.media:
                    await send_media(bot, n.chat_id, n.media)
                    n.media = None  # не дублировать медиа при повторной попытке текста
                    await s.commit()
                if n.text:  # пустой текст — уведомление только с медиа (например, стикер)
                    await bot.send_message(n.chat_id, n.text, reply_markup=load_markup(n.markup),
                                           disable_web_page_preview=True)
                n.status = "sent"
                n.sent_at = utcnow()
                sent += 1
            except TelegramRetryAfter as e:
                n.next_attempt_at = utcnow() + timedelta(seconds=e.retry_after + 1)
                n.last_error = "retry_after"
            except TelegramForbiddenError as e:
                # Пользователь заблокировал бота или удалил чат: фиксируем, задача остаётся в базе
                n.status = "failed"
                n.last_error = str(e)[:500]
                log_event(s, "notify_failed", user_id=n.user_id, error="forbidden", notification=n.id)
                log.warning("notification %s forbidden: %s", n.id, e)
            except (TelegramBadRequest, TelegramNetworkError, Exception) as e:  # noqa: BLE001
                n.attempts += 1
                n.last_error = f"{type(e).__name__}: {e}"[:500]
                if n.attempts >= cfg.notify_max_attempts or isinstance(e, TelegramBadRequest) and n.attempts >= 2:
                    n.status = "failed"
                    log_event(s, "notify_failed", user_id=n.user_id, error=n.last_error, notification=n.id)
                    log.error("notification %s failed permanently: %s", n.id, e)
                else:
                    n.next_attempt_at = utcnow() + timedelta(seconds=10 * 2 ** n.attempts)
                    log.warning("notification %s attempt %s failed: %s", n.id, n.attempts, e)
        await asyncio.sleep(0.05)  # бережём лимиты Telegram
    return sent


# --- напоминания и просрочки ----------------------------------------------------------


async def process_reminders(session: AsyncSession, now: datetime | None = None) -> int:
    now = now or utcnow()
    settings = await get_all(session)
    tz_name = settings["timezone"] or get_config().default_timezone
    tz = get_tz(tz_name)
    quiet = settings.get("quiet_hours") or {}
    due = (await session.scalars(
        select(Reminder).where(Reminder.sent_at.is_(None), Reminder.cancelled.is_(False), Reminder.due_at <= now)
        .order_by(Reminder.due_at)
    )).all()
    fired = 0
    deferred: set[tuple[int, str]] = set()
    for r in due:
        task = await session.get(Task, r.task_id)
        # Задача ушла из нужного состояния или срок сменился — напоминание неактуально
        stale = (
            task is None
            or (r.kind == "accept" and task.status != TaskStatus.PENDING_ACCEPTANCE)
            or (r.kind != "accept" and (task.status not in WORKING_STATUSES or r.for_deadline != task.deadline))
        )
        if stale:
            r.cancelled = True
            continue
        quiet_end = in_quiet_hours(now, tz, quiet.get("start"), quiet.get("end"))
        if quiet_end:
            # Переносим на конец тихих часов. Напоминание «до дедлайна» теряет смысл после дедлайна.
            duplicate = (r.task_id, r.kind) in deferred or await session.scalar(
                select(Reminder.id).where(Reminder.task_id == r.task_id, Reminder.kind == r.kind,
                                          Reminder.due_at == quiet_end))
            if duplicate or (r.kind in ("h24", "h3", "h1") and task.deadline and quiet_end >= task.deadline):
                r.cancelled = True
            else:
                r.due_at = quiet_end
                deferred.add((r.task_id, r.kind))
            continue
        # Атомарно «захватываем» напоминание: повторно оно не отправится
        res = await session.execute(
            update(Reminder).where(Reminder.id == r.id, Reminder.sent_at.is_(None)).values(sent_at=now)
        )
        if res.rowcount != 1:
            continue
        fired += 1
        assignee = task.assignee
        if r.kind == "accept":
            n_sent = await session.scalar(select(func.count(Reminder.id)).where(
                Reminder.task_id == task.id, Reminder.kind == "accept", Reminder.sent_at.is_not(None)))
            with use_lang(assignee):
                await T.notify_card(session, task, assignee,
                                    _("⏳ Напоминание: задача ожидает принятия. Примите её и укажите срок."))
            if n_sent < (settings.get("accept_nag_max") or 0):
                await R.schedule_accept_nag(session, task, now)
        elif r.kind == "overdue":
            with use_lang(assignee):
                await T.notify_card(session, task, assignee, _("⏰ Задача просрочена. Сообщите о ходе работы или отправьте результат."))
            await R.schedule_overdue_repeat(session, task, now)
        else:
            with use_lang(assignee):
                await T.notify_card(session, task, assignee, _("🔔 Напоминание: до дедлайна {0}", _(REMINDER_LABELS[r.kind])))
    return fired


async def process_overdue(session: AsyncSession, now: datetime | None = None) -> int:
    now = now or utcnow()
    notify_admin = await get_setting(session, "notify_admin_overdue")
    tasks = (await session.scalars(
        select(Task).where(Task.status.in_([s.value for s in WORKING_STATUSES]), Task.deadline < now,
                           Task.overdue_since.is_(None))
    )).unique().all()
    for task in tasks:
        task.overdue_since = now
        task.was_overdue = True
        await session.flush()
        log_event(session, "overdue", task=task, deadline=task.deadline)
        with use_lang(task.assignee):
            await T.notify_card(session, task, task.assignee, _("⏰ Наступил дедлайн — задача просрочена."))
        if notify_admin:
            for adm in await T.task_admins(session, task):
                atz = await T.tz_for(session, adm)
                with use_lang(adm):
                    enqueue(session, adm,
                            _("⏰ <b>{0} · {1}</b>\nПросрочена. Исполнитель: {2}, срок был {3}.", task_code(task.id), h(task.title), h(task.assignee.name if task.assignee else '—'), fmt_dt(task.deadline, atz)),
                            K.open_task_kb(task.id))
        await R.schedule_overdue_repeat(session, task, now)
    return len(tasks)


async def daily_report(session: AsyncSession, now: datetime | None = None) -> bool:
    now = now or utcnow()
    at = await get_setting(session, "daily_report_time")
    if not at:
        return False
    tz = get_tz(await get_timezone_name(session))
    loc = to_local(now, tz)
    last = await get_setting(session, "daily_report_last")
    hh, mm = map(int, at.split(":"))
    if last == loc.date().isoformat() or (loc.hour, loc.minute) < (hh, mm):
        return False
    await set_setting(session, "daily_report_last", loc.date().isoformat())
    admins = (await session.scalars(
        select(User).where(User.status == UserStatus.ACTIVE, User.role.in_([Role.OWNER, Role.ADMIN]),
                          User.digest_off.is_(False))
    )).all()
    sent, empty = [], []
    for adm in admins:
        set_lang(adm.lang)  # сводка — на языке получателя
        c = await Q.admin_counters(session, adm)
        if not any(c.values()):
            empty.append(adm.id)
            continue
        sent.append(adm.id)
        overdue, _total = await Q.page(session, "overdue", adm, 0, 5)
        lines = [
            _("☀️ <b>Сводка на {0:%d.%m}</b>", loc),
            _("🔧 Активных: {0}", c['active']),
            _("⏰ Просрочено: {0}", c['overdue']),
            _("🔍 Ждут вашей проверки: {0}", c['review']),
            _("📨 Ждут принятия сотрудником: {0}", c['pending']),
        ]
        if c["rejected"]:
            lines.append(_("✋ Отклонены, нужно решение: {0}", c['rejected']))
        atz = await T.tz_for(session, adm)
        if overdue:
            lines.append(_("\n<b>Просроченные:</b>"))
            lines += [f"• {h(task_line(t, atz))}" for t in overdue]
        soon = await _due_soon(session, adm, now)
        if soon:
            lines.append(_("\n<b>Срок в ближайшие 24 часа:</b>"))
            lines += [f"• {h(task_line(t, atz))}" for t in soon]
        lines.append(await ai_comment(session, "\n".join(lines)))
        with use_lang(adm):
            enqueue(session, adm, "\n".join(x for x in lines if x)[:4000])
    set_lang(None)
    # для разбора «мне не пришла сводка»: кому ушла и кому нет (нет задач в его зоне)
    log.info("daily report: sent to users %s, skipped (nothing to report) %s", sent, empty)
    return True


async def _due_soon(session: AsyncSession, adm: User, now: datetime) -> list[Task]:
    items, _total = await Q.page(session, "active", adm, 0, 50)
    return [t for t in items if t.status in WORKING_STATUSES and t.deadline
            and now <= t.deadline <= now + timedelta(hours=24)][:8]


def _plain(html_text: str) -> str:
    return re.sub(r"<[^>]+>", "", html_text)


async def ai_comment(session: AsyncSession, report: str) -> str:
    """Короткий вывод ИИ к отчёту (если включено). Ошибка ИИ не мешает отправке отчёта."""
    if not await ai_on(session) or not await get_setting(session, "ai_summaries"):
        return ""
    try:
        text = await AI.summarize(_plain(report))
    except Exception as e:  # noqa: BLE001
        log.warning("AI summary failed: %s", e)
        return ""
    return _("\n🤖 <b>Выводы ИИ</b>\n{0}", h(text)) if text else ""


async def weekly_report(session: AsyncSession, now: datetime | None = None) -> bool:
    """Недельный отчёт: показатели за 7 дней, по сотрудникам, замечания при возвратах и выводы ИИ."""
    now = now or utcnow()
    day = await get_setting(session, "weekly_report_day")
    at = await get_setting(session, "daily_report_time") or "09:00"
    if day is None:
        return False
    tz = get_tz(await get_timezone_name(session))
    loc = to_local(now, tz)
    hh, mm = map(int, at.split(":"))
    if loc.weekday() != day or (loc.hour, loc.minute) < (hh, mm):
        return False
    if await get_setting(session, "weekly_report_last") == loc.date().isoformat():
        return False
    await set_setting(session, "weekly_report_last", loc.date().isoformat())
    since = now - timedelta(days=7)
    admins = (await session.scalars(
        select(User).where(User.status == UserStatus.ACTIVE, User.role == Role.OWNER, User.digest_off.is_(False))
    )).all()
    for adm in admins:
        set_lang(adm.lang)  # сводка — на языке получателя
        tasks, subs = await S.load(session, adm, since)
        if not tasks:
            continue
        m = S.compute(tasks, subs)
        parts = [S.dashboard_text(m, _("📅 Недельный отчёт ({0:%d.%m}–{1:%d.%m})", to_local(since, tz), loc))]
        rows = S.by_employee(tasks, subs)
        if rows:
            parts.append(_("<b>По сотрудникам</b>\n") + "\n\n".join(S.employee_text(em, h(u.name)) for u, em in rows))
        notes = [f"• {h(t.title)}: {h(sb.decision_note)}" for t in tasks for sb in subs.get(t.id, [])
                 if sb.decision == "returned" and sb.decision_note and sb.decided_at and sb.decided_at >= since]
        if notes:
            parts.append(_("<b>Замечания при возвратах</b>\n") + "\n".join(notes[:15]))
        text = "\n\n".join(parts)
        text += await ai_comment(session, text)
        with use_lang(adm):
            enqueue(session, adm, text[:4000])
    set_lang(None)
    return True


async def cleanup(session: AsyncSession, now: datetime | None = None) -> None:
    now = now or utcnow()
    await session.execute(delete(ProcessedUpdate).where(ProcessedUpdate.created_at < now - timedelta(days=3)))


# --- циклы ----------------------------------------------------------------------------


async def scheduler_loop(db: Database, stop: asyncio.Event) -> None:
    interval = get_config().scheduler_interval
    tick = 0
    while not stop.is_set():
        try:
            async with db.session() as s:
                await process_overdue(s)
            async with db.session() as s:
                await process_reminders(s)
            async with db.session() as s:
                await daily_report(s)
            async with db.session() as s:
                await weekly_report(s)
            if tick % 120 == 0:
                async with db.session() as s:
                    await cleanup(s)
        except Exception:  # noqa: BLE001
            log.exception("scheduler tick failed")
        tick += 1
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass


async def outbox_loop(db: Database, bot: Bot, stop: asyncio.Event) -> None:
    interval = get_config().outbox_interval
    while not stop.is_set():
        try:
            await deliver_pending(db, bot)
        except Exception:  # noqa: BLE001
            log.exception("outbox tick failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass
