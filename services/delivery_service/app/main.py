import asyncio
import logging
import math
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_serializer
from sqlalchemy import and_, exists, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, selectinload

from services.common.db import Base, SessionFactory, ensure_tenant_column, get_db
from services.common.auth import (
    InternalContext,
    InternalRecoveryContext,
    create_internal_headers,
    internal_delivery_recovery_dependency,
    internal_service_dependency,
    validate_service_config,
    valid_tenant_id,
)
from services.common.redaction import redact_destination_url
from services.delivery_service.app.models import Delivery, DeliveryAttempt, DeliveryStatusOutbox
from services.delivery_service.app.webhook import UnsafeDestination, post_webhook, validate_destination

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("relayx.deliveries")
MAX_ATTEMPTS = 4
REQUEST_TIMEOUT = 10.0
BACKOFF_BASE_SECONDS = float(os.getenv("RETRY_BACKOFF_BASE_SECONDS", "1"))
MAX_BACKOFF_BASE_SECONDS = 5.0
PROCESSING_STALE_AFTER_SECONDS = 120
RECOVERY_BATCH_SIZE = 100
STATUS_OUTBOX_MAX_BACKOFF_SECONDS = 300

if not math.isfinite(BACKOFF_BASE_SECONDS) or not 0 <= BACKOFF_BASE_SECONDS <= MAX_BACKOFF_BASE_SECONDS:
    raise RuntimeError("RETRY_BACKOFF_BASE_SECONDS must be between 0 and 5")


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(bind=SessionFactory.kw["bind"])
    ensure_tenant_column("deliveries")
    backfill_terminal_delivery_status_outbox()
    validate_service_config("delivery", {"gateway", "analytics", "event"}, "public")
    yield


app = FastAPI(title="RelayX Delivery Service", version="1.0.0", lifespan=lifespan)
GATEWAY_AUTH = internal_service_dependency("delivery", {"gateway"})
READ_AUTH = internal_service_dependency("delivery", {"gateway", "analytics"})
RECOVERY_INVENTORY_AUTH = internal_delivery_recovery_dependency()


def backfill_terminal_delivery_status_outbox(engine=None) -> None:
    engine = engine or SessionFactory.kw["bind"]
    insert_for_dialect = {
        "postgresql": postgresql_insert,
        "sqlite": sqlite_insert,
    }.get(engine.dialect.name)
    if insert_for_dialect is None:
        raise RuntimeError("Unsupported database dialect for delivery status outbox migration")
    transition_exists = exists(
        select(DeliveryStatusOutbox.id).where(
            DeliveryStatusOutbox.delivery_id == Delivery.delivery_id,
            DeliveryStatusOutbox.delivery_attempt_count == Delivery.attempt_count,
        )
    )
    terminal_deliveries = (
        select(
            Delivery.delivery_id,
            Delivery.event_id,
            Delivery.tenant_id,
            Delivery.status,
            Delivery.attempt_count,
            literal(0),
        )
        .where(
            Delivery.status.in_(("succeeded", "failed")),
            Delivery.tenant_id.notin_(("legacy", "__relayx_unassigned__")),
            ~transition_exists,
        )
    )
    statement = insert_for_dialect(DeliveryStatusOutbox).from_select(
        [
            "delivery_id",
            "event_id",
            "tenant_id",
            "status",
            "delivery_attempt_count",
            "retry_count",
        ],
        terminal_deliveries,
    ).on_conflict_do_nothing(
        index_elements=["delivery_id", "delivery_attempt_count"]
    )
    with engine.begin() as connection:
        connection.execute(statement)


@app.exception_handler(SQLAlchemyError)
async def database_error_handler(_request: Request, error: SQLAlchemyError) -> JSONResponse:
    logger.error("Delivery database operation failed: %s", type(error).__name__)
    return JSONResponse(status_code=503, content={"detail": "Database operation failed"})


class DeliveryCreate(BaseModel):
    event_id: str = Field(min_length=1, max_length=36)
    event_type: str = Field(min_length=1, max_length=200)
    payload: dict[str, Any]
    destination_url: HttpUrl


class AttemptRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    attempt_number: int
    response_status: int | None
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

    @field_serializer("destination_url")
    def serialize_destination_url(self, value: str) -> str:
        return redact_destination_url(value)


