import asyncio
import ipaddress
import json
import logging
import math
import os
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError
from services.common.auth import (
    create_internal_headers,
    create_delivery_recovery_headers,
    parse_api_keys,
    require_api_key,
    validate_service_config,
    valid_tenant_id,
)
from services.common.cache import event_cache_key
from services.common.redaction import redact_destination_url

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("relayx.gateway")
REQUEST_TIMEOUT = 10.0
DELIVERY_RECOVERY_INTERVAL_SECONDS = 10.0
MIN_DELIVERY_RECOVERY_INTERVAL_SECONDS = 10.0
MAX_DELIVERY_RECOVERY_INTERVAL_SECONDS = 3600.0
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")
EVENT_SERVICE_URL = os.getenv("EVENT_SERVICE_URL", "http://event-service:8000").rstrip("/")
DELIVERY_SERVICE_URL = os.getenv("DELIVERY_SERVICE_URL", "http://delivery-service:8000").rstrip("/")
ANALYTICS_SERVICE_URL = os.getenv("ANALYTICS_SERVICE_URL", "http://analytics-service:8000").rstrip("/")
RELAYX_REQUIRE_HTTPS = os.getenv("RELAYX_REQUIRE_HTTPS", "false").strip().lower()
TRUSTED_PROXY_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()


@asynccontextmanager
async def lifespan(_: FastAPI):
    parse_api_keys()
    if RELAYX_REQUIRE_HTTPS not in {"true", "false"}:
        raise RuntimeError("RELAYX_REQUIRE_HTTPS must be true or false")
    global TRUSTED_PROXY_NETWORKS
    TRUSTED_PROXY_NETWORKS = parse_trusted_proxy_cidrs()
    global DELIVERY_RECOVERY_INTERVAL_SECONDS
    DELIVERY_RECOVERY_INTERVAL_SECONDS = parse_delivery_recovery_interval()
    validate_service_config("gateway", {"event", "delivery", "analytics"}, "private")
    recovery_task = asyncio.create_task(recover_pending_deliveries())
    try:
        yield
    finally:
        recovery_task.cancel()
        try:
            await recovery_task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="RelayX API Gateway", version="1.0.0", lifespan=lifespan)


def parse_delivery_recovery_interval() -> float:
    raw = os.getenv("RELAYX_DELIVERY_RECOVERY_INTERVAL_SECONDS", "10")
    try:
        interval = float(raw)
    except ValueError:
        raise RuntimeError("RELAYX_DELIVERY_RECOVERY_INTERVAL_SECONDS is invalid") from None
    if (
        not math.isfinite(interval)
        or interval < MIN_DELIVERY_RECOVERY_INTERVAL_SECONDS
        or interval > MAX_DELIVERY_RECOVERY_INTERVAL_SECONDS
    ):
        raise RuntimeError(
            "RELAYX_DELIVERY_RECOVERY_INTERVAL_SECONDS must be between 10 and 3600"
        )
    return interval


def parse_trusted_proxy_cidrs() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    raw = os.getenv("RELAYX_TRUSTED_PROXY_CIDRS", "")
    networks = []
    try:
        for value in raw.split(","):
            value = value.strip()
            if value:
                networks.append(ipaddress.ip_network(value, strict=False))
    except ValueError:
        raise RuntimeError("RELAYX_TRUSTED_PROXY_CIDRS must contain valid CIDR ranges") from None
    if any(
        network.prefixlen < (16 if network.version == 4 else 48)
        for network in networks
    ):
        raise RuntimeError(
            "RELAYX_TRUSTED_PROXY_CIDRS ranges must be IPv4 /16 or narrower or IPv6 /48 or narrower"
        )
    if RELAYX_REQUIRE_HTTPS == "true":
        if ipaddress.ip_network("127.0.0.1/32") not in networks:
            raise RuntimeError(
                "RELAYX_TRUSTED_PROXY_CIDRS must include loopback for the deployment smoke test"
            )
        if not any(not network.is_loopback for network in networks):
            raise RuntimeError(
                "RELAYX_TRUSTED_PROXY_CIDRS must include the HTTPS proxy's non-loopback source range"
            )
    return tuple(networks)


def is_trusted_proxy(request: Request) -> bool:
    if request.client is None:
        return False
    try:
        peer = ipaddress.ip_address(request.client.host)
    except ValueError:
        return False
    return any(peer in network for network in TRUSTED_PROXY_NETWORKS)


