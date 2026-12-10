import json
import os
from collections.abc import Sequence
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from time import perf_counter
from typing import Annotated, Literal, Self, get_args

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel, ConfigDict, WithJsonSchema, model_validator
from sqlalchemy import URL, DateTime, insert, select, text
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Field, SQLModel, create_engine
from starlette.types import ASGIApp, Message, Receive, Scope, Send

Currency = Literal["EUR", "USD", "GBP", "RUB"]
CURRENCIES = get_args(Currency)
Rate = Annotated[Decimal, Field(gt=0, max_digits=16, decimal_places=10)]
Amount = Annotated[
    Decimal,
    Field(gt=0, max_digits=12, decimal_places=2),
    WithJsonSchema(
        {
            "description": "Положительная сумма до 9 999 999 999,99 с точностью до сотых.",
            "anyOf": [
                {
                    "type": "number",
                    "minimum": 0.01,
                    "maximum": 9999999999.99,
                    "multipleOf": 0.01,
                },
                {
                    "type": "string",
                    "pattern": r"^(?:[1-9][0-9]{0,9}(?:\.[0-9]{1,2})?|0\.(?:0[1-9]|[1-9][0-9]?))$",
                },
            ],
        },
        mode="validation",
    ),
]


class ConversionRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "oneOf": [
                {
                    "properties": {
                        "source": {"const": source},
                        "target": {"enum": [c for c in CURRENCIES if c != source]},
                    }
                }
                for source in CURRENCIES
            ],
            "examples": [
                {"amount": "10.00", "source": "EUR", "target": "USD"},
                {"amount": "1000.00", "source": "RUB", "target": "USD"},
            ],
        }
    )

    amount: Amount
    source: Currency
    target: Currency

    @model_validator(mode="after")
    def require_different_currencies(self) -> Self:
        if self.source == self.target:
            raise ValueError("Исходная и целевая валюты должны различаться")
        return self


class ExchangeRate(BaseModel):
    base: Currency
    quote: Currency
    date: date
    rate: Rate


class Conversion(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    amount: Decimal = Field(max_digits=12, decimal_places=2)
    source: str
    target: str
    rate: Decimal = Field(max_digits=16, decimal_places=10)
    rate_date: date
    result: Decimal = Field(max_digits=18, decimal_places=2)
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC), sa_type=DateTime(timezone=True)
    )


class ConversionResponse(BaseModel):
    id: int
    amount: Decimal
    source: Currency
    target: Currency
    rate: Decimal
    rate_date: date
    result: Decimal
    created_at: datetime


conversions = Conversion.__table__
insert_conversion = insert(conversions).returning(conversions)
latest_conversions = select(conversions).order_by(conversions.c.id.desc()).limit(50)


class ErrorResponse(BaseModel):
    detail: str


RATE_LIMIT_RESPONSE = {
    429: {
        "model": ErrorResponse,
        "description": "Превышен лимит запросов к публичному API",
    }
}


def database_engine():
    url = URL.create(
        "postgresql+psycopg",
        username=os.getenv("POSTGRES_USER", "converter"),
        password=os.environ["POSTGRES_PASSWORD"],
        host=os.getenv("POSTGRES_HOST", "127.0.0.1"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        database=os.getenv("POSTGRES_DB", "converter"),
    )
    return create_engine(
        url,
        pool_pre_ping=True,
        skip_autocommit_rollback=True,
        connect_args={"connect_timeout": 3},
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    engine = database_engine()
    try:
        SQLModel.metadata.create_all(engine)
        app.state.engine = engine.execution_options(isolation_level="AUTOCOMMIT")
        provider = os.getenv("FRANKFURTER_BASE_URL", "https://api.frankfurter.dev")
        with httpx.Client(base_url=provider, timeout=5) as rates:
            app.state.rates = rates
            yield
    finally:
        engine.dispose()


app = FastAPI(title="Конвертер валют", version="1.0.0", lifespan=lifespan)
request_count = Counter(
    "http_requests_total", "Количество обработанных HTTP-запросов", ["status"]
)
duration = Histogram(
    "http_request_duration_seconds", "Время обработки HTTP-запроса до начала ответа"
)
conversion_duration = Histogram(
    "conversion_step_duration_seconds",
    "Время получения курса и сохранения конвертации по этапам",
    ["step"],
)


class RequestMetricsMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in {"/health", "/metrics"}:
            await self.app(scope, receive, send)
            return

        started = perf_counter()
        response_started = False

        def observe(status: int) -> None:
            request_count.labels(status=str(status)).inc()
            duration.observe(perf_counter() - started)

        async def send_response(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                observe(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, send_response)
        finally:
            if not response_started:
                observe(500)


app.add_middleware(RequestMetricsMiddleware)


@app.get("/metrics", include_in_schema=False)
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get(
    "/health",
    summary="Проверить доступность базы данных",
    responses={
        503: {
            "model": ErrorResponse,
            "description": "База данных PostgreSQL недоступна",
        }
    },
)
def health(request: Request) -> dict[str, str]:
    try:
        with request.app.state.engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except SQLAlchemyError:
        raise HTTPException(503, "База данных недоступна") from None
    return {"status": "ok"}


@app.post(
    "/conversions",
    summary="Создать конвертацию",
    status_code=201,
    response_model=ConversionResponse,
    responses={
        **RATE_LIMIT_RESPONSE,
        400: {
            "model": ErrorResponse,
            "description": "Не удалось разобрать тело запроса",
        },
        502: {
            "model": ErrorResponse,
            "description": "Не удалось получить курс валют у Frankfurter",
        },
    },
)
def create_conversion(conversion: ConversionRequest, request: Request) -> RowMapping:
    try:
        with conversion_duration.labels("provider").time():
            response = request.app.state.rates.get(
                f"v2/rate/{conversion.source}/{conversion.target}"
            )
        response.raise_for_status()
        rate = ExchangeRate.model_validate(
            json.loads(response.content, parse_float=Decimal)
        )
        if (rate.base, rate.quote) != (conversion.source, conversion.target):
            raise ValueError("Получен курс для другой валютной пары")
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, "Курс валют недоступен") from None

    result = (conversion.amount * rate.rate).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    values = conversion.model_dump() | {
        "rate": rate.rate,
        "rate_date": rate.date,
        "result": result,
    }
    with (
        conversion_duration.labels("database").time(),
        request.app.state.engine.begin() as connection,
    ):
        return connection.execute(insert_conversion, values).mappings().one()


@app.get(
    "/conversions",
    summary="Получить историю конвертаций",
    response_model=list[ConversionResponse],
    responses=RATE_LIMIT_RESPONSE,
)
def list_conversions(request: Request) -> Sequence[RowMapping]:
    with request.app.state.engine.connect() as connection:
        return connection.execute(latest_conversions).mappings().all()
