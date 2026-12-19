"""Управление сотрудниками и администраторами."""
from __future__ import annotations

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select

from bolta.bot.base import ask_input, on_input, safe_edit
from bolta.bot.handlers.drafts import start_collect
from bolta.config import get_config
from bolta.db.base import Database
from bolta.db.models import User
from bolta.domain import permissions as P
from bolta.domain.statuses import OPEN_STATUSES, PERM_LABELS, Perm, Role, UserStatus
from bolta.i18n import _, variants
from bolta.services import stats as S
from bolta.services import tasks as T
from bolta.services import users as U
from bolta.services.notify import log_event
from bolta.ui import keyboards as K
from bolta.ui.callbacks import ListCb, UserCb
from bolta.ui.render import h, user_card

router = Router(name="users")


def _require_manager(me: User) -> None:
    P.require(P.has_perm(me, Perm.MANAGE_USERS), _("Нет права управлять сотрудниками."))


def can_edit_profile(me: User, u: User) -> bool:
    """Имя, должность, отдел: управляющий сотрудниками — у всех, кроме владельцев; владелец — у всех, включая себя."""
    if P.is_owner(me):
        return True
    return P.has_perm(me, Perm.MANAGE_USERS) and u.role != Role.OWNER


async def users_overview(db: Database, me: User) -> tuple[str, object]:
    async with db.session() as s:
        all_users = (await s.scalars(select(User).order_by(User.display_name, User.id))).all()
    active = [u for u in all_users if u.status == UserStatus.ACTIVE]
    pending = [u for u in all_users if u.status == UserStatus.PENDING]
    inactive = [u for u in all_users if u.status in (UserStatus.BLOCKED, UserStatus.ARCHIVED)]
    b = InlineKeyboardBuilder()
    for u in active:
        icon = {"owner": "👑", "admin": "🧑‍💼"}.get(u.role, "👤")
        b.button(text=f"{icon} {u.name}" + (f" · {u.position}" if u.position else ""), callback_data=UserCb(a="card", id=u.id))
    owner = P.is_owner(me)
    if pending and owner:
        b.button(text=_("⏳ Ожидают подтверждения ({0})", len(pending)), callback_data=UserCb(a="pending", id=0))
    if inactive:
        b.button(text=_("🗄 Заблокированные и архив ({0})", len(inactive)), callback_data=UserCb(a="inactive", id=0))
    if owner:
        b.button(text=_("🔗 Создать приглашение"), callback_data=UserCb(a="invite", id=0))
    b.adjust(1)
    text = _("<b>👥 Сотрудники</b> — активных: {0}", len(active)) + "\n" + (
        _("Новый человек нажимает /start в боте — вам придёт заявка: подтвердите её и выберите роль. Или отправьте одноразовое приглашение.")
        if owner else _("Новых людей подключает супер-админ."))
    return text, b.as_markup()


@router.message(F.text.in_(variants(K.BTN_USERS)))
async def users_menu(message: Message, db: Database, me: User, state: FSMContext) -> None:
    _require_manager(me)
    await state.clear()
    text, markup = await users_overview(db, me)
    await message.answer(text, reply_markup=markup)


