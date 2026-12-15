"""ИИ-помощник: разбор сообщений руководителя в задачу или команду, сроки, сводки.

ИИ только предлагает: задача создаётся черновиком и отправляется после подтверждения,
изменения (перенос срока, отмена) выполняются только после нажатия кнопки.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from bolta.config import get_config
from bolta.domain.dateparse import parse_deadline
from bolta.domain.timeutil import WEEKDAYS_SHORT, to_local, utcnow
from bolta.i18n import get_lang
from bolta.services.openai_http import chat_json, chat_text

INTENTS = [
    "create_task",      # поставить задачу
    "list_overdue",     # просроченные
    "list_review",      # ждут проверки
    "list_active",      # активные
    "list_pending",     # ждут принятия
    "employee_tasks",   # задачи конкретного сотрудника
    "employee_stats",   # статистика по сотрудникам
    "reschedule",       # перенести срок задачи
    "cancel_task",      # отменить задачу
    "my_tasks",         # мои задачи (для сотрудника)
    "unknown",
]

_NULL_STR = {"type": ["string", "null"]}

SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["intent", "task", "employee_id", "task_ref", "new_deadline_phrase", "new_deadline_iso",
                 "period_days", "reason", "clarification"],
    "properties": {
        "intent": {"type": "string", "enum": INTENTS},
        "task": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "required": ["title", "assignee_ids", "unresolved_assignees", "deadline_phrase", "deadline_iso",
                         "time_specified", "priority", "category", "checklist", "result_criteria", "location"],
            "properties": {
                "title": {"type": "string"},
                "assignee_ids": {"type": "array", "items": {"type": "integer"}},
                "unresolved_assignees": {"type": "array", "items": {"type": "string"}},
                "deadline_phrase": _NULL_STR,
                "deadline_iso": _NULL_STR,
                "time_specified": {"type": "boolean"},
                "priority": {"type": ["string", "null"], "enum": ["low", "normal", "high", "urgent", None]},
                "category": _NULL_STR,
                "checklist": {"type": "array", "items": {"type": "string"}},
                "result_criteria": _NULL_STR,
                "location": _NULL_STR,
            },
        },
        "employee_id": {"type": ["integer", "null"]},
        "task_ref": _NULL_STR,
        "new_deadline_phrase": _NULL_STR,
        "new_deadline_iso": _NULL_STR,
        "period_days": {"type": ["integer", "null"]},
        "reason": _NULL_STR,
        "clarification": _NULL_STR,
    },
}

SYSTEM = """Ты — помощник Telegram-бота Bolta для постановки задач сотрудникам (производство мебели, замеры, монтаж, доставка, закупки).
Пользователь пишет или говорит по-русски или по-узбекски. Определи намерение и извлеки данные. Ничего не выдумывай.

Намерения:
- create_task — поручение сотруднику что-то сделать («Азизу до завтра собрать тумбу»).
- list_overdue / list_review / list_active / list_pending — показать просроченные / ждущие проверки / активные / ждущие принятия задачи.
- employee_tasks — «какие задачи у Азиза»; employee_stats — «сколько задач выполнил каждый за месяц» (period_days).
- reschedule — перенести срок существующей задачи («перенеси задачу по шкафу на завтра»): task_ref — номер или слова из названия, new_deadline_phrase — фраза срока как сказано.
- cancel_task — отменить задачу: task_ref, reason.
- my_tasks — сотрудник спрашивает о своих задачах.
- unknown — если непонятно.

Для create_task заполни task:
- title — короткое название в именительном падеже, 2–6 слов, с заглавной буквы («Сборка тумбы»).
- assignee_ids — id сотрудников из справочника, если имя однозначно совпадает (учитывай падежи: «Азизу» = «Азиз»). Если имя названо, но не найдено или подходит нескольким — запиши его в unresolved_assignees, а в assignee_ids не добавляй.
- deadline_phrase — фраза срока ровно как сказано («до завтра», «завтра до шести вечера», «3 дня», «2 kun»), иначе null.
  Число + «дня/дней/kun/кун» — это количество дней («3 дня» = через 3 дня), а не время «3 часа дня».
