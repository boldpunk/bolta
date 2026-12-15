"""Языки интерфейса: русский (исходные строки) и узбекский (латиница).

Строки в коде пишутся по-русски и оборачиваются в _(): русский текст — ключ перевода.
Язык берётся из контекста: на входящее обновление — язык пользователя (middleware),
на уведомление — язык получателя (use_lang). Плейсхолдеры — {0}, {1}… (str.format).
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from bolta.locales.uz import UZ

LANGS = ("ru", "uz")
DEFAULT_LANG = "ru"
LANG_NAMES = {"ru": "🇷🇺 Русский", "uz": "🇺🇿 O'zbekcha"}
_TABLES = {"uz": UZ}

_current: ContextVar[str] = ContextVar("bolta_lang", default=DEFAULT_LANG)


def norm(lang: str | None) -> str:
    return lang if lang in LANGS else DEFAULT_LANG


def get_lang() -> str:
    return _current.get()


def set_lang(lang: str | None):
    return _current.set(norm(lang))


def reset_lang(token) -> None:
    _current.reset(token)


@contextmanager
def use_lang(lang_or_user) -> Iterator[None]:
    """Временно переключить язык: строка «ru»/«uz» или пользователь (берётся user.lang)."""
    lang = getattr(lang_or_user, "lang", lang_or_user)
    token = _current.set(norm(lang))
    try:
        yield
    finally:
        _current.reset(token)


def tr(text: str, lang: str | None = None) -> str:
    lang = norm(lang) if lang else _current.get()
    if lang == DEFAULT_LANG:
        return text
    return _TABLES[lang].get(text, text)


def _(text: str, *args, **kwargs) -> str:
    out = tr(text)
    return out.format(*args, **kwargs) if args or kwargs else out


def variants(text: str) -> set[str]:
    """Все переводы строки — для сравнения с нажатой кнопкой reply-клавиатуры."""
    return {text} | {t[text] for t in _TABLES.values() if text in t}


def guess_lang(language_code: str | None) -> str:
    """Язык нового пользователя по настройкам Telegram, до явного выбора."""
    return "uz" if (language_code or "").lower().startswith("uz") else DEFAULT_LANG
