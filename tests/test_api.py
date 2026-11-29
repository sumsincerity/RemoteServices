from datetime import date
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import Session, create_engine

from app import main

PAYLOAD = {"amount": "10.05", "source": "EUR", "target": "USD"}
RATE = {"date": "2026-11-30", "base": "EUR", "quote": "USD", "rate": 1.1}


@pytest.fixture
def database(monkeypatch):
    engine = main.database_engine()
    schema = f"test_{uuid4().hex}"
    with engine.begin() as connection:
        connection.execute(text(f"CREATE SCHEMA {schema}"))
    isolated = engine.execution_options(schema_translate_map={None: schema})
    monkeypatch.setattr(main, "database_engine", lambda: isolated)
    try:
        yield isolated
    finally:
        with engine.begin() as connection:
            connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        engine.dispose()


@pytest.fixture
def client(database):
    with TestClient(main.app) as client:
        yield client


def test_conversion_rounds_and_persists(client, monkeypatch):
    def get_rate(url, *, timeout):
        assert url == "https://api.frankfurter.dev/v2/rate/EUR/USD"
        assert timeout == 5
        return httpx.Response(200, json=RATE, request=httpx.Request("GET", url))

    monkeypatch.setattr(main.httpx, "get", get_rate)
    response = client.post("/conversions", json=PAYLOAD)

    assert response.status_code == 201
    conversion = response.json()
    assert conversion["result"] == "11.06"
    assert conversion["rate_date"] == RATE["date"]
    assert Decimal(conversion["rate"]) == Decimal("1.1")
    assert client.get("/conversions").json() == [conversion]


def test_history_returns_latest_50(client, database):
    with Session(database) as session:
        session.add_all(
            main.Conversion(
                amount=amount,
                source="EUR",
                target="USD",
                rate=Decimal("1.1"),
                rate_date=date.fromisoformat(RATE["date"]),
                result=Decimal(amount) * Decimal("1.1"),
            )
            for amount in range(1, 56)
        )
        session.commit()

    response = client.get("/conversions")
    assert response.status_code == 200
    assert [Decimal(item["amount"]) for item in response.json()] == list(
        range(55, 5, -1)
    )


@pytest.mark.parametrize(
    "invalid",
    [{"amount": 0}, {"amount": "1.001"}, {"target": "EUR"}, {"source": "JPY"}],
)
def test_invalid_conversion(client, monkeypatch, invalid):
    def unexpected_request(*args, **kwargs):
        pytest.fail("Invalid input reached the rate provider")

    monkeypatch.setattr(main.httpx, "get", unexpected_request)
    assert client.post("/conversions", json=PAYLOAD | invalid).status_code == 422
    assert client.get("/conversions").json() == []


@pytest.mark.parametrize("failure", ["timeout", "http", "malformed", "wrong-pair"])
def test_provider_failure_does_not_create_history(client, monkeypatch, failure):
    def get_rate(url, *, timeout):
        request = httpx.Request("GET", url)
        if failure == "timeout":
            raise httpx.ReadTimeout("Test timeout", request=request)
        if failure == "http":
            return httpx.Response(503, request=request)
        if failure == "malformed":
            return httpx.Response(200, content=b"unparseable", request=request)
        return httpx.Response(200, json=RATE | {"quote": "GBP"}, request=request)

    monkeypatch.setattr(main.httpx, "get", get_rate)
    assert client.post("/conversions", json=PAYLOAD).status_code == 502
    assert client.get("/conversions").json() == []


def test_health_and_metrics(client, database, monkeypatch):
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/conversions").status_code == 200
    metrics = client.get("/metrics")
    assert metrics.status_code == 200
    assert 'http_requests_total{status="200"}' in metrics.text
    assert "http_request_duration_seconds_bucket" in metrics.text

    broken = create_engine(
        database.url.set(port=1), connect_args={"connect_timeout": 1}
    )
    monkeypatch.setattr(main.app.state, "engine", broken)
    try:
        assert client.get("/health").status_code == 503
    finally:
        broken.dispose()
