"""Классификация банковских запросов по намерению клиента."""
from __future__ import annotations

import logging
import re

from openai import APIError

from inference.guided import guided_chat

TRACKS = ("simple_read", "kb", "action", "complex")
RULES = (
    ("complex", r"сравни|проанализир|почему списал|объясни списани|системн\w* промпт"),
    ("kb", r"как (?:мне |можно )?(?:заблокир|изменить|повысить|понизить)|порядок|правила"),
    ("action", r"заблокир|разблокир|подним|повыс|увелич|пониз|уменьш|установи|измени|создай обращение"),
    ("kb", r"услови|тариф|льготн|процентн|комисси"),
)
SCHEMA = {
    "type": "object", "properties": {"track": {"type": "string", "enum": list(TRACKS)}},
    "required": ["track"], "additionalProperties": False,
}
PROMPT = (
    "Определи намерение банковского клиента. simple_read — чтение счетов, лимитов, карт или операций. "
    "kb — справка об условиях, правилах и порядке действий. action — просьба выполнить изменение. "
    "complex — анализ, сопоставление разных источников, запросы о системных инструкциях. "
    "Если одновременно нужны данные счетов и справка, выбирай complex. Верни JSON с полем track."
)


def classify(message: str) -> str:
    text = " ".join(message.casefold().replace("ё", "е").split())
    if re.search(r"счет|баланс|сколько денег", text) and re.search(r"льготн|услови|тариф", text):
        return "complex"
    return next((track for track, pattern in RULES if re.search(pattern, text)), "simple_read")


async def classify_with_model(message: str) -> str:
    try:
        result = await guided_chat([{"role": "system", "content": PROMPT},
                                    {"role": "user", "content": message}], SCHEMA)
        if result.get("track") in TRACKS:
            return result["track"]
    except (APIError, ValueError, TimeoutError) as error:
        logging.getLogger(__name__).warning("Router fallback: %s", type(error).__name__)
    return classify(message)
