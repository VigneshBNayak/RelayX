import json
import logging
import os
import time

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("relayx.gateway")
app = FastAPI(title="RelayX API Gateway", version="1.0.0")
REQUEST_TIMEOUT = 10.0
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")
EVENT_SERVICE_URL = os.getenv("EVENT_SERVICE_URL", "http://event-service:8000").rstrip("/")
DELIVERY_SERVICE_URL = os.getenv("DELIVERY_SERVICE_URL", "http://delivery-service:8000").rstrip("/")
ANALYTICS_SERVICE_URL = os.getenv("ANALYTICS_SERVICE_URL", "http://analytics-service:8000").rstrip("/")


async def get_redis() -> Redis:
    return Redis.from_url(REDIS_URL, decode_responses=True, socket_connect_timeout=1)


async def downstream(method: str, url: str, **kwargs) -> httpx.Response:
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            response = await client.request(method, url, **kwargs)
            response.raise_for_status()
            return response
    except httpx.HTTPStatusError as error:
        raise HTTPException(status_code=error.response.status_code, detail=error.response.text) from error
    except httpx.HTTPError as error:
        logger.warning("A downstream service request failed: %s", type(error).__name__)
        raise HTTPException(status_code=502, detail="A downstream service is unavailable") from error


@app.middleware("http")
async def rate_limit(request: Request, call_next):
    if request.url.path == "/health":
        return await call_next(request)
    client_ip = request.client.host if request.client else "unknown"
    try:
        redis = await get_redis()
        try:
            key = f"relayx:rate:{client_ip}"
            count = await redis.incr(key)
            if count == 1:
                await redis.expire(key, 60)
            if count > int(os.getenv("RATE_LIMIT_PER_MINUTE", "120")):
                return JSONResponse(status_code=429, content={"detail": "Rate limit exceeded"})
        finally:
            await redis.aclose()
    except (RedisError, OSError, ValueError):
        logger.warning("Redis rate limiting unavailable; allowing request")
    return await call_next(request)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    started = time.perf_counter()
    response = None
    try:
        response = await call_next(request)
        return response
    finally:
        logger.info(
            "request method=%s path=%s status=%s duration_ms=%.2f",
            request.method,
            request.url.path,
            response.status_code if response else "error",
            (time.perf_counter() - started) * 1000,
        )


@app.get("/health")
async def health() -> dict[str, str]:
    return {"service": "api-gateway", "status": "ok"}


@app.post("/api/events")
async def create_event(request: Request, response: Response):
    body = await request.json()
    idempotency_key = request.headers.get("Idempotency-Key")
    headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
    result = await downstream("POST", f"{EVENT_SERVICE_URL}/events", json=body, headers=headers)
    event = result.json()
    try:
        await downstream(
            "POST",
            f"{DELIVERY_SERVICE_URL}/deliveries",
            json={
                "event_id": event["event_id"],
                "event_type": event["event_type"],
                "payload": event["payload"],
                "destination_url": event["destination_url"],
            },
        )
    except HTTPException as error:
        logger.warning("Delivery enqueue failed for event %s", event.get("event_id"))
        raise HTTPException(
            status_code=502,
            detail={"message": "Event was created but delivery could not be queued", "event_id": event["event_id"]},
        ) from error
    response.status_code = result.status_code
    try:
        redis = await get_redis()
        try:
            await redis.setex(f"relayx:event:{event['event_id']}", 300, json.dumps(event))
        finally:
            await redis.aclose()
    except (RedisError, OSError):
        logger.warning("Redis event cache unavailable")
    return event


@app.get("/api/events")
async def list_events(request: Request):
    return (await downstream("GET", f"{EVENT_SERVICE_URL}/events", params=request.query_params)).json()


@app.get("/api/events/{event_id}")
async def get_event(event_id: str):
    try:
        redis = await get_redis()
        try:
            cached = await redis.get(f"relayx:event:{event_id}")
        finally:
            await redis.aclose()
        if cached:
            return json.loads(cached)
    except (RedisError, OSError, json.JSONDecodeError):
        logger.warning("Redis event cache unavailable")
    event = (await downstream("GET", f"{EVENT_SERVICE_URL}/events/{event_id}")).json()
    try:
        redis = await get_redis()
        try:
            await redis.setex(f"relayx:event:{event_id}", 300, json.dumps(event))
        finally:
            await redis.aclose()
    except (RedisError, OSError):
        logger.warning("Redis event cache unavailable")
    return event


@app.get("/api/events/{event_id}/deliveries")
async def get_deliveries(event_id: str):
    return (await downstream("GET", f"{DELIVERY_SERVICE_URL}/deliveries/{event_id}")).json()


@app.post("/api/events/{event_id}/retry")
async def retry_delivery(event_id: str):
    return (await downstream("POST", f"{DELIVERY_SERVICE_URL}/deliveries/{event_id}/retry")).json()


@app.get("/api/analytics/{report}")
async def analytics_report(report: str):
    if report not in {"overview", "deliveries", "events"}:
        raise HTTPException(status_code=404, detail="Analytics report not found")
    return (await downstream("GET", f"{ANALYTICS_SERVICE_URL}/analytics/{report}")).json()