async def show_user(target: Message | CallbackQuery, db: Database, me: User, user_id: int) -> None:
    async with db.session() as s:
        u = await s.get(User, user_id)
        if u is None:
            raise T.TaskError(_("Сотрудник не найден."))
        tz = await T.tz_for(s, me)
        tasks, subs = await S.load(s, me, None, assignee_id=u.id)
        m = S.compute(tasks, subs)
        open_cnt = sum(1 for t in tasks if t.status in OPEN_STATUSES)
    stats_line = (_("Задач: {0} · выполнено: {1} · активных: {2} · просрочено: {3} · в срок: {4}%", m.total, m.done, open_cnt, m.was_overdue, m.on_time_pct if m.on_time_pct is not None else '—'))
    text = user_card(u, tz, stats_line)
    if u.role == Role.ADMIN:
        text += _("\n\n<b>Права:</b> ") + (", ".join(_(PERM_LABELS[Perm(p)]) for p in u.perms) or _("нет"))
    b = InlineKeyboardBuilder()
    rows: list[int] = []
    if P.can_assign_to(me, u):
        b.button(text=_("📝 Дать задачу"), callback_data=UserCb(a="give", id=u.id))
        rows.append(1)
    b.button(text=_("📋 Открытые задачи"), callback_data=ListCb(scope="user", x=str(u.id)))
    rows.append(1)
    if can_edit_profile(me, u):
        b.button(text=_("✏️ Имя"), callback_data=UserCb(a="ed_name", id=u.id))
        b.button(text=_("💼 Должность"), callback_data=UserCb(a="ed_pos", id=u.id))
        b.button(text=_("🏢 Отдел"), callback_data=UserCb(a="ed_dept", id=u.id))
        rows.append(3)
    if P.has_perm(me, Perm.MANAGE_USERS) and u.role != Role.OWNER:
        if u.status == UserStatus.ACTIVE:
            b.button(text=_("⛔️ Заблокировать"), callback_data=UserCb(a="block", id=u.id))
        else:
            b.button(text=_("✅ Разблокировать"), callback_data=UserCb(a="unblock", id=u.id))
        if u.status != UserStatus.ARCHIVED:
            b.button(text=_("🗄 В архив"), callback_data=UserCb(a="archive", id=u.id))
        if open_cnt:
            b.button(text=_("🔁 Переназначить его задачи ({0})", open_cnt), callback_data=UserCb(a="move_tasks", id=u.id))
    if (P.is_owner(me) and u.id != me.id and u.status == UserStatus.ACTIVE
            and u.tg_id not in get_config().owner_ids):
        if u.role != Role.OWNER:
            b.button(text=_("👑 Сделать супер-админом"), callback_data=UserCb(a="role", id=u.id, x="owner"))
        if u.role != Role.ADMIN:
            b.button(text=_("🧑‍💼 Сделать менеджером"), callback_data=UserCb(a="role", id=u.id, x="admin"))
        if u.role != Role.EMPLOYEE:
            b.button(text=_("👤 Сделать сотрудником"), callback_data=UserCb(a="role", id=u.id, x="employee"))
        if u.role == Role.ADMIN:
            b.button(text=_("🔑 Права менеджера"), callback_data=UserCb(a="perms", id=u.id))
    if P.is_owner(me) and u.status == UserStatus.ACTIVE and u.role in (Role.OWNER, Role.ADMIN):
        b.button(text=_("🔔 Включить сводки") if u.digest_off else _("🔕 Отключить сводки"),
                 callback_data=UserCb(a="digest", id=u.id))
    b.adjust(*rows, 1)
    if isinstance(target, CallbackQuery):
        await safe_edit(target, text, b.as_markup())
    else:
        await target.answer(text, reply_markup=b.as_markup())


