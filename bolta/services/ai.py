"""ИИ-помощник: разбор сообщений руководителя в задачу или команду, сроки, сводки.

ИИ только предлагает: задача создаётся черновиком и отправляется после подтверждения,
изменения (перенос срока, отмена) выполняются только после нажатия кнопки.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from bolta.config import get_config
from bolta.domain.dateparse import parse_deadline
from bolta.domain.timeutil import WEEKDAYS_SHORT, to_local, utcnow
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
- deadline_phrase — фраза срока ровно как сказано («до завтра», «завтра до шести вечера»), иначе null.
- deadline_iso — срок в формате YYYY-MM-DDTHH:MM по местному времени, если его можно вычислить; если время не названо — 18:00 и time_specified=false.
- priority — только если сказано явно (срочно → urgent, важно → high), иначе null.
- category — одна из списка категорий или null.
- checklist — отдельные действия («собрать», «проверить направляющие»). result_criteria — что прислать в подтверждение («фотографии готовой тумбы»).
Если для другого намерения task не нужен — task = null. В clarification — короткий уточняющий вопрос, если без него нельзя действовать, иначе null."""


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


DEADLINE_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["deadline_iso", "time_specified"],
    "properties": {"deadline_iso": _NULL_STR, "time_specified": {"type": "boolean"}},
}


async def parse_deadline_ai(text: str, tz: ZoneInfo, now: datetime | None = None) -> tuple[datetime | None, bool]:
    """Срок из свободной фразы, когда локальный разбор не справился."""
    now = now or utcnow()
    loc = to_local(now, tz)
    raw = await chat_json(
        "Преобразуй фразу о сроке в дату и время по местному времени (YYYY-MM-DDTHH:MM). "
        "Если время не названо — 18:00 и time_specified=false. Если срок не назван — deadline_iso=null.",
        f"Сейчас: {loc:%Y-%m-%d %H:%M}, {WEEKDAYS_SHORT[loc.weekday()]}.\nФраза: {text}",
        "bolta_deadline", DEADLINE_SCHEMA)
    dl, _ = resolve_deadline(None, raw.get("deadline_iso"), tz, now)
    if dl is None or dl <= now:
        return None, False
    return dl, bool(raw.get("time_specified"))


SUMMARY_SYSTEM = """Ты — помощник руководителя. По данным о задачах напиши короткий вывод (3–6 пунктов, по-русски):
главные риски по срокам, где нужна реакция руководителя, повторяющиеся причины доработок.
Опирайся только на данные. Не оценивай качество работы сотрудников сам — только факты (сроки, возвраты, замечания руководителя).
Без вступлений, пункты начинай с «• »."""


async def summarize(report: str) -> str:
    return await chat_text(SUMMARY_SYSTEM, report, max_tokens=500)


def enabled_by_env() -> bool:
    return not get_config().ai_disabled
