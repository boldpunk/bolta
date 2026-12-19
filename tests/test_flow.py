"""Сквозной процесс «постановка → принятие → срок → выполнение → доказательства → проверка → приёмка»."""
from __future__ import annotations

from datetime import UTC as UTC_
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.orm.exc import StaleDataError

from bolta.db.models import AuditEvent, Notification, Reminder, Submission, Task, User
from bolta.domain.permissions import AccessDenied
from bolta.domain.statuses import Role, TaskStatus
from bolta.domain.timeutil import utcnow
from bolta.scheduler import process_overdue, process_reminders
from bolta.services import tasks as T
from bolta.services.settings import set_setting

PHOTO = {"kind": "photo", "file_id": "PHOTO1"}
VIDEO = {"kind": "video", "file_id": "VIDEO1"}


async def notifications_for(db, user):
    async with db.session() as s:
        return list((await s.scalars(select(Notification).where(Notification.user_id == user.id)
                                     .order_by(Notification.id))).all())


async def make_task(db, author, assignee, **kw):
    async with db.session() as s:
        d = await T.create_draft(s, author, T.Content("Собрать тумбу. Проверить направляющие", [PHOTO]))
        d.assignee_id = assignee.id
        d.title = T.suggest_title(d.description)
        for k, v in kw.items():
            setattr(d, k, v)
        task = await T.send_task(s, author, d.id)
        return task.id


async def test_full_cycle(db, people):
    admin, aziz = people["admin"], people["aziz"]
    tid = await make_task(db, admin, aziz)
    async with db.session() as s:
        task = await s.get(Task, tid)
        assert task.status == TaskStatus.PENDING_ACCEPTANCE
        assert task.title == "Собрать тумбу"
    # сотрудник получил задачу с вложением
    n = await notifications_for(db, aziz)
    assert n and n[-1].media and n[-1].media[0]["file_id"] == "PHOTO1"
    assert "Новая задача" in n[-1].text

    # чужой сотрудник не может принять
    with pytest.raises(AccessDenied):
        async with db.session() as s:
            await T.accept_with_deadline(s, people["bek"], tid, utcnow() + timedelta(days=2))

    deadline = utcnow() + timedelta(days=2)
    async with db.session() as s:
        task = await T.accept_with_deadline(s, aziz, tid, deadline)
        assert task.status == TaskStatus.IN_PROGRESS
        assert task.accepted_at and task.deadline == deadline.replace(microsecond=deadline.microsecond)
        kinds = sorted(r.kind for r in (await s.scalars(select(Reminder).where(
            Reminder.task_id == tid, Reminder.cancelled.is_(False), Reminder.sent_at.is_(None)))).all())
        assert kinds == ["h1", "h24"]  # настройки по умолчанию
    assert "принял задачу" in (await notifications_for(db, admin))[-1].text

    async with db.session() as s:
        await T.mark_progress(s, aziz, tid)
        await T.add_comment(s, aziz, tid, T.Content("Промежуточный отчёт", [VIDEO]), kind="progress")

    # пустую сдачу нельзя (фото — по желанию, это проверяется отдельно)
    with pytest.raises(T.TaskError):
        async with db.session() as s:
            await T.submit(s, aziz, tid, T.Content("", []))

    async with db.session() as s:
        sub = await T.submit(s, aziz, tid, T.Content("Готово", [PHOTO, VIDEO]))
        assert sub.version == 1
    async with db.session() as s:
        assert (await s.get(Task, tid)).status == TaskStatus.REVIEW
    review_note = (await notifications_for(db, admin))[-1]
    assert len(review_note.media) == 2 and "На проверку" in review_note.text

    # сотрудник не может принять свою работу; возврат требует замечания
    with pytest.raises(AccessDenied):
        async with db.session() as s:
            await T.approve_work(s, aziz, tid)
    with pytest.raises(T.TaskError):
        async with db.session() as s:
            await T.return_work(s, admin, tid, "  ")

    async with db.session() as s:
        task = await T.return_work(s, admin, tid, "Направляющие перекошены")
        assert task.status == TaskStatus.REWORK and task.rework_count == 1

    async with db.session() as s:
        sub2 = await T.submit(s, aziz, tid, T.Content("Исправил", [PHOTO]))
        assert sub2.version == 2
    async with db.session() as s:
        task = await T.approve_work(s, admin, tid)
        assert task.status == TaskStatus.DONE and task.completed_by_id == admin.id
        subs = (await s.scalars(select(Submission).where(Submission.task_id == tid).order_by(Submission.version))).all()
        # предыдущая версия и замечание сохранены
        assert [x.decision for x in subs] == ["returned", "accepted"]
        assert subs[0].decision_note == "Направляющие перекошены"
        types = [e.type for e in (await s.scalars(select(AuditEvent).where(AuditEvent.task_id == tid)
                                                   .order_by(AuditEvent.id))).all()]
    assert types == ["created", "sent", "accepted", "deadline_set", "progress", "comment", "submitted", "returned",
                     "submitted", "work_accepted"]
    # финальный статус нельзя изменить
    with pytest.raises(T.TaskError):
        async with db.session() as s:
            await T.cancel_task(s, admin, tid, "поздно")