@router.callback_query(UserCb.filter())
async def user_action(cb: CallbackQuery, callback_data: UserCb, state: FSMContext, db: Database, me: User) -> None:
    a, uid, x = callback_data.a, callback_data.id, callback_data.x
    if a == "card":
        await cb.answer()
        await show_user(cb, db, me, uid)
        return
    if a == "give":
        await give_task(cb, state, db, me, uid)
        return
    if a in ("ed_name", "ed_pos", "ed_dept"):
        async with db.session() as s:
            u = await s.get(User, uid)
            P.require(u is not None and can_edit_profile(me, u), _("Нет права менять данные этого сотрудника."))
        labels = {"ed_name": _("новое имя"), "ed_pos": _("должность"), "ed_dept": _("отдел")}
        current = {"ed_name": u.display_name, "ed_pos": u.position, "ed_dept": u.department}[a]
        prompt = _("Введите {0} для {1}", labels[a], h(u.name))
        prompt += _(" (сейчас: «{0}»)", h(current)) if current else ""
        prompt += ":" if a == "ed_name" else _(" («-» — очистить):")
        await cb.answer()
        await ask_input(cb.message, state, "user_edit", prompt, K.cancel_kb(), uid=uid, field=a)
        return
    if a == "digest":
        P.require(P.is_owner(me), _("Сводки настраивает только супер-админ."))
        async with db.session() as s:
            u = await s.get(User, uid)
            P.require(u is not None, _("Сотрудник не найден."))
            u.digest_off = not u.digest_off
            off = u.digest_off
        await cb.answer(_("Сводки отключены") if off else _("Сводки включены"))
        await show_user(cb, db, me, uid)
        return
    if a in OWNER_ONLY:
        P.require(P.is_owner(me), _("Подтверждать доступ и выбирать роль может только супер-админ."))
    _require_manager(me)
    if a in ("pending", "inactive"):
        statuses = [UserStatus.PENDING] if a == "pending" else [UserStatus.BLOCKED, UserStatus.ARCHIVED]
        async with db.session() as s:
            users = (await s.scalars(select(User).where(User.status.in_(statuses)))).all()
        b = InlineKeyboardBuilder()
        for u in users:
            label = u.name + (f" (@{u.tg_username})" if u.tg_username else "")
            if a == "pending":
                b.button(text=f"✅ {label}", callback_data=UserCb(a="activate", id=u.id))
            else:
                b.button(text=label, callback_data=UserCb(a="card", id=u.id))
        b.button(text=_("⬅️ Назад"), callback_data=UserCb(a="back", id=0))
        b.adjust(1)
        await cb.answer()
        await safe_edit(cb, _("Выберите сотрудника:") if users else _("Список пуст."), b.as_markup())
        return
    if a == "back":
        text, markup = await users_overview(db, me)
        await cb.answer()
        await safe_edit(cb, text, markup)
        return
    if a == "activate":
        async with db.session() as s:
            u = await s.get(User, uid)
            if u is None or u.status != UserStatus.PENDING:
                await cb.answer(_("Запрос уже обработан."), show_alert=True)
                return
            suggestion = u.tg_name or ""
        await cb.answer()
        b = InlineKeyboardBuilder()
        if suggestion:
            b.button(text=_("Оставить «{0}»", suggestion[:40]), callback_data=UserCb(a="act_keep", id=uid))
        b.button(text=_("✖️ Отмена"), callback_data=UserCb(a="act_cancel", id=uid))
        b.adjust(1)
        await ask_input(cb.message, state, "act_name",
                        _("✏️ Введите внутреннее имя сотрудника (например, «Азиз — сборка»):"),
                        b.as_markup(), uid=uid, suggestion=suggestion)
        return
    if a == "act_keep":
        data = await state.get_data()
        await _act_step(cb.message, state, db, me, data.get("suggestion") or "", data)
        await cb.answer()
        return
    if a in ("act_skip",):
        data = await state.get_data()
        await _act_step(cb.message, state, db, me, "", data)
        await cb.answer()
        return
    if a == "act_cancel":
        await state.clear()
        await cb.answer(_("Отменено"))
        return
    if a == "act_role":
        data = await state.get_data()
        data["role"] = x
        await _finish_activation(cb.message, state, db, me, data)
        await cb.answer()
        return
    if a == "decline":
        async with db.session() as s:
            u = await s.get(User, uid)
            await U.decline(s, me, u)
        await cb.answer(_("Запрос отклонён"))
        await safe_edit(cb, _("❌ Запрос {0} отклонён.", h(u.name)))
        return
    if a in ("block", "unblock", "archive"):
        status = {"block": UserStatus.BLOCKED, "unblock": UserStatus.ACTIVE, "archive": UserStatus.ARCHIVED}[a]
        async with db.session() as s:
            u = await s.get(User, uid)
            await U.set_status(s, me, u, status)
            open_cnt = len(await U.open_tasks_of(s, uid))
        await cb.answer(_("Готово"))
        await show_user(cb, db, me, uid)
        if status != UserStatus.ACTIVE and open_cnt:
            await cb.message.answer(_("⚠️ У сотрудника {0} незавершённых задач. Переназначьте их.", open_cnt),
                                    reply_markup=InlineKeyboardBuilder().button(
                                        text=_("🔁 Переназначить"), callback_data=UserCb(a="move_tasks", id=uid)).as_markup())
        return
    if a == "move_tasks":
        async with db.session() as s:
            users = await U.active_users(s, exclude={uid})
        await cb.answer()
        await cb.message.answer(_("Кому передать все незавершённые задачи?"),
                                reply_markup=K.user_pick_kb(users, "move_to", uid, cb_cls=UserCb))
        return
    if a == "move_to":
        moved, failed = 0, 0
        async with db.session() as s:
            ids = [t.id for t in await U.open_tasks_of(s, uid) if t.status != "review"]
        for tid in ids:
            try:
                async with db.session() as s:
                    await T.reassign(s, me, tid, int(x))
                moved += 1
            except (T.TaskError, P.AccessDenied):
                failed += 1
        await cb.answer()
        text = _("🔁 Переназначено задач: {0}.", moved)
        if failed:
            text += _(" Не удалось: {0} (нет прав или задача на проверке).", failed)
        await safe_edit(cb, text)
        return
    if a == "role":
        async with db.session() as s:
            u = await s.get(User, uid)
            await U.set_role(s, me, u, Role(x))
        await cb.answer(_("Роль изменена"))
        await show_user(cb, db, me, uid)
        return
    if a in ("perms", "perm"):
        async with db.session() as s:
            u = await s.get(User, uid)
            if a == "perm":
                await U.toggle_perm(s, me, u, Perm(x))
            perms = set(u.perms or [])
        b = InlineKeyboardBuilder()
        for p in Perm:
            b.button(text=("✅ " if p.value in perms else "▫️ ") + _(PERM_LABELS[p]), callback_data=UserCb(a="perm", id=uid, x=p.value))
        b.button(text=_("⬅️ К карточке"), callback_data=UserCb(a="card", id=uid))
        b.adjust(1)
        await cb.answer()
        await safe_edit(cb, _("🔑 Права менеджера <b>{0}</b>:", h(u.name)), b.as_markup())
        return
    if a == "invite":
        await cb.answer()
        b = InlineKeyboardBuilder()
        b.button(text=_("Без имени — задам позже"), callback_data=UserCb(a="invite_go", id=0))
        await ask_input(cb.message, state, "invite_name", _("Введите внутреннее имя будущего сотрудника:"),
                        b.as_markup())
        return
    if a == "invite_go":
        await state.clear()
        await _make_invite(cb.message, db, me, None)
        await cb.answer()
        return
    await cb.answer()