def rate_limit_client_ip(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    if not is_trusted_proxy(request):
        return peer
    forwarded_for = request.headers.get("X-Forwarded-For", "")
    candidate = forwarded_for.rsplit(",", 1)[-1].strip()
    try:
        return str(ipaddress.ip_address(candidate)) if candidate else peer
    except ValueError:
        return peer


async def recover_pending_deliveries_once() -> None:
    try:
        response = await downstream(
            "GET",
            f"{DELIVERY_SERVICE_URL}/internal/deliveries/recovery-tenants",
            headers=create_delivery_recovery_headers(),
        )
        tenant_ids = downstream_json(response)
    except HTTPException as error:
        logger.warning("Delivery recovery inventory failed status=%s", error.status_code)
        return
    if not isinstance(tenant_ids, list) or any(
        not isinstance(tenant_id, str) or not valid_tenant_id(tenant_id)
        for tenant_id in tenant_ids
    ):
        logger.warning("Delivery recovery service returned an invalid tenant inventory")
        return

    for tenant_id in tenant_ids:
        headers = create_internal_headers("gateway", "delivery", tenant_id)
        try:
            response = await downstream(
                "GET",
                f"{DELIVERY_SERVICE_URL}/internal/deliveries/recoverable",
                headers=headers,
            )
            delivery_ids = downstream_json(response)
        except HTTPException as error:
            logger.warning(
                "Delivery recovery poll failed status=%s",
                error.status_code,
            )
            continue
        if not isinstance(delivery_ids, list) or any(
            not isinstance(delivery_id, str) or not delivery_id for delivery_id in delivery_ids
        ):
            logger.warning("Delivery recovery service returned an invalid response")
            continue
        for delivery_id in delivery_ids:
            try:
                await downstream(
                    "POST",
                    f"{DELIVERY_SERVICE_URL}/internal/deliveries/{delivery_id}/process",
                    headers=create_internal_headers("gateway", "delivery", tenant_id),
                )
            except HTTPException as error:
                logger.warning(
                    "Delivery recovery scheduling failed status=%s",
                    error.status_code,
                )

        await synchronize_delivery_statuses(tenant_id)


async def synchronize_delivery_statuses(tenant_id: str) -> None:
    delivery_headers = create_internal_headers("gateway", "delivery", tenant_id)
    try:
        response = await downstream(
            "GET",
            f"{DELIVERY_SERVICE_URL}/internal/delivery-status-outbox",
            headers=delivery_headers,
        )
        operations = downstream_json(response)
    except HTTPException as error:
        logger.warning("Delivery status outbox poll failed status=%s", error.status_code)
        return
    if not isinstance(operations, list):
        logger.warning("Delivery status outbox returned an invalid response")
        return

    for operation in operations:
        if (
            not isinstance(operation, dict)
            or type(operation.get("id")) is not int
            or not isinstance(operation.get("event_id"), str)
            or not operation["event_id"]
            or operation.get("status") not in {"succeeded", "failed"}
        ):
            logger.warning("Delivery status outbox returned an invalid operation")
            continue
        outbox_id = operation["id"]
        event_id = operation["event_id"]
        try:
            await downstream(
                "PATCH",
                f"{EVENT_SERVICE_URL}/events/{event_id}/status",
                json={"status": operation["status"]},
                headers=create_internal_headers("gateway", "event", tenant_id),
            )
        except HTTPException as error:
            logger.warning(
                "Event status synchronization failed status=%s",
                error.status_code,
            )
            try:
                await downstream(
                    "POST",
                    f"{DELIVERY_SERVICE_URL}/internal/delivery-status-outbox/{outbox_id}/defer",
                    headers=create_internal_headers("gateway", "delivery", tenant_id),
                )
            except HTTPException as defer_error:
                logger.warning(
                    "Delivery status synchronization retry scheduling failed status=%s",
                    defer_error.status_code,
                )
            continue
        try:
            await downstream(
                "POST",
                f"{DELIVERY_SERVICE_URL}/internal/delivery-status-outbox/{outbox_id}/complete",
                headers=create_internal_headers("gateway", "delivery", tenant_id),
            )
        except HTTPException as error:
            logger.warning(
                "Delivery status synchronization completion failed status=%s",
                error.status_code,
            )


async def recover_pending_deliveries() -> None:
    while True:
        await asyncio.sleep(DELIVERY_RECOVERY_INTERVAL_SECONDS)
        await recover_pending_deliveries_once()


async def get_redis() -> Redis:
    return Redis.from_url(REDIS_URL, decode_responses=True, socket_connect_timeout=1)


def public_event(event: dict) -> dict:
    result = {
        key: value
        for key, value in event.items()
        if key not in {"tenant_id", "idempotency_key"}
    }
    if isinstance(result.get("destination_url"), str):
        result["destination_url"] = redact_destination_url(result["destination_url"])
    return result


def public_delivery(delivery: dict) -> dict:
    result = {
        key: value
        for key, value in delivery.items()
        if key not in {"tenant_id", "response_body", "response_headers"}
    }
    if isinstance(result.get("destination_url"), str):
        result["destination_url"] = redact_destination_url(result["destination_url"])
    attempts = result.get("attempts")
    if isinstance(attempts, list):
        result["attempts"] = [
            {
                key: value
                for key, value in attempt.items()
                if key.lower() not in {"response_body", "response_headers", "headers", "authorization"}
            }
            for attempt in attempts
        ]
    return result


async def downstream(method: str, url: str, **kwargs) -> httpx.Response:
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            response = await client.request(method, url, **kwargs)
            response.raise_for_status()
            return response
    except httpx.HTTPStatusError as error:
        raise HTTPException(
            status_code=error.response.status_code,
            detail="Downstream request failed",
        ) from error
    except httpx.HTTPError as error:
        logger.warning("A downstream service request failed: %s", type(error).__name__)
        raise HTTPException(status_code=502, detail="A downstream service is unavailable") from error


def downstream_json(response: httpx.Response):
    try:
        return response.json()
    except ValueError as error:
        logger.warning("A downstream service returned invalid JSON")
        raise HTTPException(status_code=502, detail="A downstream service returned an invalid response") from error


@app.middleware("http")
async def rate_limit(request: Request, call_next):
    if request.url.path == "/health":
        return await call_next(request)
    client_ip = rate_limit_client_ip(request)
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


@app.middleware("http")
async def require_https(request: Request, call_next):
    is_health_check = request.url.path == "/health"
    forwarded_proto = request.headers.get("X-Forwarded-Proto", "").strip().lower()
    trusted_proxy = is_trusted_proxy(request)
    is_https = request.url.scheme.lower() == "https" or (
        trusted_proxy and forwarded_proto == "https"
    )
    if RELAYX_REQUIRE_HTTPS == "true" and not is_health_check and not is_https:
        return JSONResponse(status_code=426, content={"detail": "HTTPS is required"})
    response = await call_next(request)
    if is_https:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


@app.get("/health")
async def health() -> dict[str, str]:
    return {"service": "api-gateway", "status": "ok"}


@app.post("/api/events")
async def create_event(request: Request, response: Response, tenant_id: str = Depends(require_api_key)):
    try:
        body = await request.json()
    except ValueError as error:
        raise HTTPException(status_code=400, detail="Invalid JSON request body") from error
    idempotency_key = request.headers.get("Idempotency-Key")
    headers = create_internal_headers("gateway", "event", tenant_id)
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    result = await downstream("POST", f"{EVENT_SERVICE_URL}/events", json=body, headers=headers)
    event = downstream_json(result)
    if event.get("tenant_id") != tenant_id:
        raise HTTPException(status_code=502, detail="Event service returned an invalid response")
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
            headers=create_internal_headers("gateway", "delivery", tenant_id),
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
            await redis.setex(event_cache_key(tenant_id, event["event_id"]), 300, json.dumps(event))
        finally:
            await redis.aclose()
    except (RedisError, OSError):
        logger.warning("Redis event cache unavailable")
    return public_event(event)


@app.get("/api/events")
async def list_events(request: Request, tenant_id: str = Depends(require_api_key)):
    events = downstream_json(
        await downstream(
            "GET",
            f"{EVENT_SERVICE_URL}/events",
            params=request.query_params,
            headers=create_internal_headers("gateway", "event", tenant_id),
        )
    )
    return [public_event(event) for event in events]


@app.get("/api/events/{event_id}")
async def get_event(event_id: str, tenant_id: str = Depends(require_api_key)):
    cached = None
    try:
        redis = await get_redis()
        try:
            cache_key = event_cache_key(tenant_id, event_id)
            cached = await redis.get(cache_key)
            if cached:
                cached_event = json.loads(cached)
                if cached_event.get("tenant_id") == tenant_id:
                    return public_event(cached_event)
                await redis.delete(cache_key)
                cached = None
        finally:
            await redis.aclose()
    except (RedisError, OSError, json.JSONDecodeError):
        logger.warning("Redis event cache unavailable")
    event = downstream_json(
        await downstream(
            "GET",
            f"{EVENT_SERVICE_URL}/events/{event_id}",
            headers=create_internal_headers("gateway", "event", tenant_id),
        )
    )
    if event.get("tenant_id") != tenant_id:
        raise HTTPException(status_code=502, detail="Event service returned an invalid response")
    try:
        redis = await get_redis()
        try:
            await redis.setex(event_cache_key(tenant_id, event_id), 300, json.dumps(event))
        finally:
            await redis.aclose()
    except (RedisError, OSError):
        logger.warning("Redis event cache unavailable")
    return public_event(event)


@app.get("/api/events/{event_id}/deliveries")
async def get_deliveries(event_id: str, tenant_id: str = Depends(require_api_key)):
    delivery = downstream_json(
        await downstream(
            "GET",
            f"{DELIVERY_SERVICE_URL}/deliveries/{event_id}",
            headers=create_internal_headers("gateway", "delivery", tenant_id),
        )
    )
    return public_delivery(delivery)


@app.post("/api/events/{event_id}/retry")
async def retry_delivery(event_id: str, tenant_id: str = Depends(require_api_key)):
    return downstream_json(
        await downstream(
            "POST",
            f"{DELIVERY_SERVICE_URL}/deliveries/{event_id}/retry",
            headers=create_internal_headers("gateway", "delivery", tenant_id),
        )
    )


@app.get("/api/analytics/{report}")
async def analytics_report(report: str, tenant_id: str = Depends(require_api_key)):
    if report not in {"overview", "deliveries", "events"}:
        raise HTTPException(status_code=404, detail="Analytics report not found")
    return downstream_json(
        await downstream(
            "GET",
            f"{ANALYTICS_SERVICE_URL}/analytics/{report}",
            headers=create_internal_headers("gateway", "analytics", tenant_id),
        )
    )