async def test_reject_and_reassign(db, people):
    admin, aziz, bek = people["admin"], people["aziz"], people["bek"]
    tid = await make_task(db, admin, aziz)
    with pytest.raises(T.TaskError):
        async with db.session() as s:
            await T.reject_task(s, aziz, tid, "")
    async with db.session() as s:
        task = await T.reject_task(s, aziz, tid, "Нет материалов")
        assert task.status == TaskStatus.REJECTED
    assert "Нет материалов" in (await notifications_for(db, admin))[-1].text
    async with db.session() as s:
        task = await T.reassign(s, admin, tid, bek.id)
        assert task.status == TaskStatus.PENDING_ACCEPTANCE and task.assignee_id == bek.id
    assert "переназначена" in (await notifications_for(db, aziz))[-1].text
    assert "Новая задача" in (await notifications_for(db, bek))[-1].text


async def test_hard_deadline_requires_approval(db, people):
    admin, aziz = people["admin"], people["aziz"]
    hard = utcnow() + timedelta(days=1)
    tid = await make_task(db, admin, aziz, desired_deadline=hard, deadline_is_hard=True)
    async with db.session() as s:
        task = await T.accept_with_deadline(s, aziz, tid, hard + timedelta(days=2))
        assert task.status == TaskStatus.DEADLINE_APPROVAL and task.deadline is None
    note = (await notifications_for(db, admin))[-1]
    assert "согласование" in note.text
    req_id = int(note.markup["data"]["inline_keyboard"][0][0]["callback_data"].split(":")[-1])
    async with db.session() as s:
        task, _ = await T.decide_deadline_request(s, admin, tid, req_id, approve=False)
        assert task.status == TaskStatus.PENDING_ACCEPTANCE
    # в пределах предельного срока — сразу в работу
    async with db.session() as s:
        task = await T.accept_with_deadline(s, aziz, tid, hard - timedelta(hours=1))
        assert task.status == TaskStatus.IN_PROGRESS


async def test_extension_request(db, people):
    admin, aziz = people["admin"], people["aziz"]
    tid = await make_task(db, admin, aziz)
    dl = utcnow() + timedelta(days=1)
    async with db.session() as s:
        await T.accept_with_deadline(s, aziz, tid, dl)
    new = dl + timedelta(days=3)
    async with db.session() as s:
        await T.request_extension(s, aziz, tid, new, "Ждём фурнитуру")
    with pytest.raises(T.TaskError):  # второй запрос до решения по первому
        async with db.session() as s:
            await T.request_extension(s, aziz, tid, new, "ещё")
    async with db.session() as s:
        assert (await s.get(Task, tid)).deadline == dl  # до согласования срок прежний
    note = (await notifications_for(db, admin))[-1]
    req_id = int(note.markup["data"]["inline_keyboard"][0][0]["callback_data"].split(":")[-1])
    async with db.session() as s:
        task, _ = await T.decide_deadline_request(s, admin, tid, req_id, approve=True)
        assert task.deadline == new


async def test_reminders_and_overdue(db, people):
    admin, aziz = people["admin"], people["aziz"]
    async with db.session() as s:
        await set_setting(s, "reminders", {"h24": True, "h3": True, "h1": True})
    tid = await make_task(db, admin, aziz)
    now = utcnow()
    # срок ближе 24 часов → напоминание за 24 часа не создаётся
    async with db.session() as s:
        await T.accept_with_deadline(s, aziz, tid, now + timedelta(hours=5))
        kinds = sorted(r.kind for r in (await s.scalars(select(Reminder).where(
            Reminder.task_id == tid, Reminder.cancelled.is_(False)))).all())
        assert kinds == ["h1", "h3"]
    before = len(await notifications_for(db, aziz))
    # через 2,5 часа срабатывает «за 3 часа»; повторный прогон не дублирует
    async with db.session() as s:
        assert await process_reminders(s, now + timedelta(hours=2, minutes=30)) == 1
    async with db.session() as s:
        assert await process_reminders(s, now + timedelta(hours=2, minutes=31)) == 0
    after = await notifications_for(db, aziz)
    assert len(after) == before + 1 and "за 3 часа" in after[-1].text

    # дедлайн прошёл → просрочка (без закрытия задачи), уведомлены оба
    later = now + timedelta(hours=6)
    async with db.session() as s:
        assert await process_overdue(s, later) == 1
    async with db.session() as s:
        assert await process_overdue(s, later) == 0
        task = await s.get(Task, tid)
        assert task.status == TaskStatus.IN_PROGRESS and task.was_overdue and task.overdue_since
    assert "просрочена" in (await notifications_for(db, admin))[-1].text.lower()
    # непосланное «за 1 час» после смены срока устаревает
    async with db.session() as s:
        await T.admin_set_deadline(s, admin, tid, later + timedelta(days=1))
    async with db.session() as s:
        stale = (await s.scalars(select(Reminder).where(Reminder.task_id == tid, Reminder.kind == "h1",
                                                         Reminder.cancelled.is_(True)))).all()
        assert stale


