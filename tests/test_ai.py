from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from bolta.services import ai as AI
from bolta.services import openai_http as OH

TZ = ZoneInfo("Asia/Tashkent")
NOW = datetime(2026, 12, 15, 10, 0, tzinfo=TZ).astimezone(UTC)
STAFF = [AI.Employee(1, "Азиз — сборка"), AI.Employee(2, "Бек — монтаж")]


def answer(**task):
    t = {"title": "Сборка тумбы", "assignee_ids": [1], "unresolved_assignees": [], "deadline_phrase": None,
         "deadline_iso": None, "time_specified": False, "priority": None, "category": None, "checklist": [],
         "result_criteria": None, "location": None}
    t.update(task)
    return {"intent": "create_task", "task": t, "employee_id": 99, "task_ref": None, "new_deadline_phrase": None,
            "new_deadline_iso": None, "period_days": None, "reason": None, "clarification": None}


async def run(monkeypatch, raw):
    async def fake(system, user, name, schema):
        assert "id=1: Азиз — сборка" in user and "2026-12-15 10:00" in user
        return raw

    monkeypatch.setattr(AI, "chat_json", fake)
    return await AI.interpret("x", employees=STAFF, categories=["Сборка"], tz=TZ, now=NOW)


async def test_local_phrase_wins(monkeypatch):
    r = await run(monkeypatch, answer(deadline_phrase="завтра до шести вечера", deadline_iso="2030-01-01T00:00",
                                      assignee_ids=[1, 77]))
    assert r.deadline.astimezone(TZ).strftime("%Y-%m-%d %H:%M") == "2026-12-16 18:00"
    assert r.time_specified is True
    assert r.task["assignee_ids"] == [1]  # несуществующий id отброшен
    assert r.employee_id is None


async def test_iso_fallback_and_past_ignored(monkeypatch):
    r = await run(monkeypatch, answer(deadline_phrase="к концу смены", deadline_iso="2026-12-15T19:30",
                                      time_specified=True))
    assert r.deadline.astimezone(TZ).strftime("%H:%M") == "19:30"
    r = await run(monkeypatch, answer(deadline_iso="2026-12-01T10:00"))
    assert r.deadline is None


async def test_reschedule_deadline(monkeypatch):
    raw = answer()
    raw.update(intent="reschedule", task=None, task_ref="шкаф", new_deadline_phrase="послезавтра")
    r = await run(monkeypatch, raw)
    assert r.intent == "reschedule" and r.new_deadline.astimezone(TZ).day == 17


@pytest.mark.parametrize(("status", "body", "exc", "text"), [
    (401, "{}", OH.AINotConfigured, "ключ"),
    (429, '{"error":{"code":"insufficient_quota"}}', OH.AIError, "баланс"),
    (429, "{}", OH.AIError, "много запросов"),
    (500, "boom", OH.AIError, "500"),
])
async def test_http_errors(monkeypatch, status, body, exc, text):
    async def handler(request):
        return web.Response(status=status, text=body)

    app = web.Application()
    app.router.add_post("/v1/chat/completions", handler)
    async with TestServer(app) as server:
        monkeypatch.setattr(OH, "API", str(server.make_url("/v1")))
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        with pytest.raises(exc, match=text):
            await OH.chat_json("s", "u", "n", {"type": "object"})


async def test_http_structured_ok(monkeypatch):
    seen = {}

    async def handler(request):
        seen.update(await request.json())
        seen["auth"] = request.headers["Authorization"]
        return web.json_response({"choices": [{"message": {"content": '{"intent": "list_overdue"}'}}]})

    app = web.Application()
    app.router.add_post("/v1/chat/completions", handler)
    async with TestServer(app) as server:
        monkeypatch.setattr(OH, "API", str(server.make_url("/v1")))
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        out = await OH.chat_json("s", "u", "bolta_intent", AI.SCHEMA)
    assert out == {"intent": "list_overdue"}
    assert seen["response_format"]["json_schema"]["strict"] is True
    assert seen["auth"].startswith("Bearer ")


def parts(**kw):
    raw = {"found": True, "date": None, "days_from_today": None, "weekday": None, "minutes_from_now": None,
           "time": None, "understood": ""}
    raw.update(kw)
    return raw


@pytest.mark.parametrize(
    ("raw", "expected", "given"),
    [
        (parts(days_from_today=3), "2026-12-18 18:00", False),           # «3 дня» — дни, а не 15:00
        (parts(days_from_today=2, time="10:00"), "2026-12-17 10:00", True),  # «2 kun soat 10»
        (parts(weekday=4), "2026-12-18 18:00", False),                   # «juma kuni»
        (parts(weekday=1), "2026-12-22 18:00", False),                   # сегодня вторник → следующий
        (parts(date="2026-12-25", time="09:30"), "2026-12-25 09:30", True),
        (parts(minutes_from_now=120), "2026-12-15 12:00", True),
        (parts(time="15:00"), "2026-12-15 15:00", True),
        (parts(time="09:00"), "2026-12-16 09:00", True),                 # уже прошло → завтра
        (parts(found=False), None, False),
        (parts(days_from_today=-1), None, False),                        # прошлое не принимаем
    ],
)
def test_deadline_from_parts(raw, expected, given):
    value, g = AI.deadline_from_parts(raw, TZ, NOW)
    assert (value.astimezone(TZ).strftime("%Y-%m-%d %H:%M") if value else None) == expected
    assert g is given


async def test_parse_deadline_ai_prompt(monkeypatch):
    seen = {}

    async def fake(system, user, name, schema):
        seen["system"], seen["user"] = system, user
        return parts(days_from_today=2)

    monkeypatch.setattr(AI, "chat_json", fake)
    value, given = await AI.parse_deadline_ai("2 кун", TZ, NOW)
    assert value.astimezone(TZ).strftime("%Y-%m-%d %H:%M") == "2026-12-17 18:00" and not given
    assert "Фраза: 2 кун" in seen["user"] and "вт" in seen["user"].lower()
    assert "КОЛИЧЕСТВО ДНЕЙ" in seen["system"] and "juma" in seen["system"]
