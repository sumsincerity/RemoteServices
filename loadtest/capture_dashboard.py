"""Export the Grafana dashboard and its Prometheus data for the exact JMeter run."""

import csv
import json
import sys
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

from playwright.sync_api import sync_playwright


def main(directory: Path, origin: str):
    with (directory / "results.jtl").open(encoding="utf-8", newline="") as source:
        samples = list(csv.DictReader(source))
    start = min(int(s["timeStamp"]) for s in samples)
    end = max(int(s["timeStamp"]) + int(s["elapsed"]) for s in samples)
    grafana = origin.rstrip("/")
    with urlopen(
        f"{grafana}/api/dashboards/uid/currency-converter", timeout=15
    ) as result:
        definition = json.load(result)
    titles = {panel["title"] for panel in definition["dashboard"]["panels"]}
    required = {
        "Requests per second",
        "Server error rate (5xx)",
        "Response time p95",
        "Conversion step p95",
    }
    if missing := required - titles:
        raise RuntimeError(f"Missing Grafana panels: {sorted(missing)}")
    proxy = f"{grafana}/api/datasources/proxy/uid/prometheus/api/v1/query_range"
    queries = {
        "rps": 'sum(rate(http_requests_total{job="converter"}[20s]))',
        "api_p95": 'histogram_quantile(0.95,sum by (le)(rate(http_request_duration_seconds_bucket{job="converter"}[20s])))',
        "step_p95": 'histogram_quantile(0.95,sum by (le,step)(rate(conversion_step_duration_seconds_bucket{job="converter"}[20s])))',
    }
    evidence = {"from_ms": start, "to_ms": end, "series": {}}
    for label, expr in queries.items():
        params = urlencode(
            {"query": expr, "start": start / 1000, "end": end / 1000, "step": 5}
        )
        with urlopen(f"{proxy}?{params}", timeout=15) as result:
            series = json.load(result)["data"]["result"]
        if not any(float(value) > 0 for item in series for _, value in item["values"]):
            raise RuntimeError(f"No measured data in Grafana for {label}")
        evidence["series"][label] = series
    (directory / "prometheus.json").write_text(
        json.dumps(evidence, indent=2), encoding="utf-8"
    )

    dashboard = (
        f"{grafana}/d/currency-converter/currency-converter?from={start}&to={end}&kiosk&theme=light"
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(
            viewport={"width": 1500, "height": 900}, device_scale_factor=1
        )
        page.on("pageerror", lambda exc: print(f"Grafana UI: {exc}"))
        page.on("requestfailed", lambda req: print(f"{req.failure}: {req.url}"))
        page.on("console", lambda msg: print(msg.text) if msg.type == "error" else None)
        page.on(
            "response",
            lambda r: (
                print(f"Grafana HTTP {r.status}: {r.url}") if r.status >= 400 else None
            ),
        )
        try:
            page.goto(dashboard, wait_until="domcontentloaded", timeout=60000)
            page.locator(".uplot canvas").nth(3).wait_for(timeout=45000)
            page.screenshot(path=directory / "grafana.png", full_page=True)
        except Exception:
            print(page.locator("body").inner_text()[:1800])
            page.screenshot(path=directory / "grafana-error.png")
            raise
        finally:
            browser.close()


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2])
