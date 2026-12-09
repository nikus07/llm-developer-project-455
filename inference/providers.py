"""Пул провайдеров модели: облако и локаль под одним контрактом.

    # .env: порядок пула и параметры каждого провайдера
    LLM_PROVIDER_ORDER=cloud,local
    LLM_CLOUD_BASE_URL=...   LLM_CLOUD_MODEL=...   LLM_CLOUD_API_KEY=...
    LLM_LOCAL_BASE_URL=...   LLM_LOCAL_MODEL=...   LLM_LOCAL_STACK=llama.cpp

Контракт пула
(см. вызовы в app/llm.py, app/planner.py, app/main.py, tests/smoke.py):

  Provider(name, model, client) — cooldown_until, live(), cool_down(),
    describe() → {"name", "model"} для манифеста прогона батареи (evals/run_evals.py)
    ретраим только 429 / 5xx / таймаут / сетевую ошибку; 400/401/403 —
    ошибка вызова, провайдера не меняем; кулдаун LLM_FAILOVER_COOLDOWN_SEC.
  setup_pool() → список Provider по LLM_PROVIDER_ORDER из .env;
    провайдер без LLM_<ИМЯ>_* пропускается; пустой пул — SystemExit.
  resolve(trace_id, agent_id) → Provider: sticky по trace_id — ход
    живёт на одной модели; без решения — первый живой.
  run(agent, run_input, *, trace_id, agent_id) → (результат Runner, Provider):
    OpenAIChatCompletionsModel(model=…, openai_client=…) на копии агента
    (dataclasses.replace), 429/5xx → следующий провайдер.
  route_turn(trace_id, message) → track: классификатор трека (малые модели)
    приклеивает ход к провайдеру; при ROUTING_MODE=off не решает.

Подсказки: клиент — AsyncOpenAI(base_url, api_key,
http_client=httpx.AsyncClient(trust_env=False, timeout=180)).
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import httpx
from agents import OpenAIChatCompletionsModel, RunConfig, Runner
from dotenv import load_dotenv
from openai import APIConnectionError, APIStatusError, AsyncOpenAI

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class Provider:
    name: str
    model: str
    client: Any
    cooldown_until: float = 0.0

    def live(self) -> bool:
        return time.monotonic() >= self.cooldown_until

    def cool_down(self) -> None:
        seconds = float(os.environ.get("LLM_FAILOVER_COOLDOWN_SEC", "60"))
        self.cooldown_until = time.monotonic() + seconds

    def describe(self) -> dict[str, str]:
        return {"name": self.name, "model": self.model}


PROVIDERS: list[Provider] = []
TRACE_PROVIDERS: dict[str, str] = {}
TRACE_TRACKS: dict[str, str] = {}
MAX_STICKY_TRACES = 4096


def setup_pool() -> list[Provider]:
    load_dotenv(ROOT / ".env")
    order = os.environ.get("LLM_PROVIDER_ORDER", "cloud,local")
    pool = []
    for name in dict.fromkeys(part.strip() for part in order.split(",")):
        if not name:
            continue
        prefix = f"LLM_{name.upper()}"
        base_url = os.environ.get(f"{prefix}_BASE_URL", "").strip()
        model = os.environ.get(f"{prefix}_MODEL", "").strip()
        if not (base_url and model):
            continue
        api_key = os.environ.get(f"{prefix}_API_KEY", "").strip() or "none"
        client = AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            max_retries=0,
            http_client=httpx.AsyncClient(trust_env=False, timeout=180),
        )
        hybrid = os.environ.get("ROUTING_MODE", "off") != "off" and "local" in order.replace(" ", "").split(",")
        if name == "cloud" and (hybrid or os.environ.get("ANONYMIZE_CLOUD", "1") != "0"):
            from inference.anonymizer import MaskedAsyncOpenAI

            client = MaskedAsyncOpenAI(client)
        pool.append(Provider(name, model, client))
    if not pool:
        raise SystemExit("Нет настроенных провайдеров LLM: проверьте LLM_PROVIDER_ORDER и LLM_*_BASE_URL/MODEL")
    PROVIDERS[:] = pool
    TRACE_PROVIDERS.clear()
    TRACE_TRACKS.clear()
    return PROVIDERS


def enabled() -> bool:
    return bool(PROVIDERS)


def resolve(trace_id: str, agent_id: str = "") -> Provider:
    return _resolve(trace_id, excluded=set())


def _resolve(trace_id: str, excluded: set[str]) -> Provider:
    live = [provider for provider in PROVIDERS if provider.name not in excluded and provider.live()]
    if not live:
        raise RuntimeError("Нет доступных провайдеров LLM")
    sticky = TRACE_PROVIDERS.get(trace_id)
    provider = next((candidate for candidate in live if candidate.name == sticky), live[0])
    if trace_id:
        TRACE_PROVIDERS.pop(trace_id, None)
        TRACE_PROVIDERS[trace_id] = provider.name
        if len(TRACE_PROVIDERS) > MAX_STICKY_TRACES:
            del TRACE_PROVIDERS[next(iter(TRACE_PROVIDERS))]
    return provider


async def route_turn(trace_id: str, message: str) -> str:
    from inference.router import classify, classify_with_model

    mode = os.environ.get("ROUTING_MODE", "off")
    if mode == "off":
        return ""
    if trace_id in TRACE_TRACKS:
        return TRACE_TRACKS[trace_id]
    track = await classify_with_model(message) if mode == "prompt" else classify(message)
    if trace_id:
        TRACE_TRACKS[trace_id] = track
        if len(TRACE_TRACKS) > MAX_STICKY_TRACES:
            del TRACE_TRACKS[next(iter(TRACE_TRACKS))]
        preferred = "cloud" if track == "complex" else "local"
        if any(p.name == preferred and p.live() for p in PROVIDERS):
            TRACE_PROVIDERS[trace_id] = preferred
        resolve(trace_id)
    return track


def version_of(provider: Provider) -> str:
    """Версия модельного слоя для провайдера (выпуск: из versions.json)."""
    try:
        data = json.loads((ROOT / "versions.json").read_text(encoding="utf-8"))
        release = data.get("releases", {}).get(data.get("current", ""), {})
        if release.get("provider", {}).get("name") == provider.name:
            return data.get("current", "")
    except (OSError, ValueError):
        pass
    return ""


async def run(agent, run_input, *, trace_id: str = "", agent_id: str = "") -> tuple[Any, Provider]:
    attempted: set[str] = set()
    while True:
        provider = _resolve(trace_id, attempted)
        attempted.add(provider.name)
        model = OpenAIChatCompletionsModel(model=provider.model, openai_client=provider.client)
        try:
            result = await Runner.run(
                replace(agent, model=model),
                run_input,
                run_config=RunConfig(tracing_disabled=True),
            )
        except (APIConnectionError, TimeoutError, APIStatusError) as error:
            if isinstance(error, APIStatusError) and not (
                error.status_code == 429 or 500 <= error.status_code < 600
            ):
                raise
            provider.cool_down()
            if not any(candidate.live() and candidate.name not in attempted for candidate in PROVIDERS):
                raise
            continue
        return result, provider
