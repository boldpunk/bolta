"""Бизнес-логика задач. Каждая операция:
1) проверяет права и допустимость перехода статуса;
2) меняет данные и пишет событие в журнал;
3) ставит уведомления в outbox — всё в одной транзакции.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from bolta.db.models import (
    Attachment,
    AuditEvent,
    Comment,
    DeadlineRequest,
    Submission,
    Task,
    TaskParticipant,
    User,
)
from bolta.domain import permissions as P
from bolta.domain.statuses import (
    FINAL_STATUSES,
    WORKING_STATUSES,
    Perm,
    Priority,
    Role,
    TaskStatus,
    UserStatus,
    can_transition,
    task_code,
)
from bolta.domain.timeutil import fmt_dt, fmt_duration, get_tz, utcnow
from bolta.services import reminders as R
from bolta.services.notify import enqueue, log_event, media_item
from bolta.services.settings import get_setting, get_timezone_name
from bolta.services.users import owners
from bolta.ui import keyboards as K
from bolta.ui.render import h, task_card

VISUAL_KINDS = {"photo", "video", "video_note", "animation"}


class TaskError(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


@dataclass
class Content:
    """Содержимое одного или нескольких сообщений: текст + вложения."""

    text: str = ""
    attachments: list[dict[str, Any]] = field(default_factory=list)

    def add(self, text: str | None, attachment: dict[str, Any] | None) -> None:
        if text:
            self.text = f"{self.text}\n{text}".strip()
        if attachment:
            self.attachments.append(attachment)

    @property
    def empty(self) -> bool:
        return not self.text and not self.attachments

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "attachments": self.attachments}

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> Content:
        d = d or {}
        return cls(text=d.get("text", ""), attachments=list(d.get("attachments", [])))


# --- вспомогательные --------------------------------------------------------------------


async def tz_for(session: AsyncSession, user: User | None = None) -> ZoneInfo:
    name = await get_timezone_name(session)
    return get_tz(user.timezone if user and user.timezone else None, name)


async def get_task(session: AsyncSession, task_id: int) -> Task:
    """Отправленная задача (черновики доступны только через get_draft)."""
    task = await session.get(Task, task_id, populate_existing=True)
    if task is None or task.status == TaskStatus.DRAFT:
        raise TaskError("Задача не найдена.")
    return task


def _require_status(task: Task, *allowed: TaskStatus) -> None:
    if TaskStatus(task.status) not in allowed:
        raise TaskError("Действие недоступно: статус задачи уже изменился. Обновите карточку.")


def _move(task: Task, dst: TaskStatus) -> None:
    if not can_transition(task.status, dst):
        raise TaskError("Недопустимое изменение статуса.")
    task.status = dst.value


async def counts(session: AsyncSession, task_id: int) -> tuple[int, int]:
    a = await session.scalar(select(func.count(Attachment.id)).where(Attachment.task_id == task_id))
    c = await session.scalar(select(func.count(Comment.id)).where(Comment.task_id == task_id))
    return a or 0, c or 0


async def task_admins(session: AsyncSession, task: Task) -> list[User]:
    """Кому из руководителей сообщать о событиях задачи: автору, а если он недоступен — главным администраторам."""
    if task.author and task.author.status == UserStatus.ACTIVE:
        return [task.author]
    return await owners(session)


async def reviewers(session: AsyncSession, task: Task) -> list[User]:
    policy = await get_setting(session, "review_policy")
    result = {u.id: u for u in await task_admins(session, task)}
    if policy == "any_admin":
        admins = (await session.scalars(
            select(User).where(User.status == UserStatus.ACTIVE, User.role.in_([Role.OWNER, Role.ADMIN]))
        )).all()
        for u in admins:
            if P.can_review_task(u, task, policy):
                result[u.id] = u
    found = [u for u in result.values() if u.id != task.assignee_id]
    # Постановщик назначил задачу сам себе — проверяют главные администраторы
    return found or [u for u in await owners(session) if u.id != task.assignee_id]


async def members(session: AsyncSession, task: Task) -> list[User]:
    users = []
    if task.assignee:
        users.append(task.assignee)
    users += [p.user for p in task.participants]
    return users


async def notify_card(session: AsyncSession, task: Task, user: User, header: str, *,
                      media: list[dict] | None = None, markup=None, full: bool = False) -> None:
    tz = await tz_for(session, user)
    policy = await get_setting(session, "review_policy")
    att, com = await counts(session, task.id)
    text = task_card(task, tz, attachments=att, comments=com, header=header, full=full)
    if markup is None:
        markup = K.task_actions(task, user, review_policy=policy, has_attachments=att > 0, compact=True)
    enqueue(session, user, text, markup, media)


def _save_attachments(session: AsyncSession, task: Task, actor: User, items: list[dict[str, Any]], *,
                      submission_id: int | None = None, comment_id: int | None = None) -> list[Attachment]:
    result = []
    for it in items:
        a = Attachment(
            task_id=task.id,
            submission_id=submission_id,
            comment_id=comment_id,
            kind=it["kind"],
            file_id=it["file_id"],
            file_unique_id=it.get("file_unique_id"),
            file_name=it.get("file_name"),
            mime_type=it.get("mime_type"),
            file_size=it.get("file_size"),
            caption=it.get("caption"),
            transcript=it.get("transcript"),
            uploaded_by_id=actor.id,
        )
        session.add(a)
        result.append(a)
    return result


# --- черновик и отправка ---------------------------------------------------------------


async def create_draft(session: AsyncSession, author: User, content: Content | None = None) -> Task:
    P.require(P.has_perm(author, Perm.CREATE_TASKS), "У вас нет права создавать задачи.")
    task = Task(author_id=author.id, status=TaskStatus.DRAFT, priority="normal", description="")
    session.add(task)
    await session.flush()
    await session.refresh(task)
    if content:
        await append_to_draft(session, author, task, content)
    return task


async def get_draft(session: AsyncSession, author: User, draft_id: int) -> Task:
    task = await session.get(Task, draft_id, populate_existing=True)
    if task is None or task.status != TaskStatus.DRAFT:
        raise TaskError("Черновик не найден или уже отправлен.")
    P.require(task.author_id == author.id)
    return task


async def append_to_draft(session: AsyncSession, author: User, task: Task, content: Content) -> None:
    P.require(task.author_id == author.id)
    if content.text:
        task.description = f"{task.description}\n\n{content.text}".strip()
    _save_attachments(session, task, author, content.attachments)
    await session.flush()


def suggest_title(text: str, attachments: list[dict] | None = None) -> str:
    """Название по содержанию: первая фраза описания (ИИ-подсказка подключается на этапе 2)."""
    text = (text or "").strip()
    if not text:
        kinds = {a["kind"] for a in attachments or []}
        if "voice" in kinds or "video_note" in kinds:
            return "Задача по голосовому сообщению"
        if kinds & {"photo", "video"}:
            return "Задача по фото/видео"
        return "Новая задача"
    first = text.split("\n", 1)[0]
    for sep in (". ", "! ", "? "):
        if sep in first:
            first = first.split(sep, 1)[0]
    first = first.strip(" .!?:;-")
    if len(first) > 80:
        first = first[:80].rsplit(" ", 1)[0] + "…"
    return first[:1].upper() + first[1:]


async def draft_attachments(session: AsyncSession, task_id: int) -> list[Attachment]:
    return list((await session.scalars(
        select(Attachment).where(Attachment.task_id == task_id, Attachment.submission_id.is_(None),
                                 Attachment.comment_id.is_(None)).order_by(Attachment.id)
    )).all())


async def delete_draft(session: AsyncSession, author: User, draft_id: int) -> None:
    task = await get_draft(session, author, draft_id)
    for a in await draft_attachments(session, task.id):
        await session.delete(a)
    await session.delete(task)


async def set_participants(session: AsyncSession, task: Task, user_ids: list[int]) -> None:
    task.participants = [TaskParticipant(user_id=uid) for uid in user_ids if uid != task.assignee_id]


async def send_task(session: AsyncSession, actor: User, draft_id: int) -> Task:
    task = await get_draft(session, actor, draft_id)
    P.require(P.has_perm(actor, Perm.CREATE_TASKS), "У вас нет права создавать задачи.")
    if not task.assignee_id:
        raise TaskError("Выберите исполнителя.")
    assignee = await session.get(User, task.assignee_id)
    if not P.is_active(assignee):
        raise TaskError("Исполнитель не активен. Выберите другого.")
    P.require(P.can_assign_to(actor, assignee), "Менеджер может ставить задачи только сотрудникам.")
    if not task.title.strip():
        task.title = suggest_title(task.description)
    if task.desired_deadline and task.desired_deadline <= utcnow():
        raise TaskError("Желаемый срок уже прошёл. Измените срок.")
    now = utcnow()
    _move(task, TaskStatus.PENDING_ACCEPTANCE)
    task.sent_at = now
    await session.flush()
    log_event(session, "created", task=task, actor=actor, title=task.title)
    log_event(session, "sent", task=task, actor=actor, to=assignee.name)
    await R.schedule_accept_nag(session, task, now)
    media = [media_item(a) for a in await draft_attachments(session, task.id)]
    await notify_card(session, task, assignee, "📨 Новая задача", media=media, full=True)
    for p in task.participants:
        await notify_card(session, task, p.user, "👥 Вы добавлены участником задачи", media=media, full=True)
    return task


# --- принятие, срок, отклонение -------------------------------------------------------


async def accept_with_deadline(session: AsyncSession, actor: User, task_id: int, deadline: datetime) -> Task:
    task = await get_task(session, task_id)
    P.require(P.is_assignee(actor, task), "Принять задачу может только назначенный исполнитель.")
    _require_status(task, TaskStatus.PENDING_ACCEPTANCE)
    now = utcnow()
    if deadline <= now:
        raise TaskError("Срок должен быть в будущем.")
    task.accepted_at = task.accepted_at or now
    await R.cancel_reminders(session, task.id, ("accept",))
    log_event(session, "accepted", task=task, actor=actor)
    if task.deadline_is_hard and task.desired_deadline and deadline > task.desired_deadline:
        req = DeadlineRequest(task_id=task.id, requested_by_id=actor.id, kind="initial",
                              proposed=deadline, previous=task.desired_deadline)
        session.add(req)
        _move(task, TaskStatus.DEADLINE_APPROVAL)
        await session.flush()
        log_event(session, "deadline_proposed", task=task, actor=actor, deadline=deadline)
        for adm in await task_admins(session, task):
            atz = await tz_for(session, adm)
            enqueue(session, adm,
                    f"⏳ <b>{task_code(task.id)} · {h(task.title)}</b>\n{h(actor.name)} принял задачу и предлагает срок "
                    f"<b>{fmt_dt(deadline, atz, True)}</b> — позже предельного "
                    f"({fmt_dt(task.desired_deadline, atz, True)}). Требуется согласование.",
                    K.deadline_request_kb(task.id, req.id))
        return task
    _move(task, TaskStatus.IN_PROGRESS)
    task.deadline = deadline
    task.started_at = now
    await session.flush()
    log_event(session, "deadline_set", task=task, actor=actor, deadline=deadline)
    await R.schedule_deadline_reminders(session, task, now)
    for adm in await task_admins(session, task):
        atz = await tz_for(session, adm)
        enqueue(session, adm,
                f"✅ <b>{task_code(task.id)} · {h(task.title)}</b>\n{h(actor.name)} принял задачу.\n"
                f"Срок: <b>{fmt_dt(deadline, atz, True)}</b>",
                K.open_task_kb(task.id))
    return task


async def reject_task(session: AsyncSession, actor: User, task_id: int, reason: str) -> Task:
    task = await get_task(session, task_id)
    P.require(P.is_assignee(actor, task), "Отклонить задачу может только назначенный исполнитель.")
    _require_status(task, TaskStatus.PENDING_ACCEPTANCE)
    if not reason.strip():
        raise TaskError("Укажите причину отказа.")
    _move(task, TaskStatus.REJECTED)
    await R.cancel_reminders(session, task.id)
    await session.flush()
    log_event(session, "rejected", task=task, actor=actor, reason=reason)
    for adm in await task_admins(session, task):
        enqueue(session, adm,
                f"✋ <b>{task_code(task.id)} · {h(task.title)}</b>\n{h(actor.name)} отклонил задачу.\n"
                f"Причина: {h(reason)}",
                K.rejected_kb(task.id))
    return task


async def decide_deadline_request(session: AsyncSession, actor: User, task_id: int, req_id: int,
                                  approve: bool) -> tuple[Task, DeadlineRequest]:
    task = await get_task(session, task_id)
    P.require(P.can_manage_task(actor, task), "Согласовывать сроки может постановщик задачи.")
    req = await session.get(DeadlineRequest, req_id)
    if req is None or req.task_id != task.id:
        raise TaskError("Запрос не найден.")
    if req.status != "pending":
        raise TaskError("Запрос уже рассмотрен.")
    now = utcnow()
    req.status = "approved" if approve else "declined"
    req.decided_by_id = actor.id
    req.decided_at = now
    assignee = task.assignee
    etz = await tz_for(session, assignee)
    if req.kind == "initial":
        _require_status(task, TaskStatus.DEADLINE_APPROVAL)
        if approve:
            if req.proposed <= now:
                raise TaskError("Предложенный срок уже прошёл — отклоните запрос, чтобы сотрудник выбрал новый.")
            _move(task, TaskStatus.IN_PROGRESS)
            task.deadline = req.proposed
            task.started_at = now
            await session.flush()
            log_event(session, "deadline_approved", task=task, actor=actor, deadline=req.proposed)
            await R.schedule_deadline_reminders(session, task, now)
            await notify_card(session, task, assignee,
                              f"✅ Срок согласован: {fmt_dt(req.proposed, etz, True)}. Задача в работе.")
        else:
            _move(task, TaskStatus.PENDING_ACCEPTANCE)
            await session.flush()
            log_event(session, "deadline_declined", task=task, actor=actor)
            enqueue(session, assignee,
                    f"❌ <b>{task_code(task.id)} · {h(task.title)}</b>\nПредложенный срок не согласован. "
                    f"Выберите срок не позже {fmt_dt(task.desired_deadline, etz, True)}.",
                    K.deadline_picker("accept", task.id, admin_deadline=task.desired_deadline, tz=etz))
    else:
        if approve:
            if TaskStatus(task.status) in FINAL_STATUSES:
                raise TaskError("Задача уже закрыта.")
            task.deadline = req.proposed
            if req.proposed > now:
                task.overdue_since = None
            await session.flush()
            log_event(session, "extension_approved", task=task, actor=actor, deadline=req.proposed)
            await R.schedule_deadline_reminders(session, task, now)
            await notify_card(session, task, assignee,
                              f"✅ Перенос срока согласован: {fmt_dt(req.proposed, etz, True)}")
        else:
            log_event(session, "extension_declined", task=task, actor=actor)
            await notify_card(session, task, assignee, "❌ Перенос срока не согласован. Срок прежний.")
    return task, req


async def request_extension(session: AsyncSession, actor: User, task_id: int, proposed: datetime, reason: str) -> Task:
    task = await get_task(session, task_id)
    P.require(P.is_assignee(actor, task), "Запросить перенос может исполнитель задачи.")
    _require_status(task, *WORKING_STATUSES)
    if proposed <= utcnow():
        raise TaskError("Новый срок должен быть в будущем.")
    pending = await session.scalar(select(DeadlineRequest).where(
        DeadlineRequest.task_id == task.id, DeadlineRequest.status == "pending"))
    if pending:
        raise TaskError("Предыдущий запрос на перенос ещё не рассмотрен.")
    req = DeadlineRequest(task_id=task.id, requested_by_id=actor.id, kind="extension",
                          proposed=proposed, previous=task.deadline, reason=reason)
    session.add(req)
    await session.flush()
    log_event(session, "extension_requested", task=task, actor=actor, deadline=proposed, reason=reason)
    for adm in await task_admins(session, task):
        atz = await tz_for(session, adm)
        enqueue(session, adm,
                f"🗓 <b>{task_code(task.id)} · {h(task.title)}</b>\n{h(actor.name)} просит перенести срок\n"
                f"с {fmt_dt(task.deadline, atz, True)} на <b>{fmt_dt(proposed, atz, True)}</b>.\n"
                f"Причина: {h(reason)}",
                K.deadline_request_kb(task.id, req.id))
    return task


async def admin_set_deadline(session: AsyncSession, actor: User, task_id: int, deadline: datetime) -> Task:
    task = await get_task(session, task_id)
    P.require(P.can_manage_task(actor, task), "Изменять срок может постановщик задачи.")
    _require_status(task, TaskStatus.IN_PROGRESS, TaskStatus.REWORK, TaskStatus.REVIEW)
    now = utcnow()
    if deadline <= now:
        raise TaskError("Срок должен быть в будущем.")
    old = task.deadline
    task.deadline = deadline
    task.overdue_since = None
    # Любые открытые запросы на перенос теряют смысл
    for req in (await session.scalars(select(DeadlineRequest).where(
            DeadlineRequest.task_id == task.id, DeadlineRequest.status == "pending"))).all():
        req.status = "superseded"
    await session.flush()
    log_event(session, "deadline_changed", task=task, actor=actor, deadline=deadline,
              previous=old.isoformat() if old else None)
    await R.schedule_deadline_reminders(session, task, now)
    etz = await tz_for(session, task.assignee)
    await notify_card(session, task, task.assignee, f"🗓 Срок изменён постановщиком: {fmt_dt(deadline, etz, True)}")
    return task


# --- ход работы и комментарии ---------------------------------------------------------


async def mark_progress(session: AsyncSession, actor: User, task_id: int) -> Task:
    task = await get_task(session, task_id)
    P.require(P.is_assignee(actor, task))
    _require_status(task, *WORKING_STATUSES)
    log_event(session, "progress", task=task, actor=actor)
    for adm in await task_admins(session, task):
        enqueue(session, adm, f"🔧 <b>{task_code(task.id)} · {h(task.title)}</b>\n{h(actor.name)}: работа продолжается.",
                K.open_task_kb(task.id))
    return task


async def add_comment(session: AsyncSession, actor: User, task_id: int, content: Content, *,
                      kind: str = "comment", to_user_id: int | None = None) -> Comment:
    task = await get_task(session, task_id)
    if content.empty:
        raise TaskError("Пустой комментарий.")
    member = P.is_member(actor, task)
    staff = P.can_manage_task(actor, task) or P.can_review_task(actor, task, await get_setting(session, "review_policy"))
    if kind == "answer":
        P.require(staff or member)
    else:
        P.require(member or staff, "Вы не участвуете в этой задаче.")
    if TaskStatus(task.status) in FINAL_STATUSES:
        raise TaskError("Задача закрыта, комментарии не принимаются.")
    comment = Comment(task_id=task.id, author_id=actor.id, kind=kind, text=content.text)
    session.add(comment)
    await session.flush()
    atts = _save_attachments(session, task, actor, content.attachments, comment_id=comment.id)
    await session.flush()
    log_event(session, kind if kind in ("question", "answer") else "comment", task=task, actor=actor,
              text=content.text or None, files=len(atts) or None)

    labels = {"comment": "💬 Комментарий", "question": "❓ Вопрос по задаче", "answer": "💬 Ответ",
              "progress": "📝 Промежуточный отчёт"}
    head = (f"{labels.get(kind, '💬')} · <b>{task_code(task.id)} · {h(task.title)}</b>\n"
            f"от {h(actor.name)}")
    body = f"\n\n{h(content.text)}" if content.text else ""
    media = [media_item(a) for a in atts]

    if kind == "answer" and to_user_id:
        targets = [await session.get(User, to_user_id)]
    elif member and not staff:
        targets = await task_admins(session, task)
    else:
        targets = await members(session, task)
        if member:  # участник-админ пишет — уведомить и автора
            targets += await task_admins(session, task)
    sent = set()
    for u in targets:
        if u is None or u.id == actor.id or u.id in sent:
            continue
        sent.add(u.id)
        markup = K.answer_kb(task.id, actor.id) if kind == "question" else K.open_task_kb(task.id)
        if kind == "comment" and u.id != task.assignee_id and P.can_manage_task(u, task):
            markup = K.answer_kb(task.id, actor.id)
        enqueue(session, u, head + body, markup, media)
    return comment


# --- сдача и приёмка -----------------------------------------------------------------


async def media_required(session: AsyncSession, task: Task) -> bool:
    required = await get_setting(session, "media_required_categories") or []
    return bool(task.category) and task.category in required


async def submit(session: AsyncSession, actor: User, task_id: int, content: Content) -> Submission:
    task = await get_task(session, task_id)
    P.require(P.is_assignee(actor, task), "Отправить на проверку может ответственный исполнитель.")
    _require_status(task, *WORKING_STATUSES)
    if await media_required(session, task) and not any(a["kind"] in VISUAL_KINDS for a in content.attachments):
        raise TaskError("Для этой категории нужно приложить хотя бы одно фото или видео результата.")
    if content.empty:
        raise TaskError("Опишите результат или приложите материалы.")
    now = utcnow()
    last = await session.scalar(select(func.max(Submission.version)).where(Submission.task_id == task.id)) or 0
    sub = Submission(task_id=task.id, version=last + 1, submitted_by_id=actor.id,
                     comment=content.text or None, submitted_at=now, deadline_at_submit=task.deadline)
    session.add(sub)
    await session.flush()
    atts = _save_attachments(session, task, actor, content.attachments, submission_id=sub.id)
    _move(task, TaskStatus.REVIEW)
    task.submitted_at = now
    await session.flush()
    log_event(session, "submitted", task=task, actor=actor, version=sub.version, files=len(atts),
              text=content.text or None)
    media = [media_item(a) for a in atts]
    for rv in await reviewers(session, task):
        rtz = await tz_for(session, rv)
        late = ""
        if task.deadline:
            diff = now - task.deadline
            late = (f"\n⚠️ Позже срока на {fmt_duration(diff)}" if diff.total_seconds() > 0
                    else f"\nРаньше срока на {fmt_duration(diff)}")
        note = f"\n\n💬 {h(content.text)}" if content.text else ""
        header = (f"🔍 На проверку (версия {sub.version}) от {h(actor.name)}\n"
                  f"Отправлено: {fmt_dt(now, rtz)}{late}{note}\n")
        await notify_card(session, task, rv, header, media=media, full=False)
    return sub


async def _last_submission(session: AsyncSession, task_id: int) -> Submission | None:
    return await session.scalar(
        select(Submission).where(Submission.task_id == task_id).order_by(Submission.version.desc()).limit(1)
    )


DONE_STICKER = {"kind": "sticker", "asset": "done_sticker.webp"}


async def approve_work(session: AsyncSession, actor: User, task_id: int) -> Task:
    task = await get_task(session, task_id)
    P.require(P.can_review_task(actor, task, await get_setting(session, "review_policy")),
              "Вы не можете принимать результат этой задачи.")
    _require_status(task, TaskStatus.REVIEW)
    now = utcnow()
    sub = await _last_submission(session, task.id)
    if sub:
        sub.decision, sub.decided_by_id, sub.decided_at = "accepted", actor.id, now
    _move(task, TaskStatus.DONE)
    task.completed_at = now
    task.completed_by_id = actor.id
    task.overdue_since = None
    await R.cancel_reminders(session, task.id)
    await session.flush()
    log_event(session, "work_accepted", task=task, actor=actor, version=sub.version if sub else None)
    for u in await members(session, task):
        await notify_card(session, task, u, f"🎉 Работа принята ({h(actor.name)}). Задача выполнена.")
        enqueue(session, u, "", media=[DONE_STICKER])  # после карточки — по порядку очереди
    return task


async def return_work(session: AsyncSession, actor: User, task_id: int, note: str, *,
                      materials_only: bool = False) -> Task:
    task = await get_task(session, task_id)
    P.require(P.can_review_task(actor, task, await get_setting(session, "review_policy")),
              "Вы не можете проверять эту задачу.")
    _require_status(task, TaskStatus.REVIEW)
    if not note.strip():
        raise TaskError("Укажите замечание.")
    now = utcnow()
    sub = await _last_submission(session, task.id)
    decision = "materials_requested" if materials_only else "returned"
    if sub:
        sub.decision, sub.decided_by_id, sub.decided_at, sub.decision_note = decision, actor.id, now, note
    _move(task, TaskStatus.REWORK)
    if not materials_only:
        task.rework_count += 1
    await session.flush()
    log_event(session, decision, task=task, actor=actor, note=note, version=sub.version if sub else None)
    header = ("📎 Запрошены дополнительные материалы" if materials_only else "↩️ Возвращена на доработку")
    await notify_card(session, task, task.assignee, f"{header}\nЗамечание: {h(note)}")
    return task


# --- управление ----------------------------------------------------------------------


async def reassign(session: AsyncSession, actor: User, task_id: int, new_user_id: int) -> Task:
    task = await get_task(session, task_id)
    P.require(P.can_manage_task(actor, task), "Переназначать может постановщик задачи.")
    if TaskStatus(task.status) in FINAL_STATUSES or task.status == TaskStatus.REVIEW:
        raise TaskError("Эту задачу сейчас нельзя переназначить.")
    new = await session.get(User, new_user_id)
    if not P.is_active(new):
        raise TaskError("Сотрудник не активен.")
    P.require(P.can_assign_to(actor, new), "Менеджер может ставить задачи только сотрудникам.")
    old = task.assignee
    _move(task, TaskStatus.PENDING_ACCEPTANCE)
    task.assignee_id = new.id
    task.assignee = new
    task.deadline = None
    task.accepted_at = None
    task.started_at = None
    task.overdue_since = None
    task.participants = [p for p in task.participants if p.user_id != new.id]
    for req in (await session.scalars(select(DeadlineRequest).where(
            DeadlineRequest.task_id == task.id, DeadlineRequest.status == "pending"))).all():
        req.status = "superseded"
    now = utcnow()
    task.sent_at = now
    await R.cancel_reminders(session, task.id)
    await session.flush()
    await R.schedule_accept_nag(session, task, now)
    log_event(session, "reassigned", task=task, actor=actor, to=new.name, previous=old.name if old else None)
    if old and old.id != new.id:
        enqueue(session, old, f"🔁 <b>{task_code(task.id)} · {h(task.title)}</b>\nЗадача переназначена другому сотруднику.")
    media = [media_item(a) for a in await draft_attachments(session, task.id)]
    await notify_card(session, task, new, "📨 Новая задача (переназначена вам)", media=media, full=True)
    return task


async def cancel_task(session: AsyncSession, actor: User, task_id: int, reason: str) -> Task:
    task = await get_task(session, task_id)
    P.require(P.can_manage_task(actor, task), "Отменить задачу может постановщик.")
    if TaskStatus(task.status) in FINAL_STATUSES:
        raise TaskError("Задача уже закрыта.")
    if not reason.strip():
        raise TaskError("Укажите причину отмены.")
    _move(task, TaskStatus.CANCELLED)
    task.cancelled_at = utcnow()
    task.cancel_reason = reason
    task.overdue_since = None
    await R.cancel_reminders(session, task.id)
    await session.flush()
    log_event(session, "cancelled", task=task, actor=actor, reason=reason)
    for u in await members(session, task):
        enqueue(session, u, f"🚫 <b>{task_code(task.id)} · {h(task.title)}</b>\nЗадача отменена.\nПричина: {h(reason)}")
    return task


# --- чтение --------------------------------------------------------------------------


async def task_events(session: AsyncSession, task_id: int) -> list[AuditEvent]:
    return list((await session.scalars(
        select(AuditEvent).where(AuditEvent.task_id == task_id).order_by(AuditEvent.id)
    )).unique().all())


async def task_attachments(session: AsyncSession, task_id: int) -> list[Attachment]:
    return list((await session.scalars(
        select(Attachment).where(Attachment.task_id == task_id).order_by(Attachment.id)
    )).all())


async def submissions(session: AsyncSession, task_id: int) -> list[Submission]:
    return list((await session.scalars(
        select(Submission).where(Submission.task_id == task_id).order_by(Submission.version)
    )).all())


# --- заполнение черновика по разбору ИИ ------------------------------------------------


async def fill_draft_from_ai(session: AsyncSession, draft: Task, interp, tz: ZoneInfo) -> list[str]:
    """Перенести распознанные поля в черновик. Возвращает предупреждения для предпросмотра.
    Отправка остаётся за руководителем (кнопка «Отправить задачу»)."""
    notes: list[str] = []
    t = interp.task
    if t.get("title"):
        draft.title = t["title"].strip()[:256]
    ids = list(dict.fromkeys(t.get("assignee_ids") or []))
    users = [u for u in [await session.get(User, i) for i in ids] if P.is_active(u)]
    if users:
        draft.assignee_id = users[0].id
        await session.flush()
        await set_participants(session, draft, [u.id for u in users[1:]])
        if len(users) > 1:
            notes.append(f"Ответственный — {h(users[0].name)}, остальные добавлены участниками. Проверьте.")
    unresolved = t.get("unresolved_assignees") or []
    if unresolved:
        notes.append("Не удалось однозначно определить исполнителя: " + h(", ".join(unresolved)) + ". Выберите его.")
    elif not users:
        notes.append("Исполнитель не назван — выберите его.")
    if interp.deadline:
        draft.desired_deadline = interp.deadline
        if not interp.time_specified:
            notes.append(f"Время срока не названо — поставил {fmt_dt(interp.deadline, tz)}. Уточните при необходимости.")
    if t.get("priority") in {p.value for p in Priority}:
        draft.priority = t["priority"]
    categories = await get_setting(session, "categories") or []
    if t.get("category") in categories:
        draft.category = t["category"]
    crit = []
    if t.get("checklist"):
        crit += [f"☐ {item}" for item in t["checklist"]]
    if t.get("result_criteria"):
        crit.append(f"📷 {t['result_criteria']}")
    if crit:
        draft.criteria = "\n".join(crit)
    if t.get("location"):
        draft.location = t["location"][:256]
    await session.flush()
    return notes
