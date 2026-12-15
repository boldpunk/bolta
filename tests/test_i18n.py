"""Узбекский перевод: каждая строка интерфейса переведена, плейсхолдеры и HTML-теги совпадают."""
from __future__ import annotations

import ast
import pathlib
import re
import string

import pytest

from bolta.i18n import _, tr, use_lang, variants
from bolta.locales.uz import UZ

ROOT = pathlib.Path(__file__).resolve().parent.parent / "bolta"
CYR = re.compile("[а-яА-ЯёЁ]")
CONSTS = {"STATUS_LABELS", "PRIORITY_LABELS", "ROLE_LABELS", "USER_STATUS_LABELS", "PERM_LABELS", "EVENT_LABELS",
          "SCOPE_TITLES", "TITLES", "QUICK", "PERIODS", "REMINDER_LABELS", "WEEKDAYS_FULL", "COLLECT_PROMPTS",
          "ADMIN_EXTRA_SCOPES", "COLLECT_HINT", "VOICE_HINT", "HELP_ADMIN", "HELP_EMPLOYEE", "AI_NOTICE"}


def source_keys() -> set[str]:
    keys = set()
    for p in ROOT.rglob("*.py"):
        if "locales" in p.parts:
            continue
        for n in ast.walk(ast.parse(p.read_text())):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "_" and n.args:
                a = n.args[0]
                if isinstance(a, ast.Constant) and isinstance(a.value, str) and CYR.search(a.value):
                    keys.add(a.value)
            targets = n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, ast.AnnAssign) else []
            if targets and getattr(n, "value", None) is not None and any(
                    isinstance(t, ast.Name) and (t.id in CONSTS or t.id.startswith("BTN_")) for t in targets):
                for c in ast.walk(n.value):
                    if isinstance(c, ast.Constant) and isinstance(c.value, str) and CYR.search(c.value):
                        keys.add(c.value)
    return keys


def fields(s: str) -> list[str]:
    return sorted(f"{name}:{spec}" for _t, name, spec, _c in string.Formatter().parse(s) if name is not None)


def tags(s: str) -> list[str]:
    return sorted(set(re.findall(r"</?[a-z]+>", s)))


def test_every_string_translated():
    missing = sorted(source_keys() - UZ.keys())
    assert not missing, "нет перевода:\n" + "\n".join(missing)


@pytest.mark.parametrize("key", sorted(UZ))
def test_placeholders_and_tags_match(key):
    value = UZ[key]
    assert fields(key) == fields(value)
    assert tags(key) == tags(value)
    assert not CYR.search(value.replace("Язык", "")), "кириллица в узбекском переводе"


def test_switching():
    assert _("Готово") == "Готово"
    with use_lang("uz"):
        assert _("Готово") == "Tayyor"
        assert _("🔁 Задача переназначена: {0}.", "Aziz") == "🔁 Vazifa qayta tayinlandi: Aziz."
    assert tr("Неизвестная строка", "uz") == "Неизвестная строка"
    assert variants("📌 Мои задачи") == {"📌 Мои задачи", "📌 Mening vazifalarim"}
