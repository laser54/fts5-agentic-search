"""Baseline measurement of Raw FTS5 (BM25 + trigram fallback) without LangGraph."""

import argparse
import statistics
import time
from dataclasses import dataclass

from app.config import get_settings
from app.db import get_connection
from app.search import search_fts5


@dataclass(frozen=True)
class BaselineCase:
    group: str
    query: str
    expected_title_substr: str


BASELINE_CASES: list[BaselineCase] = [
    # 1. Прямые запросы + русская морфология / падежи
    BaselineCase(
        "direct_morphology",
        "возврат товара надлежащего качества",
        "Возврат товара надлежащего качества",
    ),
    BaselineCase(
        "direct_morphology",
        "сроки хранения в пункте самовывоза",
        "Сроки хранения заказа в пункте самовывоза",
    ),
    BaselineCase(
        "direct_morphology",
        "двойное списание платёжным шлюзом",
        "Двойное списание средств",
    ),
    BaselineCase(
        "direct_morphology",
        "сброс двухфакторной аутентификации",
        "Настройка и сброс двухфакторной аутентификации",
    ),
    BaselineCase(
        "direct_morphology",
        "доверенность на получение организацией",
        "представителем организации по доверенности",
    ),
    # 2. Опечатки (проверка fallback на documents_trigram)
    BaselineCase("typos", "возврат сертефиката", "Возврат подарочного сертификата"),
    BaselineCase("typos", "отмена рассрочьки", "Оплата заказа в рассрочку"),
    BaselineCase(
        "typos",
        "камерческий акт пересылки",
        "Повреждение груза при курьерской пересылке",
    ),
    BaselineCase("typos", "фискольный чек ОФД", "Формирование фискального чека"),
    BaselineCase("typos", "разблокировка учотной записи", "Восстановление доступа и разблокировка"),
    # 3. Разговорный сленг / синонимы (ожидаемо проблемная зона для голого FTS5)
    BaselineCase("synonyms_slang", "клиент просит бабки назад", "Срок зачисления денежных средств"),
    BaselineCase(
        "synonyms_slang",
        "потерял квитанцию как сдать покупку",
        "отсутствии бумажного чека",
    ),
    BaselineCase(
        "synonyms_slang",
        "подписка сама списала деньги",
        "Отключение автопродления подписки",
    ),
    BaselineCase("synonyms_slang", "юрик просит закрывашки", "оформление закрывающих документов"),
    BaselineCase(
        "synonyms_slang",
        "не пускает в личный кабинет",
        "Восстановление доступа и разблокировка",
    ),
    # 4. Условия, пороги и отрицания
    BaselineCase(
        "conditions_negations",
        "прошло больше 14 дней возврат",
        "Возврат товара надлежащего качества",
    ),
    BaselineCase(
        "conditions_negations",
        "для юридических лиц 14 дней",
        "Правила возврата и обмена для юридических лиц",
    ),
    BaselineCase(
        "conditions_negations",
        "задержка отгрузки более 48 часов",
        "Задержка отгрузки со склада более 48 часов",
    ),
    BaselineCase(
        "conditions_negations",
        "частичный выкуп при предоплате",
        "Частичный выкуп и примерка",
    ),
    BaselineCase(
        "conditions_negations",
        "удаление данных 152-ФЗ",
        "Удаление персональных данных",
    ),
]


def percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (len(sorted_values) - 1) * pct
    low = int(rank)
    high = min(low + 1, len(sorted_values) - 1)
    frac = rank - low
    return sorted_values[low] * (1.0 - frac) + sorted_values[high] * frac


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Raw FTS5 baseline benchmark.")
    parser.add_argument("--profile", default=None, help="Profile name (defaults to support).")
    args = parser.parse_args()

    settings = get_settings()
    db_path = settings.profile_db_path(args.profile)
    if not db_path.exists():
        raise SystemExit(
            f"Database {db_path} not found. Run `python scripts/seed_support_db.py` first."
        )

    latencies_ms: list[float] = []
    group_hits: dict[str, list[bool]] = {}
    misses: list[tuple[str, str, list[str]]] = []

    with get_connection(db_path) as conn:
        total_docs = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
        for case in BASELINE_CASES:
            t0 = time.perf_counter()
            hits = search_fts5(conn, [case.query], limit=3)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            latencies_ms.append(elapsed_ms)

            matched = any(
                case.expected_title_substr.lower() in hit.title.lower() for hit in hits
            )
            group_hits.setdefault(case.group, []).append(matched)
            if not matched:
                misses.append((case.group, case.query, [h.title for h in hits]))

    all_results = [flag for flags in group_hits.values() for flag in flags]
    overall_recall = sum(all_results) / len(all_results)
    sorted_lat = sorted(latencies_ms)
    p50 = statistics.median(sorted_lat)
    p95 = percentile(sorted_lat, 0.95)

    print(f"Raw FTS5 Baseline on {db_path} ({total_docs} docs, {len(all_results)} queries)")
    print("-" * 68)
    print(f"{'Group':<24} | {'Hits / Total':<12} | {'Recall@3':>8}")
    print("-" * 68)
    for group, flags in group_hits.items():
        recall = sum(flags) / len(flags)
        print(f"{group:<24} | {sum(flags):>4} / {len(flags):<5} | {recall:>7.1%}")
    print("-" * 68)
    print(
        f"{'OVERALL':<24} | {sum(all_results):>4} / {len(all_results):<5} | {overall_recall:>7.1%}"
    )
    print(f"Latency: p50 = {p50:.2f} ms, p95 = {p95:.2f} ms")

    if misses:
        print("\nBaseline misses (motivating Agentic Search in Days 4-6):")
        for group, query, got_titles in misses:
            preview = "; ".join(got_titles) if got_titles else "<no hits>"
            print(f"  - [{group}] '{query}' -> got: {preview}")


if __name__ == "__main__":
    main()
