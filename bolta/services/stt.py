"""Распознавание голосовых сообщений (OpenAI Speech-to-Text)."""
from __future__ import annotations

import aiohttp

from bolta.config import get_config
from bolta.services.openai_http import AIError, post_form

MAX_DURATION = 300  # секунд


def build_prompt(names: list[str]) -> str:
    """Подсказка модели: контекст и имена сотрудников (улучшает точность распознавания имён)."""
    names_part = ", ".join(names[:80])
    return (
        "Постановка задач сотрудникам и отчёты о работе на русском и узбекском языке: сборка, замер, "
        "монтаж, доставка, закупка. Даты и время записывай цифрами: до 18:00, 25 декабря, через 3 дня, "
        "ertaga soat 18, 2 kun ichida."
        + (f" Сотрудники: {names_part}." if names_part else "")
    )


async def transcribe(audio: bytes, filename: str = "voice.ogg", prompt: str = "") -> str:
    form = aiohttp.FormData()
    form.add_field("file", audio, filename=filename, content_type="audio/ogg" if filename.endswith(".ogg") else "video/mp4")
    form.add_field("model", get_config().stt_model)
    form.add_field("response_format", "json")
    if prompt:
        form.add_field("prompt", prompt[:1500])
    data = await post_form("/audio/transcriptions", form)
    text = (data.get("text") or "").strip()
    if not text:
        raise AIError("Речь не распознана.")
    return text
