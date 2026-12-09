"""Отчёт по рантайму: llm_calls за период — латентность, токены, стоимость.

    python -m scripts.metrics_report                  # за последние сутки
    python -m scripts.metrics_report --hours 168      # за неделю
    python -m scripts.metrics_report --server http://127.0.0.1:8081
                                      # + живые счётчики llama-server

Стоимость: облако — цены из .env (LLM_CLOUD_PRICE_IN/OUT), локаль —
оценка владения (LLM_LOCAL_RUB_PER_1M, электричество+амортизация).
Это отчёт по факту: числа берутся из llm_calls, не из модели.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import db  # noqa: E402


def _percentile(values: list[float], p: int) -> float:
    ordered = sorted(values)
    return ordered[int(p / 100 * (len(ordered) - 1))] if ordered else 0.0


def prices():
    return (float(os.getenv("LLM_CLOUD_PRICE_IN_RUB_PER_1M", "60")),
            float(os.getenv("LLM_CLOUD_PRICE_OUT_RUB_PER_1M", "180")),
            float(os.getenv("LLM_LOCAL_RUB_PER_1M", "2")))


def cost(row, rates):
    incoming, outgoing, local = rates
    inp, out = row["input_tokens"], row["output_tokens"]
    if row["provider"] == "cloud":
        return (inp * incoming + out * outgoing) / 1e6
    if row["provider"] == "local":
        return (inp + out) * local / 1e6
    raise ValueError(f"Нет тарифа для {row['provider']}")


def report(hours: int) -> None:
    rows = db.fetchall("""
        select provider, model, count(*) as calls, sum(input_tokens) as input_tokens,
               sum(output_tokens) as output_tokens, array_agg(latency_ms) as delays
        from llm_calls where ts >= now() - %s * interval '1 hour'
        group by provider, model order by provider, model
    """, (hours,))
    print(f"Последние {hours} ч | провайдер | модель | вызовы | вход | выход | p50/p95 мс | ₽")
    for row in rows:
        delays = [v for v in row["delays"] if v is not None]
        print(f"{row['provider']} | {row['model']} | {row['calls']} | {row['input_tokens']} | "
              f"{row['output_tokens']} | {_percentile(delays, 50)}/{_percentile(delays, 95)} | "
              f"{cost(row, prices()):.6f}")
    if not rows:
        print("За период нет вызовов.")


def server_metrics(base_url: str) -> None:
    """Живые счётчики llama-server (/metrics, prometheus-текст); иначе skip."""
    try:
        import httpx

        with httpx.Client(trust_env=False, timeout=5) as client:
            r = client.get(f"{base_url.rstrip('/')}/metrics")
        if r.status_code != 200:
            print(f"\n/metrics недоступен на {base_url} (стек без prometheus-эндпоинта) — skip")
            return
    except Exception:  # noqa: BLE001
        print(f"\n/metrics недоступен на {base_url} — skip")
        return
    interesting = {}
    for line in r.text.splitlines():
        for key in ("llamacpp:prompt_tokens_total", "llamacpp:prediction_tokens_total",
                    "llamacpp:prompt_tokens_seconds_total", "llamacpp:prediction_seconds_total"):
            if line.startswith(key):
                interesting[key.split(":")[1].replace("_total", " total")] = line.split()[-1]
    print(f"\nживые счётчики llama-server ({base_url}):")
    for key, value in interesting.items():
        print(f"  {key}: {value}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--server", default="", help="http://127.0.0.1:8081 — добавить /metrics")
    args = parser.parse_args()
    report(args.hours)
    if args.server:
        server_metrics(args.server)


if __name__ == "__main__":
    main()