async def verify_event_ownership(event_id: str, auth: InternalContext) -> None:
    event_service = os.getenv("EVENT_SERVICE_URL", "http://event-service:8000").rstrip("/")
    headers = create_internal_headers("delivery", "event", auth.tenant_id, auth.token)
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            response = await client.get(
                f"{event_service}/events/{event_id}/delivery-check",
                headers=headers,
            )
            if response.status_code == 404:
                raise HTTPException(status_code=404, detail="Event not found")
            response.raise_for_status()
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError) as error:
        logger.warning("Could not verify event ownership: %s", type(error).__name__)
        raise HTTPException(status_code=502, detail="Event ownership could not be verified") from error

async def set_event_status(event_id: str, auth: InternalContext, event_status: str) -> None:
    event_service = os.getenv("EVENT_SERVICE_URL", "http://event-service:8000").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            response = await client.patch(
                f"{event_service}/events/{event_id}/status",
                json={"status": event_status},
                headers=create_internal_headers("delivery", "event", auth.tenant_id, auth.token),
            )
            response.raise_for_status()
    except httpx.HTTPError:
        logger.warning("Could not synchronize status for event %s", event_id)


def claim_delivery(
    delivery_id: str,
    tenant_id: str,
    recover_stale_processing: bool = False,
) -> bool:
    now = datetime.now(timezone.utc)
    eligible_status = Delivery.status.in_(["pending", "failed"])
    if recover_stale_processing:
        eligible_status = or_(
            Delivery.status == "pending",
            and_(
                Delivery.status == "processing",
                Delivery.updated_at
                < now - timedelta(seconds=PROCESSING_STALE_AFTER_SECONDS),
            ),
        )
    with SessionFactory() as db:
        claimed = db.execute(
            update(Delivery)
            .where(
                Delivery.delivery_id == delivery_id,
                Delivery.tenant_id == tenant_id,
                eligible_status,
            )
            .values(status="processing", updated_at=now)
        )
        db.commit()
        return claimed.rowcount == 1


async def process_delivery(
    delivery_id: str,
    auth: InternalContext,
    already_claimed: bool = False,
) -> None:
    if not already_claimed and not claim_delivery(delivery_id, auth.tenant_id):
        return
    with SessionFactory() as db:
        delivery = db.scalar(
            select(Delivery)
            .where(Delivery.delivery_id == delivery_id, Delivery.tenant_id == auth.tenant_id)
            .options(selectinload(Delivery.attempts))
        )
        if delivery is None:
            return
        event_id = delivery.event_id
        destination_url = delivery.destination_url
        payload = {"id": event_id, "type": delivery.event_type, "data": delivery.payload}

    await set_event_status(event_id, auth, "processing")
    for attempt_number in range(1, MAX_ATTEMPTS + 1):
        if attempt_number > 1:
            await asyncio.sleep(BACKOFF_BASE_SECONDS * (2 ** (attempt_number - 2)))
        started = time.perf_counter()
        response_status = None
        try:
            response = await post_webhook(
                destination_url,
                payload,
                REQUEST_TIMEOUT,
                idempotency_key=event_id,
            )
            response_status = response.status_code
            response.raise_for_status()
            attempt_status = "succeeded"
        except httpx.HTTPError as error:
            attempt_status = "failed"
            logger.info("Delivery %s attempt %s failed: %s", delivery_id, attempt_number, type(error).__name__)

        with SessionFactory() as db:
            delivery = db.scalar(
                select(Delivery).where(
                    Delivery.delivery_id == delivery_id,
                    Delivery.tenant_id == auth.tenant_id,
                )
            )
            if delivery is None:
                return
            delivery.attempt_count += 1
            is_terminal_attempt = attempt_status == "succeeded" or attempt_number == MAX_ATTEMPTS
            delivery.status = (
                attempt_status
                if attempt_status == "succeeded"
                else "failed"
                if is_terminal_attempt
                else "processing"
            )
            db.add(
                DeliveryAttempt(
                    delivery_id=delivery_id,
                    event_id=event_id,
                    attempt_number=delivery.attempt_count,
                    response_status=response_status,
                    delivery_status=attempt_status,
                    processing_duration=time.perf_counter() - started,
                )
            )
            if is_terminal_attempt:
                db.add(
                    DeliveryStatusOutbox(
                        delivery_id=delivery_id,
                        event_id=event_id,
                        tenant_id=auth.tenant_id,
                        status=delivery.status,
                        delivery_attempt_count=delivery.attempt_count,
                    )
                )
            db.commit()
        if is_terminal_attempt:
            break



@app.get("/health")
def health() -> dict[str, str]:
    return {"service": "delivery-service", "status": "ok"}