- deadline_iso — срок в формате YYYY-MM-DDTHH:MM по местному времени, если его можно вычислить; если время не названо — 18:00 и time_specified=false.
- priority — только если сказано явно (срочно → urgent, важно → high), иначе null.
- category — одна из списка категорий или null.
- checklist — отдельные действия («собрать», «проверить направляющие»). result_criteria — что прислать в подтверждение («фотографии готовой тумбы»).
Если для другого намерения task не нужен — task = null. В clarification — короткий уточняющий вопрос, если без него нельзя действовать, иначе null.
title, checklist, result_criteria и clarification пиши на языке сообщения (русский или узбекский латиницей)."""


@dataclass
class Employee:
    id: int
    name: str
    position: str | None = None


@dataclass
class Interpretation:
    intent: str
    raw: dict[str, Any] = field(default_factory=dict)
    deadline: datetime | None = None  # UTC, для create_task
    time_specified: bool = False
    new_deadline: datetime | None = None  # UTC, для reschedule

    @property
    def task(self) -> dict[str, Any]:
        return self.raw.get("task") or {}

    @property
    def employee_id(self) -> int | None:
        return self.raw.get("employee_id")

    @property
    def task_ref(self) -> str | None:
        return self.raw.get("task_ref")

    @property
    def reason(self) -> str | None:
        return self.raw.get("reason")

    @property
    def clarification(self) -> str | None:
        return self.raw.get("clarification")

    @property
    def period_days(self) -> int | None:
        return self.raw.get("period_days")


def _context(now: datetime, tz: ZoneInfo, employees: list[Employee], categories: list[str]) -> str:
    loc = to_local(now, tz)
    staff = "\n".join(f"- id={e.id}: {e.name}" + (f" ({e.position})" if e.position else "") for e in employees[:200])
    return (f"Сейчас: {loc:%Y-%m-%d %H:%M}, {WEEKDAYS_SHORT[loc.weekday()]}, часовой пояс {tz.key}.\n"
            f"Категории: {', '.join(categories)}.\nСотрудники:\n{staff or '—'}")


def resolve_deadline(phrase: str | None, iso: str | None, tz: ZoneInfo, now: datetime) -> tuple[datetime | None, bool]:
    """Сначала — детерминированный локальный разбор фразы, затем ISO от модели."""
    if phrase:
        parsed = parse_deadline(phrase, tz, now)
        if parsed:
            return parsed.value, parsed.time_was_given
    if iso:
        try:
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=tz)
            return dt.astimezone(UTC), True
        except ValueError:
            return None, False
    return None, False


async def interpret(text: str, *, employees: list[Employee], categories: list[str], tz: ZoneInfo,
                    now: datetime | None = None) -> Interpretation:
    now = now or utcnow()
    raw = await chat_json(SYSTEM, f"{_context(now, tz, employees, categories)}\n\nСообщение:\n{text}",
                          "bolta_intent", SCHEMA)
    intent = raw.get("intent") if raw.get("intent") in INTENTS else "unknown"
    result = Interpretation(intent=intent, raw=raw)
    valid_ids = {e.id for e in employees}
    task = raw.get("task") or {}
    if task:
        task["assignee_ids"] = [i for i in task.get("assignee_ids") or [] if i in valid_ids]
        phrase_dl = parse_deadline(task["deadline_phrase"], tz, now) if task.get("deadline_phrase") else None
        if phrase_dl:  # фразу разобрал локальный парсер — ему и верим
            dl, given = phrase_dl.value, phrase_dl.time_was_given
        else:
            dl, _ = resolve_deadline(None, task.get("deadline_iso"), tz, now)
            given = bool(task.get("time_specified"))
        if dl and dl > now:
            result.deadline = dl
            result.time_specified = given
    if raw.get("employee_id") not in valid_ids:
        raw["employee_id"] = None
    if intent == "reschedule":
        dl, _ = resolve_deadline(raw.get("new_deadline_phrase"), raw.get("new_deadline_iso"), tz, now)
        result.new_deadline = dl if dl and dl > now else None
    return result


_NULL_INT = {"type": ["integer", "null"]}

DEADLINE_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["found", "date", "days_from_today", "weekday", "minutes_from_now", "time", "understood"],
    "properties": {
        "found": {"type": "boolean"},
        "date": _NULL_STR,                 # YYYY-MM-DD, если названа конкретная дата
        "days_from_today": _NULL_INT,      # «через 3 дня», «3 дня», «2 kun», «завтра» = 1
        "weekday": _NULL_INT,              # 0 — понедельник … 6 — воскресенье, «в пятницу», «juma kuni»
        "minutes_from_now": _NULL_INT,     # «через 2 часа» = 120, «30 daqiqadan keyin» = 30
        "time": _NULL_STR,                 # HH:MM, только если время названо
        "understood": {"type": "string"},  # как понят срок, коротко
    },
}

DEADLINE_SYSTEM = """Пользователь называет срок выполнения задачи — по-русски или по-узбекски (латиница или кириллица),
текстом или распознанной речью (возможны ошибки распознавания). Определи срок и разложи его на части. Ничего не выдумывай.

