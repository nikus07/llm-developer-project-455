"""Маскирование текстового контекста Chat Completions перед отправкой в облако."""
from __future__ import annotations

import json
import os
import re
from types import SimpleNamespace

from services.store import clients_all_names

EMAIL = re.compile(r"[\w.+%-]+@[\w.-]+\.[^\W\d_]{2,}", re.I)
PHONE = re.compile(r"(?<!\d)(?:\+7|7|8)[ -]*(?:\(\d{3}\)|\d{3})[ -]*\d{3}[ -]*\d{2}[ -]*\d{2}(?!\d)")
ACCOUNT = re.compile(r"(?<!\d)\d(?:[ -]?\d){19}(?!\d)")
CARD = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")
# Три слова с отчеством в середине или в конце.
WORD = r"[А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?"
PATRONYMIC = r"[А-ЯЁ][а-яё]+(?:вич|вна|ична|ич)"
FULL_NAME = re.compile(rf"\b(?:{WORD} {PATRONYMIC} {WORD}|{WORD} {WORD} {PATRONYMIC})\b")
FORMS = {"анна": r"Анн[аыеу]|Анной", "борис": r"Борис(?:а|у|ом|е)?"}


def _names():
    words = [FORMS.get(name.casefold(), re.escape(name)) for name in clients_all_names() if name]
    return re.compile(r"\b(?:" + "|".join(words) + r")\b", re.I) if words else None


def _mask(text, names):
    for pattern, label in ((EMAIL, "[EMAIL]"), (ACCOUNT, "[ACCOUNT]"), (CARD, "[CARD]"),
                           (PHONE, "[PHONE]"), (FULL_NAME, "[NAME]")):
        text = pattern.sub(label, text)
    return names.sub("[NAME]", text) if names else text


def mask_text(text: str) -> str:
    return _mask(text, _names())


def mask_messages(messages: list[dict]) -> list[dict]:
    names = _names()

    def clean(value):
        if isinstance(value, dict):
            return {_mask(key, names): clean(item) for key, item in value.items()}
        if isinstance(value, list):
            return [clean(item) for item in value]
        if isinstance(value, int):
            digits = str(value)
            masked = _mask(digits, names)
            return value if masked == digits else masked
        if isinstance(value, str):
            # Tool results и arguments могут содержать JSON с Unicode-экранированием.
            if value.lstrip().startswith(("{", "[")):
                try:
                    parsed = json.loads(value)
                except ValueError:
                    pass
                else:
                    masked = clean(parsed)
                    if parsed != masked:
                        return json.dumps(masked, ensure_ascii=False)
            return _mask(value, names)
        return value

    return [clean(message) for message in messages]


class MaskedAsyncOpenAI:
    def __init__(self, client):
        self._client = client
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def __getattr__(self, name):
        return getattr(self._client, name)

    def with_options(self, **kwargs):
        return MaskedAsyncOpenAI(self._client.with_options(**kwargs))

    async def _create(self, *, messages, **kwargs):
        masked = mask_messages(messages)
        if os.environ.get("ANONYMIZE_LOG") == "1":
            print("masked_cloud_context " + json.dumps(masked, ensure_ascii=False), flush=True)
        return await self._client.chat.completions.create(messages=masked, **kwargs)