@app.post("/deliveries", response_model=DeliveryRead, status_code=status.HTTP_202_ACCEPTED)
async def create_delivery(
    body: DeliveryCreate,
    background_tasks: BackgroundTasks,
    response: Response,
    auth: InternalContext = Depends(GATEWAY_AUTH),
    db: Session = Depends(get_db),
) -> Delivery:
    tenant_id = auth.tenant_id
    try:
        await validate_destination(str(body.destination_url))
    except UnsafeDestination as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    await verify_event_ownership(body.event_id, auth)
    existing = db.scalar(
        select(Delivery)
        .where(Delivery.event_id == body.event_id, Delivery.tenant_id == tenant_id)
        .options(selectinload(Delivery.attempts))
    )
    if existing:
        if existing.status == "failed":
            raise HTTPException(status_code=409, detail="Delivery already failed; use the retry endpoint")
        response.status_code = status.HTTP_200_OK
        return existing
    delivery = Delivery(
        delivery_id=str(uuid.uuid4()),
        event_id=body.event_id,
        tenant_id=tenant_id,
        event_type=body.event_type,
        payload=body.payload,
        destination_url=str(body.destination_url),
        status="pending",
    )
    db.add(delivery)
    try:
        db.commit()
    except IntegrityError as error:
        db.rollback()
        existing = db.scalar(
            select(Delivery)
            .where(Delivery.event_id == body.event_id, Delivery.tenant_id == tenant_id)
            .options(selectinload(Delivery.attempts))
        )
        if existing is not None:
            if existing.status == "failed":
                raise HTTPException(status_code=409, detail="Delivery already failed; use the retry endpoint")
            response.status_code = status.HTTP_200_OK
            return existing
        raise HTTPException(status_code=404, detail="Event not found") from error
    db.refresh(delivery)
    background_tasks.add_task(process_delivery, delivery.delivery_id, auth)
    return delivery


