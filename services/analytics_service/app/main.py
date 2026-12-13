import os
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException

app = FastAPI(title="RelayX Analytics Service", version="1.0.0")
REQUEST_TIMEOUT = 5.0


@app.get("/health")
def health() -> dict[str, str]:
    return {"service": "analytics-service", "status": "ok"}


async def fetch_json(url: str) -> Any:
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            response = await client.get(url)
            response.raise_for_status()
            return response.json()
    except httpx.HTTPError as error:
        raise HTTPException(status_code=502, detail="A dependent service is unavailable") from error


async def get_metrics() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    event_service = os.getenv("EVENT_SERVICE_URL", "http://event-service:8000").rstrip("/")
    delivery_service = os.getenv("DELIVERY_SERVICE_URL", "http://delivery-service:8000").rstrip("/")
    events, deliveries = await fetch_json(f"{event_service}/events?limit=1000"), await fetch_json(
        f"{delivery_service}/deliveries?limit=1000"
    )
    return events, deliveries


@app.get("/analytics/overview")
async def overview() -> dict[str, Any]:
    events, deliveries = await get_metrics()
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
async def delivery_analytics() -> dict[str, Any]:
    _, deliveries = await get_metrics()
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
async def event_analytics() -> dict[str, Any]:
    events, _ = await get_metrics()
    counts: dict[str, int] = {}
    for event in events:
        counts[event["status"]] = counts.get(event["status"], 0) + 1
    return {"total": len(events), "by_status": counts, "recent_events": events[:20]}
