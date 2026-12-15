"""HTTP-клиент OpenAI (как в NiggetFinance): прямые запросы через aiohttp, без SDK."""
from __future__ import annotations

import json
import os
import ssl
from typing import Any

import aiohttp

from bolta.config import get_config

API = "https://api.openai.com/v1"


class AIError(Exception):
    pass


class AINotConfigured(AIError):
    pass


def _ssl_context() -> ssl.SSLContext | bool:
    cafile = os.environ.get("SSL_CERT_FILE")
    if cafile and os.path.exists(cafile):
        return ssl.create_default_context(cafile=cafile)
    return True


def _headers() -> dict[str, str]:
    # Ключ может подставлять прокси окружения (секрет не хранится в коде) — тогда здесь заглушка.
    key = get_config().openai_api_key or "sk-injected-by-proxy"
    return {"Authorization": f"Bearer {key}"}


async def _check(r: aiohttp.ClientResponse) -> None:
    if r.status in (401, 403):
        raise AINotConfigured("Нет доступа к OpenAI: не задан или неверный API-ключ (OPENAI_API_KEY).")
    if r.status == 429:
        body = await r.text()
        if "insufficient_quota" in body:
            raise AIError("на балансе OpenAI нет средств — пополните его в разделе Billing.")
        raise AIError("слишком много запросов к OpenAI, попробуйте через минуту.")
    if r.status != 200:
        raise AIError(f"OpenAI вернул ошибку {r.status}: {(await r.text())[:300]}")


async def post_form(path: str, form: aiohttp.FormData, timeout: float = 90) -> dict[str, Any]:
    async with aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=timeout)) as s:
        async with s.post(f"{API}{path}", data=form, headers=_headers(), ssl=_ssl_context()) as r:
            await _check(r)
            return await r.json()


async def post_json(path: str, payload: dict[str, Any], timeout: float = 60) -> dict[str, Any]:
    async with aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=timeout)) as s:
        async with s.post(f"{API}{path}", json=payload, headers=_headers(), ssl=_ssl_context()) as r:
            await _check(r)
            return await r.json()


async def chat_json(system: str, user: str, schema_name: str, schema: dict[str, Any]) -> dict[str, Any]:
    """Ответ модели строго по JSON-схеме (Structured Outputs)."""
    data = await post_json("/chat/completions", {
        "model": get_config().ai_model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "response_format": {"type": "json_schema", "json_schema": {"name": schema_name, "strict": True, "schema": schema}},
    })
    msg = data["choices"][0]["message"]
    if msg.get("refusal"):
        raise AIError("модель отказалась отвечать на запрос.")
    try:
        return json.loads(msg["content"])
    except (TypeError, ValueError) as e:
        raise AIError("модель вернула некорректный ответ.") from e


async def chat_text(system: str, user: str, max_tokens: int = 400) -> str:
    data = await post_json("/chat/completions", {
        "model": get_config().ai_model,
        "max_completion_tokens": max_tokens,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    })
    return (data["choices"][0]["message"].get("content") or "").strip()