@app.get("/deliveries", response_model=list[DeliveryRead])
def list_deliveries(
    limit: int = Query(default=100, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    auth: InternalContext = Depends(READ_AUTH),
    db: Session = Depends(get_db),
) -> list[Delivery]:
    return list(
        db.scalars(
            select(Delivery)
            .where(Delivery.tenant_id == auth.tenant_id)
            .options(selectinload(Delivery.attempts))
            .order_by(Delivery.created_at.desc())
            .offset(offset)
            .limit(limit)
        ).all()
    )


@app.get("/internal/deliveries/recoverable", response_model=list[str])
def list_recoverable_deliveries(
    auth: InternalContext = Depends(GATEWAY_AUTH),
    db: Session = Depends(get_db),
) -> list[str]:
    stale_before = datetime.now(timezone.utc) - timedelta(
        seconds=PROCESSING_STALE_AFTER_SECONDS
    )
    return list(
        db.scalars(
            select(Delivery.delivery_id)
            .where(
                Delivery.tenant_id == auth.tenant_id,
                or_(
                    Delivery.status == "pending",
                    and_(
                        Delivery.status == "processing",
                        Delivery.updated_at < stale_before,
                    ),
                ),
            )
            .order_by(Delivery.created_at.asc())
            .limit(RECOVERY_BATCH_SIZE)
        ).all()
    )


@app.get("/internal/deliveries/recovery-tenants", response_model=list[str])
def list_recovery_tenants(
    _auth: InternalRecoveryContext = Depends(RECOVERY_INVENTORY_AUTH),
    db: Session = Depends(get_db),
) -> list[str]:
    stale_before = datetime.now(timezone.utc) - timedelta(
        seconds=PROCESSING_STALE_AFTER_SECONDS
    )
    recoverable_status = or_(
        Delivery.status == "pending",
        and_(
            Delivery.status == "processing",
            Delivery.updated_at < stale_before,
        ),
    )
    delivery_tenants = db.scalars(
        select(Delivery.tenant_id).distinct().where(recoverable_status)
    ).all()
    due_outbox_tenants = db.scalars(
        select(DeliveryStatusOutbox.tenant_id)
        .distinct()
        .where(
            DeliveryStatusOutbox.completed_at.is_(None),
            DeliveryStatusOutbox.next_attempt_at <= datetime.now(timezone.utc),
        )
    ).all()
    return sorted(
        tenant_id
        for tenant_id in set(delivery_tenants).union(due_outbox_tenants)
        if valid_tenant_id(tenant_id)
    )


class DeliveryStatusOutboxRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    event_id: str
    status: str


@app.get("/internal/delivery-status-outbox", response_model=list[DeliveryStatusOutboxRead])
def list_delivery_status_outbox(
    auth: InternalContext = Depends(GATEWAY_AUTH),
    db: Session = Depends(get_db),
) -> list[DeliveryStatusOutbox]:
    return list(
        db.scalars(
            select(DeliveryStatusOutbox)
            .where(
                DeliveryStatusOutbox.tenant_id == auth.tenant_id,
                DeliveryStatusOutbox.completed_at.is_(None),
                DeliveryStatusOutbox.next_attempt_at <= datetime.now(timezone.utc),
            )
            .order_by(DeliveryStatusOutbox.id.asc())
            .limit(RECOVERY_BATCH_SIZE)
        ).all()
    )


@app.post("/internal/delivery-status-outbox/{outbox_id}/complete")
def complete_delivery_status_outbox(
    outbox_id: int,
    auth: InternalContext = Depends(GATEWAY_AUTH),
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    completed = db.execute(
        update(DeliveryStatusOutbox)
        .where(
            DeliveryStatusOutbox.id == outbox_id,
            DeliveryStatusOutbox.tenant_id == auth.tenant_id,
            DeliveryStatusOutbox.completed_at.is_(None),
        )
        .values(completed_at=datetime.now(timezone.utc))
    )
    db.commit()
    return {"completed": completed.rowcount == 1}


@app.post("/internal/delivery-status-outbox/{outbox_id}/defer")
def defer_delivery_status_outbox(
    outbox_id: int,
    auth: InternalContext = Depends(GATEWAY_AUTH),
    db: Session = Depends(get_db),
) -> dict[str, bool]:
    operation = db.scalar(
        select(DeliveryStatusOutbox).where(
            DeliveryStatusOutbox.id == outbox_id,
            DeliveryStatusOutbox.tenant_id == auth.tenant_id,
            DeliveryStatusOutbox.completed_at.is_(None),
        )
    )
    if operation is None:
        return {"deferred": False}
    delay = min(
        10 * (2 ** min(operation.retry_count, 5)),
        STATUS_OUTBOX_MAX_BACKOFF_SECONDS,
    )
    operation.retry_count += 1
    operation.next_attempt_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
    db.commit()
    return {"deferred": True}


@app.post("/internal/deliveries/{delivery_id}/process", status_code=status.HTTP_202_ACCEPTED)
def schedule_recoverable_delivery(
    delivery_id: str,
    background_tasks: BackgroundTasks,
    auth: InternalContext = Depends(GATEWAY_AUTH),
) -> dict[str, bool]:
    claimed = claim_delivery(
        delivery_id,
        auth.tenant_id,
        recover_stale_processing=True,
    )
    if claimed:
        background_tasks.add_task(process_delivery, delivery_id, auth, True)
    return {"scheduled": claimed}


@app.get("/deliveries/{event_id}", response_model=DeliveryRead)
def get_delivery(
    event_id: str,
    auth: InternalContext = Depends(READ_AUTH),
    db: Session = Depends(get_db),
) -> Delivery:
    delivery = db.scalar(
        select(Delivery)
        .where(Delivery.event_id == event_id, Delivery.tenant_id == auth.tenant_id)
        .options(selectinload(Delivery.attempts))
    )
    if delivery is None:
        raise HTTPException(status_code=404, detail="Delivery not found")
    return delivery


@app.post("/deliveries/{event_id}/retry", response_model=DeliveryRead, status_code=status.HTTP_202_ACCEPTED)
def retry_delivery(
    event_id: str,
    background_tasks: BackgroundTasks,
    auth: InternalContext = Depends(GATEWAY_AUTH),
    db: Session = Depends(get_db),
) -> Delivery:
    delivery = db.scalar(
        select(Delivery)
        .where(Delivery.event_id == event_id, Delivery.tenant_id == auth.tenant_id)
        .options(selectinload(Delivery.attempts))
    )
    if delivery is None:
        raise HTTPException(status_code=404, detail="Delivery not found")
    if delivery.status != "failed":
        raise HTTPException(status_code=409, detail="Only failed deliveries can be retried")
    pending_status_sync = db.scalar(
        select(DeliveryStatusOutbox.id)
        .where(
            DeliveryStatusOutbox.delivery_id == delivery.delivery_id,
            DeliveryStatusOutbox.tenant_id == auth.tenant_id,
            DeliveryStatusOutbox.completed_at.is_(None),
        )
        .limit(1)
    )
    if pending_status_sync is not None:
        raise HTTPException(
            status_code=409,
            detail="Delivery status synchronization is pending",
        )
    delivery.status = "pending"
    db.commit()
    db.refresh(delivery)
    background_tasks.add_task(process_delivery, delivery.delivery_id, auth)
    return delivery
