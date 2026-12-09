"""TCO-калькулятор: локаль против облака против гибрида, точка break-even.

    python -m scripts.tco --hardware-cost 150000 --power-w 450 --kwh-price 6 \
        --amort-years 3 --dialogs-per-month 50000
    python -m scripts.tco --rent-monthly 25000 --dialogs-per-month 50000
    python -m scripts.tco --from-llm-calls        # фактические средние из llm_calls
    python -m scripts.tco --from-llm-calls --local-share 0.7   # доли гибрида по трекам

Выход — стоимость диалога на трёх конфигурациях и объём диалогов в
месяц, после которого локаль дешевле облака (break-even). Числа — из
ваших замеров и llm_calls, не из брошюр.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

HOURS_PER_MONTH = 24 * 30
DEFAULT_TOKENS_PER_TURN = 900  # in+out на вызов, калибруется по llm_calls
DEFAULT_CALLS_PER_DIALOG = 4


def _avg_from_llm_calls():
    from core import db

    row = db.fetchone("""
        select avg(input_tokens + output_tokens) as tok,
               count(*)::float / nullif(count(distinct trace_id), 0) as calls
        from llm_calls where trace_id <> ''
    """)
    if not row or not row["calls"]:
        raise SystemExit("Нет вызовов с trace_id. Задайте --tokens-per-call и --calls-per-dialog.")
    return float(row["tok"]), row["calls"]


def break_even(fixed, savings):
    from math import floor
    return str(floor(fixed / savings) + 1) if savings > 0 else "не достигается"


def compare_runs(paths, rates):
    import json
    from core import db
    from scripts.metrics_report import cost, _percentile

    configs = []
    battery = None
    for path in paths:
        manifest = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
        if battery is not None and battery != manifest["battery_version"]:
            raise ValueError("Разные версии батареи")
        battery = manifest["battery_version"]
        data = json.loads((path / "metrics.json").read_text(encoding="utf-8"))
        scenarios = data["results"]
        ids = [r["trace_id"] for r in scenarios]
        rows = db.fetchall("select trace_id, provider, input_tokens, output_tokens, latency_ms "
                           "from llm_calls where trace_id = any(%s)", (ids,))
        for result in scenarios:
            calls = [r for r in rows if r["trace_id"] == result["trace_id"]]
            if len(calls) != result["llm_calls"]:
                raise ValueError(f"Журнал неполон: {result['id']}")
        n = len(scenarios)
        delays = [r["latency_ms"] for r in rows if r["latency_ms"] is not None]
        configs.append(dict(path=path, quality=data["metrics"]["outcome_count"], n=n,
                            calls=len(rows), local=sum(r["provider"] == "local" for r in rows),
                            tokens=sum(r["input_tokens"] + r["output_tokens"] for r in rows) / n,
                            price=sum(cost(r, rates) for r in rows) / n,
                            delay=f"{_percentile(delays, 50)}/{_percentile(delays, 95)}",
                            scenarios={s["id"]: sum(cost(r, rates) for r in rows
                                       if r["trace_id"] == s["trace_id"]) for s in scenarios}))
    return configs


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hardware-cost", type=float, default=150000,
                        help="разовая покупка железа, ₽ (или --rent-monthly)")
    parser.add_argument("--rent-monthly", type=float, default=0,
                        help="аренда GPU-сервера в месяц, ₽")
    parser.add_argument("--power-w", type=float, default=450, help="потребление стенда, Вт")
    parser.add_argument("--kwh-price", type=float, default=6.0, help="₽ за кВт·ч")
    parser.add_argument("--amort-years", type=float, default=3, help="амортизация железа, лет")
    parser.add_argument("--dialogs-per-month", type=float, default=50000)
    parser.add_argument("--tokens-per-call", type=float, default=0, help="in+out, шт; 0 — из llm_calls")
    parser.add_argument("--calls-per-dialog", type=float, default=0, help="0 — из llm_calls")
    parser.add_argument("--from-llm-calls", action="store_true", help="средние из llm_calls")
    parser.add_argument("--local-share", type=float, default=None,
                        help="доля вызовов гибрида на локали, 0..1 (по трекам llm_calls)")
    parser.add_argument("--out", default="", help="путь для markdown (по умолчанию stdout)")
    parser.add_argument("--compare", nargs=3, type=Path, metavar=("CLOUD", "LOCAL", "HYBRID"),
                        help="сравнить trace_id трёх прогонов одной батареи")
    parser.add_argument("--support-monthly", type=float, default=0, help="сопровождение, ₽/мес")
    parser.add_argument("--bench", nargs=2, type=Path, metavar=("CLOUD", "LOCAL"))
    parser.add_argument("--cloud-price-in", type=float, help="₽ за миллион входных токенов")
    parser.add_argument("--cloud-price-out", type=float, help="₽ за миллион выходных токенов")
    args = parser.parse_args()
    from scripts.metrics_report import prices

    incoming, outgoing, local_rate = prices()
    rates = (incoming if args.cloud_price_in is None else args.cloud_price_in,
             outgoing if args.cloud_price_out is None else args.cloud_price_out, local_rate)
    if (args.dialogs_per_month <= 0 or args.amort_years <= 0
            or args.local_share is not None and not 0 <= args.local_share <= 1):
        parser.error("Объём и срок должны быть положительными, доля — от 0 до 1")
    if min(args.power_w, args.kwh_price, args.hardware_cost, args.rent_monthly, args.support_monthly,
           args.tokens_per_call, args.calls_per_dialog, *rates) < 0:
        parser.error("Цены, нагрузка и расход не могут быть отрицательными")

    volume = args.dialogs_per_month
    electricity = args.power_w / 1000 * HOURS_PER_MONTH * args.kwh_price
    capital = args.rent_monthly or args.hardware_cost / (12 * args.amort_years)
    fixed = capital + electricity + args.support_monthly
    incoming, outgoing, local_rate = rates
    configs = compare_runs(args.compare, rates) if args.compare else []
    share = 0.8 if args.local_share is None else args.local_share
    if configs:
        cloud_tokens, local_tokens = configs[0]["tokens"], configs[1]["tokens"]
        observed_share = configs[2]["local"] / configs[2]["calls"]
        if args.local_share is None:
            share = observed_share
    else:
        tok, calls = args.tokens_per_call, args.calls_per_dialog
        if args.from_llm_calls or not (tok and calls):
            avg_tok, avg_calls = _avg_from_llm_calls()
            tok, calls = tok or avg_tok, calls or avg_calls
        cloud_tokens = local_tokens = tok * calls
    cloud = cloud_tokens * (0.8 * incoming + 0.2 * outgoing) / 1e6
    local = local_tokens * local_rate / 1e6
    hybrid = share * local + (1 - share) * cloud
    lines = ["# Экономика банковского чата", "",
             f"Расчёт на {volume:g} диалогов в месяц. В батарее один сценарий — один ход, "
             "включая отказы до вызова модели. В общем журнале единица наблюдения — trace_id с вызовами.",
             "", f"Тарифы из .env, ₽/млн: вход {incoming:g}, выход {outgoing:g}, локаль {local_rate:g}. "
             "Для прогноза облака принята смесь 80% входа и 20% выхода. "
             "Локальный тариф считается добавочным переменным расходом.",
             "", f"Допущения: покупка {args.hardware_cost:g} ₽ на {args.amort_years:g} года "
             f"либо аренда {args.rent_monthly:g} ₽/мес; в расчёте железо {capital:.2f} ₽/мес. "
             f"Питание {args.power_w:g} Вт × 720 ч × {args.kwh_price:g} ₽/кВт·ч = {electricity:.2f} ₽/мес. "
             f"Сопровождение {args.support_monthly:g} ₽/мес. Доля локальных вызовов {share:.2%}.",
             "", "| Прогноз TCO | Фиксированные ₽/мес | Переменные ₽/мес | Итого ₽/мес | ₽/диалог |",
             "|---|---:|---:|---:|---:|"]
    for name, base, unit in (("Облако", 0, cloud), ("Локаль", fixed, local), ("Гибрид", fixed*share, hybrid)):
        lines.append(f"| {name} | {base:.0f} | {unit*volume:.0f} | {base+unit*volume:.0f} | "
                     f"{base/volume+unit:.4f} |")
    savings = cloud - local
    lines += ["", f"break-even: с {break_even(fixed, savings)} диалогов/мес при текущих параметрах "
              f"(экономия до фиксированных затрат {savings:.6f} ₽/диалог). "
              f"При удвоении цены электричества — {break_even(fixed+electricity, savings)}. "
              f"При половинном объёме ({volume/2:g}) порог тот же; облако {cloud*volume/2:.0f} ₽, "
              f"локаль {fixed+local*volume/2:.0f} ₽, гибрид {fixed*share+hybrid*volume/2:.0f} ₽/мес."]
    if configs:
        import json
        benches = []
        for path in args.bench or []:
            b = json.loads(path.read_text(encoding="utf-8"))
            benches.append(f"{b['ttft_p50_s']:.3f}/{b['ttft_p95_s']:.3f}; {b['tok_s_avg']:.1f}")
        lines += ["", "## Фактические прогоны", "",
                  f"Гибрид обслужил локально {configs[2]['local']} из {configs[2]['calls']} вызовов "
                  f"({observed_share:.2%}). Цена по журналу учитывает каждый входной и выходной токен "
                  "по своему тарифу. В колонке полной цены добавлена доля фиксированных расходов при заданном объёме.",
                  "", "| Прогон | Качество | Вызовы | Токенов/ход | p50/p95 вызова, мс | TTFT p50/p95, с; ток/с | ₽/ход по журналу | Полная ₽/ход |",
                  "|---|---:|---:|---:|---|---|---:|---:|"]
        names = ["Облако", "Локаль", "Гибрид"]
        ttfts = benches + ["по выбранному провайдеру"] if benches else ["—"] * 3
        for c, name, ttft, base in zip(configs, names, ttfts, (0, fixed, fixed*share)):
            lines.append(f"| [{name}](../runs/{c['path'].name}/report.md) | {c['quality']} | "
                         f"{c['calls']} | {c['tokens']:.1f} | {c['delay']} | {ttft} | "
                         f"{c['price']:.5f} | {c['price']+base/volume:.5f} |")
        lines += ["", "| Сценарий | Облако, ₽ | Локаль, ₽ | Гибрид, ₽ |", "|---|---:|---:|---:|"]
        for scenario in configs[0]["scenarios"]:
            lines.append("| " + scenario + " | " + " | ".join(f"{c['scenarios'][scenario]:.5f}" for c in configs) + " |")
        lines += ["", f"По фактической пропорции входа/выхода порог составляет "
                  f"{break_even(fixed, configs[0]['price']-configs[1]['price'])} диалогов/мес. "
                  "Прогноз гибрида взвешивает чистые конфигурации по доле вызовов, а журнал отражает "
                  "разную длину и сложность конкретных запросов. Пропорциональное распределение фиксированных "
                  "расходов предполагает, что оставшуюся мощность можно использовать для других задач.",
                  "", f"При объёме выше расчётного порога ({break_even(fixed, savings)} в месяц) "
                  "локаль выгодна для чтения баланса и подготовки блокировки с подтверждением. "
                  "Составной запрос о балансе и условиях карты оставляем облаку: локаль пропустила поиск в базе знаний. "
                  "Справочные ответы требуют доработки. При малом объёме и покупке отдельного сервера "
                  "фиксированные расходы делают облако дешевле. Расчёт предполагает, что нагрузка помещается на одном стенде."]
    output = "\n".join(lines) + "\n"
    if args.out:
        Path(args.out).write_text(output, encoding="utf-8")
    print(output)

if __name__ == "__main__":
    main()
