import csv
import math
import sys

REQUIRED_REQUESTS = {"GET /health", "POST /conversions", "GET /conversions"}
P95_LIMIT_MS = 500


def main(path: str) -> int:
    with open(path, newline="", encoding="utf-8") as results:
        samples = list(csv.DictReader(results))

    if not REQUIRED_REQUESTS.issubset(sample["label"] for sample in samples):
        print(
            "В результатах JMeter отсутствует хотя бы одна из трёх обязательных операций.",
            file=sys.stderr,
        )
        return 1

    elapsed = sorted(int(sample["elapsed"]) for sample in samples)
    total = len(elapsed)
    errors = sum(sample["success"].lower() != "true" for sample in samples)
    p95 = elapsed[math.ceil(total * 0.95) - 1]
    print(
        f"Запросов: {total}, ошибок: {errors / total:.2%} (порог 1%), p95: {p95} мс (порог {P95_LIMIT_MS} мс)"
    )
    return int(errors * 100 > total or p95 > P95_LIMIT_MS)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
