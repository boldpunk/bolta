from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from bolta.domain.dateparse import parse_deadline

TZ = ZoneInfo("Asia/Tashkent")
# Вторник, 15 декабря 2026, 10:00 по Ташкенту
NOW = datetime(2026, 12, 15, 10, 0, tzinfo=TZ).astimezone(UTC)


def loc(text):
    r = parse_deadline(text, TZ, NOW)
    return None if r is None else r.value.astimezone(TZ).strftime("%Y-%m-%d %H:%M")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("25.12 18:00", "2026-12-25 18:00"),
        ("25.12.2026 9:30", "2026-12-25 09:30"),
        ("2027-01-10 12:00", "2027-01-10 12:00"),
        ("завтра 18:00", "2026-12-16 18:00"),
        ("завтра до шести вечера", "2026-12-16 18:00"),
        ("завтра в 9 утра", "2026-12-16 09:00"),
        ("послезавтра в 15", "2026-12-17 15:00"),
        ("сегодня до 17:30", "2026-12-15 17:30"),
        ("через 3 дня", "2026-12-18 18:00"),
        ("через неделю", "2026-12-22 18:00"),
        ("через 2 часа", "2026-12-15 12:00"),
        ("в пятницу 10:00", "2026-12-18 10:00"),
        ("в понедельник", "2026-12-21 18:00"),
        ("20 января 14:00", "2027-01-20 14:00"),
        ("5 января", "2027-01-05 18:00"),
        ("16:00", "2026-12-15 16:00"),
        ("09:00", "2026-12-16 09:00"),  # уже прошло сегодня → завтра
        ("10.01", "2027-01-10 18:00"),  # дата в прошлом этого года → следующий год
        ("завтра 10.30", "2026-12-16 10:30"),
    ],
)
def test_parse(text, expected):
    assert loc(text) == expected


def test_time_flag():
    assert parse_deadline("завтра", TZ, NOW).time_was_given is False
    assert parse_deadline("завтра 12:00", TZ, NOW).time_was_given is True


@pytest.mark.parametrize("text", ["привет", "", "когда-нибудь"])
def test_unparsed(text):
    assert parse_deadline(text, TZ, NOW) is None
