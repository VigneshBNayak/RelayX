import os
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException
from services.common.auth import (
    InternalContext,
    create_internal_headers,
    internal_service_dependency,
    validate_service_config,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    validate_service_config("analytics", {"gateway", "event", "delivery"}, "public")
    yield


app = FastAPI(title="RelayX Analytics Service", version="1.0.0", lifespan=lifespan)
REQUEST_TIMEOUT = 5.0
GATEWAY_AUTH = internal_service_dependency("analytics", {"gateway"})


@app.get("/health")
def health() -> dict[str, str]:
    return {"service": "analytics-service", "status": "ok"}


async def fetch_json(url: str, headers: dict[str, str] | None = None) -> Any:
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return response.json()
    except (httpx.HTTPError, ValueError) as error:
        raise HTTPException(status_code=502, detail="A dependent service is unavailable") from error


async def get_metrics(auth: InternalContext) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    event_service = os.getenv("EVENT_SERVICE_URL", "http://event-service:8000").rstrip("/")
    delivery_service = os.getenv("DELIVERY_SERVICE_URL", "http://delivery-service:8000").rstrip("/")
    event_headers = create_internal_headers("analytics", "event", auth.tenant_id, auth.token)
    delivery_headers = create_internal_headers("analytics", "delivery", auth.tenant_id, auth.token)
    events, deliveries = await fetch_json(
        f"{event_service}/events?limit=1000",
        headers=event_headers,
    ), await fetch_json(
        f"{delivery_service}/deliveries?limit=1000",
        headers=delivery_headers,
    )
    return events, deliveries


@app.get("/analytics/overview")
async def overview(auth: InternalContext = Depends(GATEWAY_AUTH)) -> dict[str, Any]:
    events, deliveries = await get_metrics(auth)
    succeeded = sum(delivery["status"] == "succeeded" for delivery in deliveries)
    failed = sum(delivery["status"] == "failed" for delivery in deliveries)
    total = len(deliveries)
    durations = [
        attempt["processing_duration"]
        for delivery in deliveries
        for attempt in delivery.get("attempts", [])
    ]
    return {
        "event_count": len(events),
        "delivery_count": total,
        "successful_deliveries": succeeded,
        "failed_deliveries": failed,
        "success_percentage": round(succeeded / total * 100, 2) if total else 0.0,
        "average_attempt_latency_seconds": round(sum(durations) / len(durations), 4) if durations else 0.0,
    }


@app.get("/analytics/deliveries")
async def delivery_analytics(auth: InternalContext = Depends(GATEWAY_AUTH)) -> dict[str, Any]:
    _, deliveries = await get_metrics(auth)
    counts: dict[str, int] = {}
    for delivery in deliveries:
        counts[delivery["status"]] = counts.get(delivery["status"], 0) + 1
    total = len(deliveries)
    succeeded = counts.get("succeeded", 0)
    return {
        "total": total,
        "by_status": counts,
        "success_percentage": round(succeeded / total * 100, 2) if total else 0.0,
    }


@app.get("/analytics/events")
async def event_analytics(auth: InternalContext = Depends(GATEWAY_AUTH)) -> dict[str, Any]:
    events, _ = await get_metrics(auth)
    counts: dict[str, int] = {}
    for event in events:
        counts[event["status"]] = counts.get(event["status"], 0) + 1
    recent_events = [
        {
            key: event[key]
            for key in ("event_id", "event_type", "status", "created_at", "updated_at")
            if key in event
        }
        for event in events[:20]
    ]
    return {"total": len(events), "by_status": counts, "recent_events": recent_events}
