"""Разбор сроков, введённых вручную: «25.12 18:00», «завтра до шести вечера», «через 3 дня»…

Работает без внешних сервисов. Результат всегда показывается пользователю для
подтверждения перед сохранением.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

DEFAULT_TIME = time(18, 0)

_NUM_WORDS = {
    "ноль": 0, "один": 1, "одного": 1, "час": 1, "одну": 1, "два": 2, "двух": 2, "две": 2,
    "три": 3, "трёх": 3, "трех": 3, "четыре": 4, "четырёх": 4, "четырех": 4,
    "пять": 5, "пяти": 5, "шесть": 6, "шести": 6, "семь": 7, "семи": 7,
    "восемь": 8, "восьми": 8, "девять": 9, "девяти": 9, "десять": 10, "десяти": 10,
    "одиннадцать": 11, "одиннадцати": 11, "двенадцать": 12, "двенадцати": 12,
    "полдень": 12, "полдня": 12, "полночь": 0,
}
_WEEKDAYS = {
    "понедельник": 0, "пн": 0, "вторник": 1, "вт": 1, "среду": 2, "среда": 2, "ср": 2,
    "четверг": 3, "чт": 3, "пятницу": 4, "пятница": 4, "пт": 4,
    "субботу": 5, "суббота": 5, "сб": 5, "воскресенье": 6, "вс": 6,
}
_MONTHS = {
    "январ": 1, "феврал": 2, "март": 3, "апрел": 4, "ма": 5, "июн": 6, "июл": 7,
    "август": 8, "сентябр": 9, "октябр": 10, "ноябр": 11, "декабр": 12,
}


@dataclass
class ParsedDeadline:
    value: datetime  # aware UTC
    time_was_given: bool


def _word_num(w: str) -> int | None:
    if w.isdigit():
        return int(w)
    return _NUM_WORDS.get(w)


def _parse_time(text: str) -> time | None:
    m = re.search(r"\b(\d{1,2})[:.\-](\d{2})\b(?!\.\d)", text)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        if h < 24 and mi < 60:
            return _apply_daypart(text, h, mi)
    if "полдень" in text or "полдня" in text:
        return time(12, 0)
    if "полночь" in text:
        return time(23, 59)
    # «в 18», «до 6 вечера», «к шести», «18 ч», «в 9 утра»
    m = re.search(
        r"(?:\b(?:в|до|к|на)\s+|^)([а-яё]+|\d{1,2})(?:\s*(?:ч|час|часа|часов)\b)?(?=\s*(?:утра|дня|вечера|ночи|час|ч\b|$))",
        text,
    )
    if not m:
        m = re.search(r"\b(?:в|до|к)\s+([а-яё]+|\d{1,2})\b", text)
    if m:
        n = _word_num(m.group(1))
        if n is not None and 0 <= n < 24:
            return _apply_daypart(text, n, 0)
    return None


def _apply_daypart(text: str, h: int, mi: int) -> time:
    if h <= 12:
        if "вечера" in text and h < 12:
            h += 12
        elif "дня" in text and 1 <= h <= 5:
            h += 12
        elif "ночи" in text and h == 12:
            h = 0
    return time(h % 24, mi)


def parse_deadline(text: str, tz: ZoneInfo, now: datetime | None = None) -> ParsedDeadline | None:
    now = (now or datetime.now(UTC)).astimezone(tz)
    t = " " + text.lower().replace("ё", "е").strip() + " "
    t = re.sub(r"\s+", " ", t)
    today = now.date()
    day: date | None = None

    # «через N часов/минут» — абсолютный момент
    m = re.search(r"через ([а-я]+|\d+)?\s*(час|часа|часов|минут|минуту|минуты)\b", t)
    if m:
        n = _word_num(m.group(1)) if m.group(1) else 1
        if n is None:
            n = 1
        delta = timedelta(hours=n) if m.group(2).startswith("час") else timedelta(minutes=n)
        return ParsedDeadline((now + delta).astimezone(UTC).replace(second=0, microsecond=0), True)

    # ISO: 2026-12-25
    m = re.search(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", t)
    if m:
        day = _safe_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        t = t.replace(m.group(0), " ")
    # 25.12 / 25.12.2026 / 25/12/26
    if day is None:
        m = re.search(r"\b(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?\b", t)
        if m:
            d, mo = int(m.group(1)), int(m.group(2))
            yr = m.group(3)
            looks_like_time = yr is None and ":" not in m.group(0) and mo > 12
            if not looks_like_time and 1 <= mo <= 12:
                year = int(yr) + (2000 if yr and len(yr) == 2 else 0) if yr else today.year
                day = _safe_date(year, mo, d)
                if day and not yr and day < today:
                    day = _safe_date(year + 1, mo, d)
                t = t.replace(m.group(0), " ")
    # «25 декабря»
    if day is None:
        m = re.search(r"\b(\d{1,2}) ([а-я]+)\b", t)
        if m:
            for stem, mo in _MONTHS.items():
                if m.group(2).startswith(stem) and (stem != "ма" or m.group(2) in ("мая", "май")):
                    day = _safe_date(today.year, mo, int(m.group(1)))
                    if day and day < today:
                        day = _safe_date(today.year + 1, mo, int(m.group(1)))
                    t = t.replace(m.group(0), " ")
                    break
    if day is None:
        if "послезавтра" in t:
            day = today + timedelta(days=2)
        elif "завтра" in t:
            day = today + timedelta(days=1)
        elif "сегодня" in t:
            day = today
        else:
            m = re.search(r"через ([а-я]+|\d+)?\s*(день|дня|дней|недел[юиь]|недели)\b", t)
            if m:
                n = _word_num(m.group(1)) if m.group(1) else 1
                if n is None:
                    n = 1
                day = today + (timedelta(weeks=n) if m.group(2).startswith("недел") else timedelta(days=n))
            else:
                for word, wd in _WEEKDAYS.items():
                    if re.search(rf"\b{word}\b", t):
                        ahead = (wd - today.weekday()) % 7 or 7
                        day = today + timedelta(days=ahead)
                        break
    tm = _parse_time(t.strip())
    if day is None and tm is None:
        return None
    if day is None:
        day = today
        if datetime.combine(day, tm, tzinfo=tz) <= now:
            day = today + timedelta(days=1)
    given = tm is not None
    tm = tm or DEFAULT_TIME
    value = datetime.combine(day, tm, tzinfo=tz).astimezone(UTC)
    return ParsedDeadline(value, given)


def _safe_date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None
