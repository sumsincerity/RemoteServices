import os
import subprocess
from datetime import date
from decimal import Decimal
from secrets import token_hex
from shutil import which
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from sqlalchemy import event, text
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, create_engine

from app import main

PAYLOAD = {"amount": "10.05", "source": "EUR", "target": "USD"}
RATE = {"date": "2026-11-30", "base": "EUR", "quote": "USD", "rate": 1.1}


@pytest.fixture(scope="session")
def postgres():
    if os.getenv("POSTGRES_PASSWORD"):
        yield
        return

    docker = which("docker")
    if docker is None:
        pytest.exit(
            "Запустите Docker или настройте тестовую базу PostgreSQL по инструкции в README.md.",
            returncode=2,
        )

    container = f"remoteservices-test-{uuid4().hex}"
    settings = {
        "POSTGRES_USER": "converter",
        "POSTGRES_DB": "converter",
        "POSTGRES_PASSWORD": token_hex(24),
    }
    variables = [f"--env={name}" for name in settings]
    start = [docker, "run", "-d", "--rm", f"--name={container}", *variables]
    start += ["--publish=127.0.0.1::5432", "postgres:17-alpine"]
    ready = (
        "until pg_isready -q -h 127.0.0.1 -U converter -d converter; do sleep 1; done"
    )
    try:
        subprocess.run(
            start, env=os.environ | settings, stdout=subprocess.DEVNULL, check=True
        )
        subprocess.run(
            [docker, "exec", container, "timeout", "30", "sh", "-c", ready], check=True
        )
        address = subprocess.check_output(
            [docker, "port", container, "5432/tcp"], text=True
        )
        settings["POSTGRES_HOST"] = "127.0.0.1"
        settings["POSTGRES_PORT"] = address.strip().rsplit(":", 1)[1]
        with pytest.MonkeyPatch.context() as environment:
            for name, value in settings.items():
                environment.setenv(name, value)
            yield
    except subprocess.CalledProcessError:
        pytest.exit(
            "Не удалось запустить временную базу PostgreSQL. Проверьте вывод Docker выше.",
            returncode=2,
        )
    finally:
        subprocess.run(
            [docker, "rm", "-f", container], capture_output=True, check=False
        )


@pytest.fixture
def database(monkeypatch, postgres):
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


@pytest.mark.parametrize(
    ("payload", "rate", "result"),
    [
        (PAYLOAD, RATE, "11.06"),
        (
            {"amount": "1000.00", "source": "RUB", "target": "USD"},
            RATE | {"base": "RUB", "rate": 0.012345},
            "12.35",
        ),
        (
            {"amount": "10.05", "source": "EUR", "target": "RUB"},
            RATE | {"quote": "RUB", "rate": 89.9},
            "903.50",
        ),
    ],
)
def test_conversion_rounds_and_persists(
    client, database, monkeypatch, payload, rate, result
):
    def get_rate(request, **kwargs):
        assert str(request.url) == (
            f"https://api.frankfurter.dev/v2/rate/{payload['source']}/{payload['target']}"
        )
        assert request.extensions["timeout"]["read"] == 5
        return httpx.Response(200, json=rate, request=request)

    monkeypatch.setattr(main.app.state.rates, "send", get_rate)
    statements = []

    def record_statement(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.split(maxsplit=1)[0].upper())

    event.listen(database, "before_cursor_execute", record_statement)
    try:
        response = client.post("/conversions", json=payload)
    finally:
        event.remove(database, "before_cursor_execute", record_statement)

    assert response.status_code == 201
    assert statements == ["INSERT"]
    conversion = response.json()
    assert conversion["source"] == payload["source"]
    assert conversion["target"] == payload["target"]
    assert conversion["result"] == result
    assert conversion["rate_date"] == rate["date"]
    assert Decimal(conversion["rate"]) == Decimal(str(rate["rate"]))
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
        pytest.fail("Запрос с некорректными данными дошёл до поставщика курсов")

    monkeypatch.setattr(main.app.state.rates, "send", unexpected_request)
    assert client.post("/conversions", json=PAYLOAD | invalid).status_code == 422
    assert client.get("/conversions").json() == []


@pytest.mark.parametrize("failure", ["timeout", "http", "malformed", "wrong-pair"])
def test_provider_failure_does_not_create_history(client, monkeypatch, failure):
    def get_rate(request, **kwargs):
        if failure == "timeout":
            raise httpx.ReadTimeout(
                "Истекло время ожидания тестового запроса", request=request
            )
        if failure == "http":
            return httpx.Response(503, request=request)
        if failure == "malformed":
            return httpx.Response(200, content=b"?", request=request)
        return httpx.Response(200, json=RATE | {"quote": "GBP"}, request=request)

    monkeypatch.setattr(main.app.state.rates, "send", get_rate)
    assert client.post("/conversions", json=PAYLOAD).status_code == 502
    assert client.get("/conversions").json() == []


def test_health_and_metrics(client, database, monkeypatch):
    def completed(status):
        return REGISTRY.get_sample_value("http_requests_total", {"status": status}) or 0

    before = completed("200")
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/conversions").status_code == 200
    metrics = client.get("/metrics")
    assert metrics.status_code == 200
    assert completed("200") == before + 1
    assert 'http_requests_total{status="200"}' in metrics.text
    assert "http_request_duration_seconds_bucket" in metrics.text

    broken = create_engine(
        database.url.set(port=1), connect_args={"connect_timeout": 1}
    )
    monkeypatch.setattr(main.app.state, "engine", broken)
    try:
        assert client.get("/health").status_code == 503
        failures = completed("500")
        with pytest.raises(SQLAlchemyError):
            client.get("/conversions")
        assert completed("500") == failures + 1
    finally:
        broken.dispose()
