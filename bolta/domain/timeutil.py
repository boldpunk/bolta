"""Работа со временем: всё хранится в UTC, показывается в часовом поясе пользователя."""
from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MONTHS_GEN = [
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
]
MONTHS_NOM = [
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь",
]
WEEKDAYS_SHORT = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]


def utcnow() -> datetime:
    return datetime.now(UTC)


def get_tz(name: str | None, fallback: str = "Asia/Tashkent") -> ZoneInfo:
    for candidate in (name, fallback, "UTC"):
        if not candidate:
            continue
        try:
            return ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return ZoneInfo("UTC")


def is_valid_tz(name: str) -> bool:
    try:
        ZoneInfo(name)
        return True
    except (ZoneInfoNotFoundError, ValueError):
        return False


def to_local(dt: datetime, tz: ZoneInfo) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(tz)


def fmt_dt(dt: datetime | None, tz: ZoneInfo, with_weekday: bool = False) -> str:
    if dt is None:
        return "—"
    loc = to_local(dt, tz)
    s = f"{loc.day} {MONTHS_GEN[loc.month - 1]}"
    if loc.year != to_local(utcnow(), tz).year:
        s += f" {loc.year}"
    s += f", {loc:%H:%M}"
    if with_weekday:
        s = f"{WEEKDAYS_SHORT[loc.weekday()]}, " + s
    return s


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def fmt_duration(delta: timedelta) -> str:
    total_min = int(abs(delta.total_seconds()) // 60)
    days, rem = divmod(total_min, 60 * 24)
    hours, minutes = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days} {plural(days, 'день', 'дня', 'дней')}")
    if hours:
        parts.append(f"{hours} ч")
    if minutes and not days:
        parts.append(f"{minutes} мин")
    return " ".join(parts) if parts else "меньше минуты"


def local_combine(d: date, t: time, tz: ZoneInfo) -> datetime:
    """Локальные дата+время → aware UTC."""
    return datetime.combine(d, t, tzinfo=tz).astimezone(UTC)


def in_quiet_hours(dt: datetime, tz: ZoneInfo, start: str | None, end: str | None) -> datetime | None:
    """Если момент попадает в тихие часы — вернуть UTC-момент их окончания, иначе None."""
    if not start or not end:
        return None
    s = time.fromisoformat(start)
    e = time.fromisoformat(end)
    loc = to_local(dt, tz)
    t = loc.time().replace(tzinfo=None)
    if s == e:
        return None
    if s < e:
        quiet = s <= t < e
        end_day = loc.date()
    else:  # через полночь, например 22:00–08:00
        quiet = t >= s or t < e
        end_day = loc.date() + timedelta(days=1) if t >= s else loc.date()
    if not quiet:
        return None
    return local_combine(end_day, e, tz)
