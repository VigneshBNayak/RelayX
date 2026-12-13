import asyncio
import ipaddress
import logging
import os
import socket
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, HttpUrl
from sqlalchemy import select, update
from sqlalchemy.orm import Session, selectinload

from services.common.db import Base, SessionFactory, get_db
from services.delivery_service.app.models import Delivery, DeliveryAttempt

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("relayx.deliveries")
MAX_ATTEMPTS = 4
REQUEST_TIMEOUT = 10.0
BACKOFF_BASE_SECONDS = float(os.getenv("RETRY_BACKOFF_BASE_SECONDS", "1"))


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(bind=SessionFactory.kw["bind"])
    yield


app = FastAPI(title="RelayX Delivery Service", version="1.0.0", lifespan=lifespan)


class DeliveryCreate(BaseModel):
    event_id: str = Field(min_length=1, max_length=36)
    event_type: str = Field(min_length=1, max_length=200)
    payload: dict[str, Any]
    destination_url: HttpUrl


class AttemptRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    attempt_number: int
    response_status: int | None
    response_body: str | None
    delivery_status: str
    processing_duration: float
    created_at: datetime


class DeliveryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    delivery_id: str
    event_id: str
    event_type: str
    destination_url: str
    status: str
    attempt_count: int
    created_at: datetime
    updated_at: datetime
    attempts: list[AttemptRead]


def validate_destination(url: str) -> None:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
        raise HTTPException(status_code=422, detail="Destination must be an HTTP(S) URL without credentials")
    if os.getenv("RELAYX_ENV", "development").lower() != "production":
        return
    try:
        addresses = {ipaddress.ip_address(parsed.hostname)}
    except ValueError:
        try:
            addresses = {
                ipaddress.ip_address(result[4][0])
                for result in socket.getaddrinfo(parsed.hostname, parsed.port or 443)
            }
        except (OSError, ValueError):
            raise HTTPException(status_code=422, detail="Destination hostname could not be resolved")
    if not addresses or any(not address.is_global for address in addresses):
        raise HTTPException(status_code=422, detail="Private and non-public destinations are not allowed")


async def set_event_status(event_id: str, event_status: str) -> None:
    event_service = os.getenv("EVENT_SERVICE_URL", "http://event-service:8000").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            response = await client.patch(
                f"{event_service}/events/{event_id}/status", json={"status": event_status}
            )
            response.raise_for_status()
    except httpx.HTTPError:
        logger.warning("Could not synchronize status for event %s", event_id)


async def process_delivery(delivery_id: str) -> None:
    with SessionFactory() as db:
        claimed = db.execute(
            update(Delivery)
            .where(Delivery.delivery_id == delivery_id, Delivery.status.in_(["pending", "failed"]))
            .values(status="processing", updated_at=datetime.now(timezone.utc))
        )
        db.commit()
        if claimed.rowcount != 1:
            return
        delivery = db.scalar(
            select(Delivery).where(Delivery.delivery_id == delivery_id).options(selectinload(Delivery.attempts))
        )
        if delivery is None:
            return
        event_id = delivery.event_id
        destination_url = delivery.destination_url
        payload = {"id": event_id, "type": delivery.event_type, "data": delivery.payload}

    await set_event_status(event_id, "processing")
    final_status = "failed"
    for attempt_number in range(1, MAX_ATTEMPTS + 1):
        if attempt_number > 1:
            await asyncio.sleep(BACKOFF_BASE_SECONDS * (2 ** (attempt_number - 2)))
        started = time.perf_counter()
        response_status = None
        response_body = None
        try:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT, follow_redirects=False) as client:
                response = await client.post(destination_url, json=payload)
                response_status = response.status_code
                response_body = response.text[:2000]
                response.raise_for_status()
            attempt_status = "succeeded"
        except httpx.HTTPError as error:
            attempt_status = "failed"
            logger.info("Delivery %s attempt %s failed: %s", delivery_id, attempt_number, type(error).__name__)

        with SessionFactory() as db:
            delivery = db.scalar(select(Delivery).where(Delivery.delivery_id == delivery_id))
            if delivery is None:
                return
            delivery.attempt_count += 1
            delivery.status = "succeeded" if attempt_status == "succeeded" else "processing"
            db.add(
                DeliveryAttempt(
                    delivery_id=delivery_id,
                    event_id=event_id,
                    attempt_number=delivery.attempt_count,
                    response_status=response_status,
                    response_body=response_body,
                    delivery_status=attempt_status,
                    processing_duration=time.perf_counter() - started,
                )
            )
            db.commit()
        if attempt_status == "succeeded":
            final_status = "succeeded"
            break

    with SessionFactory() as db:
        delivery = db.scalar(select(Delivery).where(Delivery.delivery_id == delivery_id))
        if delivery:
            delivery.status = final_status
            db.commit()
    await set_event_status(event_id, final_status)


@app.get("/health")
def health() -> dict[str, str]:
    return {"service": "delivery-service", "status": "ok"}


@app.post("/deliveries", response_model=DeliveryRead, status_code=status.HTTP_202_ACCEPTED)
def create_delivery(
    body: DeliveryCreate,
    background_tasks: BackgroundTasks,
    response: Response,
    db: Session = Depends(get_db),
) -> Delivery:
    validate_destination(str(body.destination_url))
    existing = db.scalar(
        select(Delivery).where(Delivery.event_id == body.event_id).options(selectinload(Delivery.attempts))
    )
    if existing:
        if existing.status == "failed":
            raise HTTPException(status_code=409, detail="Delivery already failed; use the retry endpoint")
        response.status_code = status.HTTP_200_OK
        return existing
    delivery = Delivery(
        delivery_id=str(uuid.uuid4()),
        event_id=body.event_id,
        event_type=body.event_type,
        payload=body.payload,
        destination_url=str(body.destination_url),
        status="pending",
    )
    db.add(delivery)
    db.commit()
    db.refresh(delivery)
    background_tasks.add_task(process_delivery, delivery.delivery_id)
    return delivery


@app.get("/deliveries", response_model=list[DeliveryRead])
def list_deliveries(
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
) -> list[Delivery]:
    return list(
        db.scalars(
            select(Delivery)
            .options(selectinload(Delivery.attempts))
            .order_by(Delivery.created_at.desc())
            .offset(offset)
            .limit(limit)
        ).all()
    )


@app.get("/deliveries/{event_id}", response_model=DeliveryRead)
def get_delivery(event_id: str, db: Session = Depends(get_db)) -> Delivery:
    delivery = db.scalar(
        select(Delivery).where(Delivery.event_id == event_id).options(selectinload(Delivery.attempts))
    )
    if delivery is None:
        raise HTTPException(status_code=404, detail="Delivery not found")
    return delivery


@app.post("/deliveries/{event_id}/retry", response_model=DeliveryRead, status_code=status.HTTP_202_ACCEPTED)
def retry_delivery(
    event_id: str, background_tasks: BackgroundTasks, db: Session = Depends(get_db)
) -> Delivery:
    delivery = db.scalar(
        select(Delivery).where(Delivery.event_id == event_id).options(selectinload(Delivery.attempts))
    )
    if delivery is None:
        raise HTTPException(status_code=404, detail="Delivery not found")
    if delivery.status != "failed":
        raise HTTPException(status_code=409, detail="Only failed deliveries can be retried")
    delivery.status = "pending"
    db.commit()
    db.refresh(delivery)
    background_tasks.add_task(process_delivery, delivery.delivery_id)
    return delivery
