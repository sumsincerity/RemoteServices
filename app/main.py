import json
import os
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from time import perf_counter
from typing import Annotated, Literal, Self, get_args

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel, ConfigDict, WithJsonSchema, model_validator
from sqlalchemy import URL, DateTime, text
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Field, Session, SQLModel, create_engine, select

Currency = Literal["EUR", "USD", "GBP", "RUB"]
CURRENCIES = get_args(Currency)
Rate = Annotated[Decimal, Field(gt=0, max_digits=16, decimal_places=10)]
Amount = Annotated[
    Decimal,
    Field(gt=0, max_digits=12, decimal_places=2),
    WithJsonSchema(
        {
            "description": "Positive amount up to 9999999999.99, in units of 0.01.",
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
            raise ValueError("Source and target currencies must be different")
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


class ErrorResponse(BaseModel):
    detail: str


RATE_LIMIT_RESPONSE = {
    429: {"model": ErrorResponse, "description": "Public request rate limit exceeded"}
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
    return create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 3})


@asynccontextmanager
async def lifespan(app: FastAPI):
    engine = database_engine()
    try:
        # shortcut: creates the initial schema only, add migrations when the schema changes.
        SQLModel.metadata.create_all(engine)
        app.state.engine = engine
        provider = os.getenv("FRANKFURTER_BASE_URL", "https://api.frankfurter.dev")
        with httpx.Client(base_url=provider, timeout=5) as rates:
            app.state.rates = rates
            yield
    finally:
        engine.dispose()


app = FastAPI(title="Currency Converter", version="1.0.0", lifespan=lifespan)
request_count = Counter("http_requests_total", "Completed HTTP requests", ["status"])
duration = Histogram("http_request_duration_seconds", "HTTP request processing time")
conversion_duration = Histogram(
    "conversion_step_duration_seconds",
    "Time spent fetching the rate and saving a conversion",
    ["step"],
)


def get_session(request: Request) -> Iterator[Session]:
    with Session(request.app.state.engine) as session:
        yield session


DatabaseSession = Annotated[Session, Depends(get_session)]


@app.middleware("http")
async def record_metrics(request: Request, call_next):
    if request.url.path in {"/metrics", "/health"}:
        return await call_next(request)

    started_at = perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        request_count.labels(status=str(status)).inc()
        duration.observe(perf_counter() - started_at)


@app.get("/metrics", include_in_schema=False)
def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get(
    "/health",
    responses={
        503: {"model": ErrorResponse, "description": "PostgreSQL is unavailable"}
    },
)
def health(session: DatabaseSession) -> dict[str, str]:
    try:
        session.execute(text("SELECT 1"))
    except SQLAlchemyError:
        raise HTTPException(503, "Database unavailable") from None
    return {"status": "ok"}


@app.post(
    "/conversions",
    status_code=201,
    response_model=ConversionResponse,
    responses={
        **RATE_LIMIT_RESPONSE,
        400: {
            "model": ErrorResponse,
            "description": "The request body could not be parsed",
        },
        502: {
            "model": ErrorResponse,
            "description": "Frankfurter could not provide an exchange rate",
        },
    },
)
def create_conversion(
    conversion: ConversionRequest, session: DatabaseSession, request: Request
) -> Conversion:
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
            raise ValueError("Unexpected currency pair")
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, "Exchange rate unavailable") from None

    result = (conversion.amount * rate.rate).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    record = Conversion(
        **conversion.model_dump(), rate=rate.rate, rate_date=rate.date, result=result
    )
    with conversion_duration.labels("database").time():
        session.add(record)
        session.commit()
        session.refresh(record)
    return record


@app.get(
    "/conversions",
    response_model=list[ConversionResponse],
    responses=RATE_LIMIT_RESPONSE,
)
def list_conversions(session: DatabaseSession) -> list[Conversion]:
    return list(
        session.exec(select(Conversion).order_by(Conversion.id.desc()).limit(50))
    )
