"""Структурированный выход локальной модели с JSON-схемой.

При HTTP 400 схема передаётся текстом, а ответ разбирается как JSON-объект.
Планировщик использует этот путь для одного повтора невалидного плана.
Конфигурацию берём из LLM_LOCAL_*, стек определяем по порту при отсутствии
явного LLM_LOCAL_STACK.
"""
from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from urllib.parse import urlsplit

import httpx
from openai import AsyncOpenAI, BadRequestError

from core import config

STACK_BY_PORT = {11434: "ollama", 1234: "lmstudio", 8000: "vllm"}


def _client_config() -> tuple[str, str, str]:
    base_url = os.environ.get("LLM_LOCAL_BASE_URL", "").strip()
    api_key = os.environ.get("LLM_LOCAL_API_KEY", "").strip() or "none"
    stack = os.environ.get("LLM_LOCAL_STACK", "").strip().lower()
    return base_url, api_key, stack or STACK_BY_PORT.get(urlsplit(base_url).port, "llama.cpp")


def _loads(content: str) -> dict:
    text = content.strip()
    fenced = re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n?```", text, re.IGNORECASE | re.DOTALL)
    parsed = json.loads(fenced[1] if fenced else text)
    if not isinstance(parsed, dict):
        raise ValueError("Ожидался JSON-объект")
    return parsed


async def guided_chat(
    messages: list[dict],
    schema: dict,
    *,
    record_usage: Callable[[int, int], None] | None = None,
) -> dict:
    base_url, api_key, _ = _client_config()
    model = os.environ.get("LLM_LOCAL_MODEL", "").strip()
    if not (base_url and model):
        raise ValueError("Настройте LLM_LOCAL_BASE_URL и LLM_LOCAL_MODEL")
    format_spec = {
        "type": "json_schema",
        "json_schema": {"name": "guided_output", "schema": schema, "strict": True},
    }
    async with AsyncOpenAI(
        base_url=base_url,
        api_key=api_key,
        max_retries=0,
        http_client=httpx.AsyncClient(trust_env=False, timeout=180),
    ) as client:
        try:
            response = await client.chat.completions.create(
                model=model, messages=messages, temperature=config.LLM_TEMPERATURE,
                response_format=format_spec,
            )
        except BadRequestError:
            instruction = {
                "role": "user",
                "content": "Верни только JSON-объект по этой схеме:\n"
                           + json.dumps(schema, ensure_ascii=False),
            }
            response = await client.chat.completions.create(
                model=model, messages=[*messages, instruction], temperature=config.LLM_TEMPERATURE,
            )
    if record_usage:
        usage = response.usage
        record_usage(usage.prompt_tokens if usage else 0, usage.completion_tokens if usage else 0)
    if not response.choices:
        raise ValueError("Модель не вернула JSON-ответ")
    return _loads(response.choices[0].message.content or "")


async def repair_plan(
    messages: list[dict],
    schema: dict,
    invalid_output: str,
    validation_error: str,
    *,
    record_usage: Callable[[int, int], None] | None = None,
) -> dict:
    return await guided_chat(
        [
            *messages,
            {"role": "assistant", "content": invalid_output},
            {"role": "user", "content": f"Исправь предыдущий план. Ошибка валидации: {validation_error}\n"
                                        "Устрани ошибки схемы и сохрани намерение клиента."},
        ],
        schema,
        record_usage=record_usage,
    )