Правила:
- Число + «день/дня/дней/сутки» или «kun/кун» (в т. ч. «kundan keyin», «kun ichida») — это КОЛИЧЕСТВО ДНЕЙ, а не время:
  «3 дня», «2 кун», «uch kun», «через 3 дня» → days_from_today=3, time=null.
- «в 3 дня», «до 4 дня» (час + «дня») — это время 15:00 / 16:00, а не дни.
- «неделя/hafta» — 7 дней на каждую; «завтра/ertaga/эртага» = 1 день, «послезавтра/indinga/индинга» = 2, «сегодня/bugun/бугун» = 0.
- Дни недели: dushanba/душанба=0, seshanba=1, chorshanba=2, payshanba=3, juma/жума=4, shanba=5, yakshanba=6 → weekday.
- «через N часов/минут», «N soatdan keyin» → minutes_from_now.
- Время: «soat 18», «18:00», «в 6 вечера», «kechqurun 6 da» → time="18:00". «ertalab 9 da» → "09:00". Если время не названо — time=null.
- Конкретная дата («25.12», «25 dekabr») → date (ближайшая в будущем).
- Заполни только одно из: date, days_from_today, weekday, minutes_from_now. Если срок не назван — found=false.
- understood — как понят срок, 2–6 слов на языке пользователя."""


async def parse_deadline_ai(text: str, tz: ZoneInfo, now: datetime | None = None) -> tuple[datetime | None, bool]:
    """Срок из свободной фразы (текст или расшифровка голоса). Даты считаем сами — модель только раскладывает фразу."""
    now = now or utcnow()
    loc = to_local(now, tz)
    raw = await chat_json(DEADLINE_SYSTEM,
                          f"Сейчас: {loc:%Y-%m-%d %H:%M}, {WEEKDAYS_SHORT[loc.weekday()]}.\nФраза: {text}",
                          "bolta_deadline", DEADLINE_SCHEMA)
    return deadline_from_parts(raw, tz, now)


def deadline_from_parts(raw: dict[str, Any], tz: ZoneInfo, now: datetime) -> tuple[datetime | None, bool]:
    if not raw.get("found"):
        return None, False
    loc = to_local(now, tz)
    tm: time | None = None
    if raw.get("time"):
        try:
            hh, mm = str(raw["time"]).split(":")[:2]
            tm = time(int(hh) % 24, int(mm))
        except (ValueError, TypeError):
            tm = None
    if raw.get("minutes_from_now") is not None:
        value = now + timedelta(minutes=int(raw["minutes_from_now"]))
        return value.astimezone(UTC).replace(second=0, microsecond=0), True
    day: date | None = None
    if raw.get("date"):
        try:
            day = date.fromisoformat(raw["date"])
        except ValueError:
            day = None
    if day is None and raw.get("days_from_today") is not None:
        day = loc.date() + timedelta(days=int(raw["days_from_today"]))
    if day is None and raw.get("weekday") is not None and 0 <= int(raw["weekday"]) <= 6:
        day = loc.date() + timedelta(days=(int(raw["weekday"]) - loc.weekday()) % 7 or 7)
    if day is None:
        if tm is None:
            return None, False
        day = loc.date() if datetime.combine(loc.date(), tm, tzinfo=tz) > loc else loc.date() + timedelta(days=1)
    value = datetime.combine(day, tm or time(18, 0), tzinfo=tz).astimezone(UTC)
    if value <= now:
        return None, False
    return value, tm is not None


SUMMARY_SYSTEM = """Ты — помощник руководителя. По данным о задачах напиши короткий вывод (3–6 пунктов, {lang}):
главные риски по срокам, где нужна реакция руководителя, повторяющиеся причины доработок.
Опирайся только на данные. Не оценивай качество работы сотрудников сам — только факты (сроки, возвраты, замечания руководителя).
Без вступлений, пункты начинай с «• »."""


async def summarize(report: str) -> str:
    """Вывод на языке текущего получателя (контекст i18n)."""
    lang = "по-узбекски, латиницей" if get_lang() == "uz" else "по-русски"
    return await chat_text(SUMMARY_SYSTEM.format(lang=lang), report, max_tokens=500)


def enabled_by_env() -> bool:
    return not get_config().ai_disabled
