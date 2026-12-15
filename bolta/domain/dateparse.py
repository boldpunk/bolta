"""Разбор сроков, введённых вручную: «25.12 18:00», «завтра до шести вечера», «через 3 дня»,
«3 дня», по-узбекски «ertaga soat 18», «2 kun», «juma kuni», «эртага», «3 кундан кейин»…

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
    # узбекский (латиница и кириллица)
    "bir": 1, "ikki": 2, "uch": 3, "tort": 4, "to'rt": 4, "besh": 5, "olti": 6, "yetti": 7, "sakkiz": 8,
    "toqqiz": 9, "to'qqiz": 9, "on": 10, "o'n": 10,
    "бир": 1, "икки": 2, "уч": 3, "турт": 4, "тўрт": 4, "беш": 5, "олти": 6, "етти": 7, "саккиз": 8,
    "тўққиз": 9, "туккиз": 9, "ўн": 10, "ун": 10,
}
_UZ_WEEKDAYS = {
    "dushanba": 0, "seshanba": 1, "chorshanba": 2, "payshanba": 3, "juma": 4, "shanba": 5, "yakshanba": 6,
    "душанба": 0, "сешанба": 1, "чоршанба": 2, "пайшанба": 3, "жума": 4, "шанба": 5, "якшанба": 6,
}
_UZ_MONTHS = {
    "yanvar": 1, "fevral": 2, "mart": 3, "aprel": 4, "may": 5, "iyun": 6, "iyul": 7,
    "avgust": 8, "sentabr": 9, "sentyabr": 9, "oktabr": 10, "oktyabr": 10, "noyabr": 11, "dekabr": 12,
}
_W = r"[a-zа-яўқғҳ']"  # буква (русский/узбекский)
_NUM = rf"(\d+|{_W}+)"
# длительность в днях/неделях: «3 дня», «через 3 дня», «на 2 недели», «2 kun», «3 кундан кейин», «bir hafta»
_DAYS_RE = re.compile(
    rf"(?:\b(?:через|на|за|в течение|спустя)\s+)?(?:\b{_NUM}\s*-?\s*(?:х\s+)?)?"
    r"\b(день|дня|дней|сутки|суток|недел[юиья]|неделе|kun\w*|кун\w*|hafta\w*|ҳафта\w*|хафта\w*)"
)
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
    m = re.search(r"\b(?:soat|соат)\s*(\d{1,2}|[a-zа-яўқ']+)\b", text)
    if m:
        n = _word_num(m.group(1))
        if n is not None and 0 <= n < 24:
            return _apply_daypart(text, n, 0)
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
        evening = ("вечера", "kech", "кеч", "tushdan keyin", "тушдан кейин", "kunduzi", "кундузи")
        if any(w in text for w in evening) and h < 12 and (h <= 11 if "kech" in text or "кеч" in text else h <= 6):
            h += 12
        elif "вечера" in text and h < 12:
            h += 12
        elif "дня" in text and 1 <= h <= 5:
            h += 12
        elif "ночи" in text and h == 12:
            h = 0
    return time(h % 24, mi)


def parse_deadline(text: str, tz: ZoneInfo, now: datetime | None = None) -> ParsedDeadline | None:
    now = (now or datetime.now(UTC)).astimezone(tz)
    t = " " + text.lower().replace("ё", "е").strip() + " "
    t = re.sub(r"[‘’ʻʼ`]", "'", t)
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
    # «2 soatdan keyin», «30 daqiqadan keyin», «3 соатдан кейин»
    m = re.search(rf"\b{_NUM}\s*(soat|соат|daqiqa|дақиқа|дакика)(?:dan|дан)\s+(?:keyin|кейин|so'ng|сўнг)", t)
    if m and _word_num(m.group(1)) is not None:
        n = _word_num(m.group(1))
        delta = timedelta(hours=n) if m.group(2) in ("soat", "соат") else timedelta(minutes=n)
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
        m = re.search(r"\b(\d{1,2})[ -]([a-z]+)\b", t)
        if m and m.group(2) in _UZ_MONTHS:
            mo = _UZ_MONTHS[m.group(2)]
            day = _safe_date(today.year, mo, int(m.group(1)))
            if day and day < today:
                day = _safe_date(today.year + 1, mo, int(m.group(1)))
            t = t.replace(m.group(0), " ")
    if day is None:
        if "послезавтра" in t or re.search(r"\b(?:indin|индин)", t):
            day = today + timedelta(days=2)
            t = re.sub(r"послезавтра|\b(?:indin|индин)\w*", " ", t)
        elif "завтра" in t or re.search(r"\b(?:ertaga|эртага)", t):
            day = today + timedelta(days=1)
            t = re.sub(r"завтра|\b(?:ertaga|эртага)\w*", " ", t)
        elif "сегодня" in t or re.search(r"\b(?:bugun|бугун)", t):
            day = today
            t = re.sub(r"сегодня|\b(?:bugun|бугун)\w*", " ", t)
        elif (dm := _days_match(t)) is not None:
            day = today + dm[0]
            t = t.replace(dm[1], " ")
        else:
            for word, wd in _UZ_WEEKDAYS.items():
                mw = re.search(rf"\b{word}\w*", t)
                if mw:
                    ahead = (wd - today.weekday()) % 7 or 7
                    day = today + timedelta(days=ahead)
                    t = t.replace(mw.group(0), " ")
                    break
    if day is None:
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


def _days_match(t: str) -> tuple[timedelta, str] | None:
    """«3 дня», «через неделю», «2 kun», «uch kundan keyin» → смещение в днях. «в 3 дня» — это время, не срок."""
    for m in _DAYS_RE.finditer(t):
        num, unit = m.group(1), m.group(2)
        if unit.startswith(("kuni", "куни")):
            continue  # «juma kuni» — день недели, разбирается отдельно
        n = _word_num(num) if num else None
        if n is None:
            if unit in ("дня", "дней"):
                continue  # «до конца дня» — без числа это не срок в днях
            n = 1  # «через неделю», «haftaga», «через сутки»
        if unit == "дня" and n <= 12 and re.search(rf"\b(?:в|к|до)\s+{re.escape(num)}\s*(?:час\w*\s+)?дня", t):
            continue  # «в 3 дня» — 15:00
        week = unit.startswith(("недел", "hafta", "ҳафта", "хафта"))
        return (timedelta(weeks=n) if week else timedelta(days=n)), m.group(0)
    return None


def _safe_date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None