async def test_quiet_hours_postpone(db, people):
    admin, aziz = people["admin"], people["aziz"]
    async with db.session() as s:
        await set_setting(s, "quiet_hours", {"start": "22:00", "end": "08:00"})
    tid = await make_task(db, admin, aziz)
    tz = ZoneInfo("Asia/Tashkent")
    night = datetime(2030, 1, 10, 23, 0, tzinfo=tz)
    async with db.session() as s:
        s.add(Reminder(task_id=tid, kind="accept", due_at=night))
    async with db.session() as s:
        assert await process_reminders(s, night) == 0
        r = await s.scalar(select(Reminder).where(Reminder.task_id == tid, Reminder.due_at > night))
        assert r.due_at.astimezone(tz).hour == 8


async def test_concurrent_review_conflict(db, people):
    """Два администратора одновременно решают по одной задаче — второе решение отклоняется."""
    owner, admin, aziz = people["owner"], people["admin"], people["aziz"]
    tid = await make_task(db, admin, aziz)
    async with db.session() as s:
        await T.accept_with_deadline(s, aziz, tid, utcnow() + timedelta(days=1))
    async with db.session() as s:
        await T.submit(s, aziz, tid, T.Content("", [PHOTO]))
    # Второй админ открыл задачу (прочитал версию), первый успел принять работу
    s2 = db.sessionmaker()
    try:
        stale = await s2.get(Task, tid)
        async with db.session() as s1:
            await T.approve_work(s1, owner, tid)
        # повторное действие через сервис видит актуальный статус и отказывает
        with pytest.raises(T.TaskError):
            async with db.session() as s3:
                await T.return_work(s3, admin, tid, "не так")
        # а прямая запись по устаревшей версии отклоняется оптимистичной блокировкой
        stale.status = TaskStatus.REWORK.value
        with pytest.raises(StaleDataError):
            await s2.flush()
    finally:
        await s2.rollback()
        await s2.close()
    async with db.session() as s:
        task = await s.get(Task, tid)
        assert task.status == TaskStatus.DONE and task.completed_by_id == owner.id


async def test_media_optional_by_default(db, people):
    admin, aziz = people["admin"], people["aziz"]
    tid = await make_task(db, admin, aziz, category="Сборка")
    async with db.session() as s:
        await T.accept_with_deadline(s, aziz, tid, utcnow() + timedelta(days=1))
    with pytest.raises(T.TaskError):
        async with db.session() as s:
            await T.submit(s, aziz, tid, T.Content("", []))
    async with db.session() as s:
        sub = await T.submit(s, aziz, tid, T.Content("Собрал, всё работает", []))
        assert sub.version == 1


async def test_media_required_category(db, people):
    from bolta.services.settings import set_setting

    admin, aziz = people["admin"], people["aziz"]
    async with db.session() as s:
        await set_setting(s, "media_required_categories", ["Замер"])
    tid = await make_task(db, admin, aziz, category="Замер")
    async with db.session() as s:
        await T.accept_with_deadline(s, aziz, tid, utcnow() + timedelta(days=1))
    with pytest.raises(T.TaskError, match="фото или видео"):
        async with db.session() as s:
            await T.submit(s, aziz, tid, T.Content("Замерил", []))
    async with db.session() as s:
        sub = await T.submit(s, aziz, tid, T.Content("Замерил", [PHOTO]))
        assert sub.version == 1


async def test_employee_cannot_create_or_manage(db, people):
    aziz, admin = people["aziz"], people["admin"]
    with pytest.raises(AccessDenied):
        async with db.session() as s:
            await T.create_draft(s, aziz)
    tid = await make_task(db, admin, people["bek"])
    with pytest.raises(AccessDenied):
        async with db.session() as s:
            await T.cancel_task(s, aziz, tid, "x")


