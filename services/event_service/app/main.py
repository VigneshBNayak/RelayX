import logging
import os
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, HttpUrl
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from services.common.db import Base, SessionFactory, get_db
from services.event_service.app.models import Event

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("relayx.events")


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(bind=SessionFactory.kw["bind"])
    yield


app = FastAPI(title="RelayX Event Service", version="1.0.0", lifespan=lifespan)


class EventCreate(BaseModel):
    event_type: str = Field(min_length=1, max_length=200)
    payload: dict[str, Any]
    destination_url: HttpUrl


class EventRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    event_id: str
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
    db: Session = Depends(get_db),
) -> Event:
    if idempotency_key:
        existing = db.scalar(select(Event).where(Event.idempotency_key == idempotency_key))
        if existing:
            response.status_code = status.HTTP_200_OK
            return existing

    event = Event(
        event_id=str(uuid.uuid4()),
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
            existing = db.scalar(select(Event).where(Event.idempotency_key == idempotency_key))
            if existing:
                response.status_code = status.HTTP_200_OK
                return existing
        logger.exception("Could not persist event")
        raise HTTPException(status_code=409, detail="Event conflicts with an existing record")
    db.refresh(event)
    return event


@app.get("/events", response_model=list[EventRead])
def list_events(
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> list[Event]:
    return list(
        db.scalars(select(Event).order_by(Event.created_at.desc()).offset(offset).limit(limit)).all()
    )


@app.get("/events/{event_id}", response_model=EventRead)
def get_event(event_id: str, db: Session = Depends(get_db)) -> Event:
    event = db.scalar(select(Event).where(Event.event_id == event_id))
    if event is None:
        raise HTTPException(status_code=404, detail="Event not found")
    return event


@app.patch("/events/{event_id}/status", response_model=EventRead)
async def update_event_status(event_id: str, body: EventStatusUpdate, db: Session = Depends(get_db)) -> Event:
    event = db.scalar(select(Event).where(Event.event_id == event_id))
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
        await redis.delete(f"relayx:event:{event_id}")
    except RedisError:
        logger.warning("Redis event cache invalidation unavailable")
    finally:
        await redis.aclose()
    return event
