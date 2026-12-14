import logging
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, HttpUrl
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from fastapi.responses import JSONResponse
from services.common.db import Base, SessionFactory, ensure_tenant_column, get_db
from services.common.auth import (
    InternalContext,
    internal_service_dependency,
    validate_service_config,
)
from services.common.cache import event_cache_key
from services.event_service.app.models import Event

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("relayx.events")


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(bind=SessionFactory.kw["bind"])
    ensure_tenant_column("events")
    validate_service_config("event", {"gateway", "delivery", "analytics"}, "public")
    yield


app = FastAPI(title="RelayX Event Service", version="1.0.0", lifespan=lifespan)
GATEWAY_AUTH = internal_service_dependency("event", {"gateway"})
READ_AUTH = internal_service_dependency("event", {"gateway", "analytics"})
DELIVERY_AUTH = internal_service_dependency("event", {"delivery"})
STATUS_UPDATE_AUTH = internal_service_dependency("event", {"delivery", "gateway"})


@app.exception_handler(SQLAlchemyError)
async def database_error_handler(_request: Request, error: SQLAlchemyError) -> JSONResponse:
    logger.error("Event database operation failed: %s", type(error).__name__)
    return JSONResponse(status_code=503, content={"detail": "Database operation failed"})


class EventCreate(BaseModel):
    event_type: str = Field(min_length=1, max_length=200)
    payload: dict[str, Any]
    destination_url: HttpUrl


class EventRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    event_id: str
    tenant_id: str
    event_type: str
    payload: dict[str, Any]
    destination_url: str
    status: str
    idempotency_key: str | None
    created_at: datetime
    updated_at: datetime


class EventStatusUpdate(BaseModel):
    status: str = Field(pattern="^(pending|processing|succeeded|failed)$")


@app.get("/health")
def health() -> dict[str, str]:
    return {"service": "event-service", "status": "ok"}


@app.post("/events", response_model=EventRead, status_code=status.HTTP_201_CREATED)
def create_event(
    body: EventCreate,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=255),
    auth: InternalContext = Depends(GATEWAY_AUTH),
    db: Session = Depends(get_db),
) -> Event:
    tenant_id = auth.tenant_id
    if idempotency_key:
        existing = db.scalar(
            select(Event).where(
                Event.tenant_id == tenant_id,
                Event.idempotency_key == idempotency_key,
            )
        )
        if existing:
            response.status_code = status.HTTP_200_OK
            return existing

    event = Event(
        event_id=str(uuid.uuid4()),
        tenant_id=tenant_id,
        event_type=body.event_type,
        payload=body.payload,
        destination_url=str(body.destination_url),
        status="pending",
        idempotency_key=idempotency_key,
    )
    db.add(event)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if idempotency_key:
            existing = db.scalar(
                select(Event).where(
                    Event.tenant_id == tenant_id,
                    Event.idempotency_key == idempotency_key,
                )
            )
            if existing:
                response.status_code = status.HTTP_200_OK
                return existing
        logger.warning("Event persistence conflict")
        raise HTTPException(status_code=409, detail="Event conflicts with an existing record")
    db.refresh(event)
    return event


@app.get("/events", response_model=list[EventRead])
def list_events(
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    auth: InternalContext = Depends(READ_AUTH),
    db: Session = Depends(get_db),
) -> list[Event]:
    return list(
        db.scalars(
            select(Event)
            .where(Event.tenant_id == auth.tenant_id)
            .order_by(Event.created_at.desc())
            .offset(offset)
            .limit(limit)
        ).all()
    )


@app.get("/events/{event_id}", response_model=EventRead)
def get_event(
    event_id: str,
    auth: InternalContext = Depends(READ_AUTH),
    db: Session = Depends(get_db),
) -> Event:
    event = db.scalar(
        select(Event).where(Event.event_id == event_id, Event.tenant_id == auth.tenant_id)
    )
    if event is None:
        raise HTTPException(status_code=404, detail="Event not found")
    return event


@app.get("/events/{event_id}/delivery-check", status_code=status.HTTP_204_NO_CONTENT)
def authorize_delivery(
    event_id: str,
    auth: InternalContext = Depends(DELIVERY_AUTH),
    db: Session = Depends(get_db),
) -> Response:
    event_exists = db.scalar(
        select(Event.event_id).where(
            Event.event_id == event_id,
            Event.tenant_id == auth.tenant_id,
        )
    )
    if event_exists is None:
        raise HTTPException(status_code=404, detail="Event not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.patch("/events/{event_id}/status", status_code=status.HTTP_204_NO_CONTENT)
async def update_event_status(
    event_id: str,
    body: EventStatusUpdate,
    auth: InternalContext = Depends(STATUS_UPDATE_AUTH),
    db: Session = Depends(get_db),
) -> Response:
    event = db.scalar(
        select(Event).where(Event.event_id == event_id, Event.tenant_id == auth.tenant_id)
    )
    if event is None:
        raise HTTPException(status_code=404, detail="Event not found")
    event.status = body.status
    db.commit()
    db.refresh(event)
    redis = Redis.from_url(
        os.getenv("REDIS_URL", "redis://redis:6379/0"),
        decode_responses=True,
        socket_connect_timeout=1,
    )
    try:
        await redis.delete(
            event_cache_key(auth.tenant_id, event_id),
            f"relayx:event:{event_id}",
        )
    except RedisError:
        logger.warning("Redis event cache invalidation unavailable")
    finally:
        await redis.aclose()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
