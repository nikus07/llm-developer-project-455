"""Доступность провайдеров и сообщения для ограниченных режимов."""
from __future__ import annotations

import time

import httpx

NONE_NOTICE = "Не могу продолжить обработку сообщения. Передаю обращение оператору."
PROBE_TTL = 20
_cache = {}


def _available(provider):
    if hasattr(provider, "live") and not provider.live():
        return False
    url = str(provider.client.base_url).rstrip("/") + "/models"
    key = (provider.name, url)
    now = time.monotonic()
    expires, available = _cache.get(key, (0, False))
    if now >= expires:
        token = getattr(provider.client, "api_key", "")
        try:
            response = httpx.get(url, headers={"Authorization": f"Bearer {token}"} if token else {},
                                 timeout=3, trust_env=False)
            available = response.is_success and isinstance(response.json().get("data"), list)
        except (httpx.HTTPError, ValueError, AttributeError):
            available = False
        _cache[key] = (time.monotonic() + PROBE_TTL, available)
    if not available and hasattr(provider, "cooldown_until"):
        provider.cooldown_until = max(provider.cooldown_until, _cache[key][0])
    return available


def check(providers) -> dict:
    live = {provider.name for provider in providers if _available(provider)}
    if {"local", "cloud"} <= live:
        return {"mode": "ok"}
    if "local" in live:
        return {"mode": "local_only"}
    if "cloud" in live:
        return {"mode": "cloud_only"}
    return {"mode": "none"}


def notice_for(mode: str, track: str = "") -> str:
    if mode == "none":
        return NONE_NOTICE
    if mode == "local_only" and track == "complex":
        return "Расширенный анализ временно недоступен. Даю ответ в пределах возможностей локальной модели."
    if mode == "cloud_only" and track != "complex":
        return "Локальный сервис временно недоступен. Запрос обработан резервным сервисом."
    return ""