async def test_weekly_report_with_ai(db, people, monkeypatch):
    from bolta.config import get_config
    from bolta.scheduler import daily_report, weekly_report
    from bolta.services import ai as AI

    admin, aziz = people["admin"], people["aziz"]
    tid = await make_task(db, admin, aziz)
    async with db.session() as s:
        await T.accept_with_deadline(s, aziz, tid, utcnow() + timedelta(hours=10))
    async with db.session() as s:
        await T.submit(s, aziz, tid, T.Content("", [PHOTO]))
    async with db.session() as s:
        await T.return_work(s, admin, tid, "Не закреплены петли")

    seen = {}

    async def fake_summarize(report):
        seen["report"] = report
        return "• Петли — повторяющееся замечание"

    monkeypatch.setattr(get_config(), "ai_disabled", False)
    monkeypatch.setattr(AI, "summarize", fake_summarize)
    tz = ZoneInfo("Asia/Tashkent")
    monday = datetime(2026, 12, 21, 9, 30, tzinfo=tz)  # понедельник после 09:00
    async with db.session() as s:
        assert await weekly_report(s, monday.astimezone(UTC_)) is True
    async with db.session() as s:
        assert await weekly_report(s, monday.astimezone(UTC_)) is False  # один раз в неделю
    note = (await notifications_for(db, people["owner"]))[-1].text
    assert "Недельный отчёт" in note and "Не закреплены петли" in note and "Выводы ИИ" in note
    # аналитика — только супер-админам: менеджер недельный отчёт не получает
    assert not any("Недельный отчёт" in n.text for n in await notifications_for(db, admin))
    assert "<b>" not in seen["report"]  # в ИИ уходит текст без разметки

    async with db.session() as s:
        assert await daily_report(s, utcnow()) in (True, False)


async def test_roles_manager_assigns_only_employees(db, people):
    from bolta.domain import permissions as P
    from bolta.services import users as U

    owner, admin, aziz = people["owner"], people["admin"], people["aziz"]
    # менеджер: только сотрудникам, без аналитики; супер-админ — кому угодно
    assert P.can_assign_to(admin, aziz) and not P.can_assign_to(admin, owner)
    assert P.can_assign_to(owner, admin) and P.can_view_stats(owner) and not P.can_view_stats(admin)
    async with db.session() as s:
        names = {u.name for u in await U.active_users(s, assignable_by=admin)}
        assert names == {"Азиз — сборка", "Бек — монтаж"}
    async with db.session() as s:
        draft = await T.create_draft(s, admin, T.Content("Проверить склад", []))
        draft.assignee_id = owner.id
        did = draft.id
    with pytest.raises(AccessDenied):
        async with db.session() as s:
            await T.send_task(s, admin, did)
    # задачи менеджера видит супер-админ
    tid = await make_task(db, admin, aziz)
    async with db.session() as s:
        task = await T.get_task(s, tid)
        assert P.can_view_task(owner, task)
    # супер-админ назначает роли; менеджер — нет
    async with db.session() as s:
        bek = await s.get(User, people["bek"].id)
        await U.set_role(s, owner, bek, Role.OWNER)
        assert bek.role == Role.OWNER
    with pytest.raises(AccessDenied):
        async with db.session() as s:
            await U.set_role(s, admin, await s.get(User, aziz.id), Role.ADMIN)


async def test_digest_off_skips_daily_and_weekly(db, people):
    """Супер-админ может отключить сводки конкретному человеку — ни ежедневная, ни недельная не приходят."""
    from bolta.scheduler import daily_report, weekly_report
    from bolta.services.settings import set_setting

    owner, admin = people["owner"], people["admin"]
    await make_task(db, owner, people["aziz"])  # есть активная задача — сводка не пустая
    await make_task(db, admin, people["aziz"])
    async with db.session() as s:
        (await s.get(User, owner.id)).digest_off = True
        await set_setting(s, "daily_report_time", "09:00")
    tz = ZoneInfo("Asia/Tashkent")
    monday = datetime(2026, 12, 21, 9, 30, tzinfo=tz).astimezone(UTC_)
    async with db.session() as s:
        assert await daily_report(s, monday) is True
    async with db.session() as s:
        assert await weekly_report(s, monday) is True
    owner_notes = [n.text for n in await notifications_for(db, owner)]
    assert not any("Недельный отчёт" in t or "Сводка" in t for t in owner_notes)
    assert any("Сводка" in n.text for n in await notifications_for(db, admin))  # остальным — как раньше