OWNER_ONLY = {"pending", "activate", "act_keep", "act_skip", "act_role", "decline", "invite", "invite_go"}


async def _act_step(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    """Пошаговая активация: имя → должность → отдел → роль."""
    step = data.get("purpose")
    skip = InlineKeyboardBuilder().button(text=_("Пропустить"), callback_data=UserCb(a="act_skip", id=0)).as_markup()
    if step == "act_name":
        if not text.strip():
            await message.answer(_("Имя не может быть пустым."))
            return
        data.update(purpose="act_pos", name=text.strip())
        await state.set_data(data)
        await message.answer(_("💼 Должность / роль сотрудника:"), reply_markup=skip)
    elif step == "act_pos":
        data.update(purpose="act_dept", position=text.strip())
        await state.set_data(data)
        await message.answer(_("🏢 Отдел (необязательно):"), reply_markup=skip)
    elif step == "act_dept":
        data.update(department=text.strip())
        # подтверждает только супер-админ — он и выбирает роль
        data["purpose"] = "act_role"
        await state.set_data(data)
        b = InlineKeyboardBuilder()
        b.button(text=_("👤 Сотрудник — выполняет задачи"), callback_data=UserCb(a="act_role", id=0, x="employee"))
        b.button(text=_("🧑‍💼 Менеджер — ставит задачи сотрудникам"), callback_data=UserCb(a="act_role", id=0, x="admin"))
        b.button(text=_("👑 Супер-админ — все права и аналитика"), callback_data=UserCb(a="act_role", id=0, x="owner"))
        b.adjust(1)
        await message.answer(_("Роль в системе:"), reply_markup=b.as_markup())


async def _finish_activation(message: Message, state: FSMContext, db: Database, me: User, data: dict) -> None:
    async with db.session() as s:
        u = await s.get(User, data["uid"])
        if u is None or u.status != UserStatus.PENDING:
            await state.clear()
            await message.answer(_("Запрос уже обработан."))
            return
        await U.activate(s, me, u, data["name"], data.get("position"), data.get("department"), data.get("role", "employee"))
        name = u.name
    await state.clear()
    await message.answer(_("✅ {0} активирован(а) и получил(а) доступ.", h(name)))


@on_input("act_name")
@on_input("act_pos")
@on_input("act_dept")
async def in_activation(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    _require_manager(me)
    await _act_step(message, state, db, me, text, data)


@on_input("user_edit")
async def in_user_edit(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    value = None if text.strip() == "-" else text.strip()[:128]
    async with db.session() as s:
        u = await s.get(User, data["uid"])
        P.require(u is not None and can_edit_profile(me, u), _("Нет права менять данные этого сотрудника."))
        field = {"ed_name": "display_name", "ed_pos": "position", "ed_dept": "department"}[data["field"]]
        if field == "display_name" and not value:
            await message.answer(_("Имя не может быть пустым."))
            return
        old = getattr(u, field)
        setattr(u, field, value)
        log_event(s, "user_edited", actor=me, user_id=u.id, field=field, old=old, new=value)
    await state.clear()
    if field == "display_name":
        await message.answer(_("✅ Имя изменено: «{0}» → «{1}».", h(old or '—'), h(value)))
    await show_user(message, db, me, data["uid"])


@on_input("invite_name")
async def in_invite(message: Message, state: FSMContext, db: Database, me: User, text: str, data: dict) -> None:
    await state.clear()
    await _make_invite(message, db, me, text)


async def _make_invite(message: Message, db: Database, me: User, name: str | None) -> None:
    async with db.session() as s:
        inv = await U.create_invite(s, me, name)
        token = inv.token
    bot = await message.bot.me()
    link = f"https://t.me/{bot.username}?start=inv_{token}"
    await message.answer(
        _("🔗 Одноразовое приглашение (действует 48 часов):\n<code>{0}</code>\n\nОтправьте ссылку сотруднику. После перехода он сразу получит доступ", link)
        + (_(" под именем «{0}».", h(name)) if name else ".")
    )


async def give_task(cb: CallbackQuery, state: FSMContext, db: Database, me: User, uid: int) -> None:
    """Задача прямо из карточки сотрудника: черновик с уже выбранным исполнителем."""
    async with db.session() as s:
        u = await s.get(User, uid)
        if not P.is_active(u):
            await cb.answer(_("Сотрудник не активен"), show_alert=True)
            return
        P.require(P.can_assign_to(me, u), _("Менеджер может ставить задачи только сотрудникам."))
        draft = await T.create_draft(s, me)
        draft.assignee_id = u.id
        name = u.name
        draft_id = draft.id
    await state.clear()
    await cb.answer()
    await cb.message.answer(_("📝 Новая задача для <b>{0}</b>.\nОпишите её: текст, голосовое, фото, видео или файл. Затем «Готово».", h(name)),
                            reply_markup=K.collect_kb())
    await start_collect(cb.message, state, draft_id, first=False)

