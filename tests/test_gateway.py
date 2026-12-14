import asyncio
import ipaddress
import os
from pathlib import Path
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from conftest import internal_headers
from services.api_gateway.app import main as gateway_main
from services.delivery_service.app import main as delivery_main
from services.common.auth import (
    decode_tenant_context,
    parse_api_keys,
    validate_delivery_recovery_token,
)


class FakeRedis:
    def __init__(self, cache=None):
        self.cache = cache if cache is not None else {}

    async def incr(self, _key):
        return 1

    async def expire(self, _key, _seconds):
        return True

    async def setex(self, key, _seconds, value):
        self.cache[key] = value
        return True

    async def get(self, key):
        return self.cache.get(key)

    async def delete(self, *keys):
        for key in keys:
            self.cache.pop(key, None)
        return len(keys)

    async def aclose(self):
        return None


def test_gateway_routes_event_and_enqueues_delivery(monkeypatch):
    calls = []

    async def fake_downstream(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if url.endswith("/events"):
            return httpx.Response(
                201,
                json={
                    "event_id": "event-123",
                    "tenant_id": "tenant-a",
                    "event_type": "order.created",
                    "payload": {"order_id": "42"},
                    "destination_url": "https://example.com/hook?api_key=destination-secret&region=west",
                    "idempotency_key": "private-idempotency-key",
                },
            )
        return httpx.Response(202, json={"event_id": "event-123"})

    async def fake_redis():
        return FakeRedis()

    monkeypatch.setattr(gateway_main, "downstream", fake_downstream)
    monkeypatch.setattr(gateway_main, "get_redis", fake_redis)
    with TestClient(gateway_main.app) as client:
        result = client.post(
            "/api/events",
            headers={
                "Idempotency-Key": "customer-request-1",
                "X-API-Key": "tenant-a-api-key-123456",
                "X-RelayX-Tenant-ID": "tenant-b",
            },
            json={
                "event_type": "order.created",
                "payload": {"order_id": "42"},
                "destination_url": "https://example.com/hook?api_key=destination-secret&region=west",
            },
        )

    assert result.status_code == 201
    assert [call[1].rsplit("/", 1)[-1] for call in calls] == ["events", "deliveries"]
    first_headers = calls[0][2]["headers"]
    assert first_headers["X-RelayX-Service-Key"] == os.getenv("RELAYX_KEY_EVENT_GATEWAY")
    assert decode_tenant_context(first_headers["X-RelayX-Tenant-Context"]) == "tenant-a"
    assert "X-RelayX-Tenant-ID" not in first_headers
    assert calls[0][2]["headers"]["Idempotency-Key"] == "customer-request-1"
    assert decode_tenant_context(calls[1][2]["headers"]["X-RelayX-Tenant-Context"]) == "tenant-a"
    assert calls[1][2]["json"]["destination_url"].endswith("?api_key=destination-secret&region=west")
    assert result.json()["destination_url"].endswith("?api_key=%5BREDACTED%5D&region=west")
    assert "private-idempotency-key" not in result.text
    assert "tenant-a-api-key-123456" not in result.text
    assert "internal-service-key-123456" not in result.text


def test_tenant_scoped_event_cache_does_not_serve_another_tenant(monkeypatch):
    cache = {}
    redis = FakeRedis(cache)
    calls = []

    async def fake_redis():
        return redis

    async def fake_downstream(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if url.endswith("/events"):
            return httpx.Response(
                201,
                json={
                    "event_id": "cached-event",
                    "tenant_id": "tenant-a",
                    "event_type": "order.created",
                    "payload": {},
                    "destination_url": "https://example.com/hook",
                    "idempotency_key": None,
                    "status": "pending",
                    "created_at": "2025-01-01T00:00:00",
                    "updated_at": "2025-01-01T00:00:00",
                },
            )
        if method == "POST":
            return httpx.Response(202, json={})
        raise HTTPException(status_code=404, detail="Event not found")

    monkeypatch.setattr(gateway_main, "downstream", fake_downstream)
    monkeypatch.setattr(gateway_main, "get_redis", fake_redis)
    with TestClient(gateway_main.app) as client:
        created = client.post(
            "/api/events",
            headers={"X-API-Key": "tenant-a-api-key-123456"},
            json={
                "event_type": "order.created",
                "payload": {},
                "destination_url": "https://example.com/hook",
            },
        )
        denied = client.get(
            "/api/events/cached-event",
            headers={"X-API-Key": "tenant-b-api-key-123456"},
        )

    assert created.status_code == 201
    assert gateway_main.event_cache_key("tenant-a", "cached-event") in cache
    assert denied.status_code == 404
    assert decode_tenant_context(calls[-1][2]["headers"]["X-RelayX-Tenant-Context"]) == "tenant-b"


def test_event_cache_tenant_mismatch_is_discarded(monkeypatch):
    cache_key = gateway_main.event_cache_key("tenant-a", "tampered")
    redis = FakeRedis({cache_key: '{"event_id":"tampered","tenant_id":"tenant-b"}'})

    async def fake_redis():
        return redis

    async def fake_downstream(_method, _url, **_kwargs):
        raise HTTPException(status_code=404, detail="Event not found")

    monkeypatch.setattr(gateway_main, "downstream", fake_downstream)
    monkeypatch.setattr(gateway_main, "get_redis", fake_redis)
    with TestClient(gateway_main.app) as client:
        result = client.get("/api/events/tampered", headers={"X-API-Key": "tenant-a-api-key-123456"})

    assert result.status_code == 404
    assert cache_key not in redis.cache


def test_gateway_requires_valid_api_key():
    with TestClient(gateway_main.app) as client:
        missing = client.post(
            "/api/events",
            json={
                "event_type": "test",
                "payload": {},
                "destination_url": "https://example.com/hook",
            },
        )
        invalid = client.get(
            "/api/events",
            headers={"X-API-Key": "definitely-not-a-valid-key"},
        )
        missing_analytics = client.get("/api/analytics/overview")
        invalid_analytics = client.get(
            "/api/analytics/overview",
            headers={"X-API-Key": "definitely-not-a-valid-key"},
        )

    assert missing.status_code == 401
    assert invalid.status_code == 401
    assert missing_analytics.status_code == 401
    assert invalid_analytics.status_code == 401


def test_reserved_quarantine_tenants_cannot_be_configured(monkeypatch):
    for tenant in ("legacy", "__relayx_unassigned__"):
        monkeypatch.setenv("RELAYX_API_KEYS", f'{{"{tenant}":"valid-api-key-at-least-16"}}')
        with pytest.raises(RuntimeError, match="invalid tenant ID"):
            gateway_main.parse_api_keys()


def test_downstream_errors_do_not_forward_internal_details(monkeypatch):
    class ErrorClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def request(self, *_args, **_kwargs):
            return httpx.Response(
                500,
                json={"detail": "Authorization: internal-service-key-123456"},
                request=httpx.Request("GET", "http://service.internal"),
            )

    monkeypatch.setattr(gateway_main.httpx, "AsyncClient", lambda **_kwargs: ErrorClient())
    with pytest.raises(HTTPException) as error:
        asyncio.run(gateway_main.downstream("GET", "http://service.internal"))

    assert error.value.status_code == 500
    assert error.value.detail == "Downstream request failed"


def test_invalid_downstream_json_does_not_expose_response_content():
    response = httpx.Response(200, text="internal-service-key-123456")

    with pytest.raises(HTTPException) as error:
        gateway_main.downstream_json(response)

    assert error.value.status_code == 502
    assert "internal-service-key-123456" not in str(error.value.detail)


def test_production_requires_forwarded_https_and_sets_hsts(monkeypatch):
    async def fake_downstream(_method, _url, **_kwargs):
        return httpx.Response(200, json={"event_count": 0})

    async def fake_redis():
        return FakeRedis()

    monkeypatch.setattr(gateway_main, "RELAYX_REQUIRE_HTTPS", "true")
    monkeypatch.setenv(
        "RELAYX_TRUSTED_PROXY_CIDRS",
        "127.0.0.1/32,192.0.2.0/24",
    )
    monkeypatch.setattr(gateway_main, "downstream", fake_downstream)
    monkeypatch.setattr(gateway_main, "get_redis", fake_redis)
    with TestClient(gateway_main.app, client=("127.0.0.1", 12345)) as client:
        rejected = client.get(
            "/api/analytics/overview",
            headers={"X-API-Key": "tenant-a-api-key-123456"},
        )
        health = client.get("/health")
        allowed = client.get(
            "/api/analytics/overview",
            headers={
                "X-API-Key": "tenant-a-api-key-123456",
                "X-Forwarded-Proto": "https",
            },
        )

    assert rejected.status_code == 426
    assert health.status_code == 200
    assert allowed.status_code == 200
    assert allowed.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"

    with TestClient(gateway_main.app, client=("198.51.100.10", 12345)) as untrusted_client:
        spoofed = untrusted_client.get(
            "/api/analytics/overview",
            headers={
                "X-API-Key": "tenant-a-api-key-123456",
                "X-Forwarded-Proto": "https",
            },
        )

    assert spoofed.status_code == 426


def test_https_mode_requires_a_non_loopback_trusted_proxy_range(monkeypatch):
    monkeypatch.setattr(gateway_main, "RELAYX_REQUIRE_HTTPS", "true")
    monkeypatch.setenv("RELAYX_TRUSTED_PROXY_CIDRS", "127.0.0.1/32,::1/128")

    with pytest.raises(RuntimeError, match="non-loopback"):
        with TestClient(gateway_main.app):
            pass


@pytest.mark.parametrize("cidr", ["10.0.0.0/8", "192.0.0.0/15", "2001:db8::/47"])
def test_https_mode_rejects_overly_broad_trusted_proxy_ranges(monkeypatch, cidr):
    monkeypatch.setattr(gateway_main, "RELAYX_REQUIRE_HTTPS", "true")
    monkeypatch.setenv(
        "RELAYX_TRUSTED_PROXY_CIDRS",
        f"127.0.0.1/32,{cidr}",
    )

    with pytest.raises(RuntimeError, match="ranges must be"):
        with TestClient(gateway_main.app):
            pass


@pytest.mark.parametrize("interval", ["9", "3601", "nan", "inf", "not-a-number"])
def test_recovery_interval_rejects_invalid_values(monkeypatch, interval):
    monkeypatch.setenv("RELAYX_DELIVERY_RECOVERY_INTERVAL_SECONDS", interval)

    with pytest.raises(RuntimeError):
        gateway_main.parse_delivery_recovery_interval()


def test_recovery_interval_accepts_bounded_value(monkeypatch):
    monkeypatch.setenv("RELAYX_DELIVERY_RECOVERY_INTERVAL_SECONDS", "60")

    assert gateway_main.parse_delivery_recovery_interval() == 60


def test_gateway_server_does_not_trust_forwarded_headers_before_application_checks():
    dockerfile = (
        Path(__file__).parents[1]
        / "services"
        / "api_gateway"
        / "Dockerfile"
    ).read_text(encoding="utf-8")

    assert "--no-proxy-headers" in dockerfile


def test_rate_limit_uses_forwarded_client_ip_only_from_trusted_proxy(monkeypatch):
    monkeypatch.setattr(
        gateway_main,
        "TRUSTED_PROXY_NETWORKS",
        (ipaddress.ip_network("192.0.2.0/24"),),
    )
    trusted_request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(b"x-forwarded-for", b"198.51.100.1, 203.0.113.2")],
            "client": ("192.0.2.10", 12345),
            "server": ("gateway", 8000),
            "scheme": "http",
            "query_string": b"",
            "http_version": "1.1",
        }
    )
    untrusted_request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(b"x-forwarded-for", b"198.51.100.1")],
            "client": ("203.0.113.20", 12345),
            "server": ("gateway", 8000),
            "scheme": "http",
            "query_string": b"",
            "http_version": "1.1",
        }
    )

    assert gateway_main.rate_limit_client_ip(trusted_request) == "203.0.113.2"
    assert gateway_main.rate_limit_client_ip(untrusted_request) == "203.0.113.20"


def test_gateway_recovery_poller_uses_fresh_tenant_contexts(monkeypatch):
    requests = []

    async def fake_downstream(method, url, **kwargs):
        requests.append((method, url, kwargs["headers"]))
        if url.endswith("/recovery-tenants"):
            return httpx.Response(200, json=["tenant-a", "tenant-b"])
        if url.endswith("/recoverable"):
            return httpx.Response(200, json=["delivery-123"])
        if url.endswith("/delivery-status-outbox"):
            return httpx.Response(200, json=[])
        return httpx.Response(202, json={"scheduled": True})

    monkeypatch.setattr(gateway_main, "downstream", fake_downstream)

    asyncio.run(gateway_main.recover_pending_deliveries_once())

    assert len(requests) == 7
    assert requests[0][1].endswith("/recovery-tenants")
    validate_delivery_recovery_token(requests[0][2]["X-RelayX-Tenant-Context"])
    tenant_requests = requests[1:]
    assert [
        decode_tenant_context(request[2]["X-RelayX-Tenant-Context"])
        for request in tenant_requests
    ] == ["tenant-a", "tenant-a", "tenant-a", "tenant-b", "tenant-b", "tenant-b"]
    assert tenant_requests[1][1].endswith("/delivery-123/process")
    assert tenant_requests[4][1].endswith("/delivery-123/process")
    assert all(
        request[2]["X-RelayX-Service-Key"]
        == os.getenv("RELAYX_KEY_DELIVERY_GATEWAY")
        for request in tenant_requests
    )


def test_recovery_poller_continues_after_one_delivery_scheduling_failure(monkeypatch):
    requests = []

    async def fake_downstream(method, url, **kwargs):
        requests.append((method, url))
        if url.endswith("/recovery-tenants"):
            return httpx.Response(200, json=["tenant-a"])
        if url.endswith("/recoverable"):
            return httpx.Response(200, json=["delivery-1", "delivery-2"])
        if url.endswith("/delivery-status-outbox"):
            return httpx.Response(200, json=[])
        if url.endswith("/delivery-1/process"):
            raise HTTPException(status_code=503, detail="unavailable")
        return httpx.Response(202, json={"scheduled": True})

    monkeypatch.setattr(gateway_main, "downstream", fake_downstream)

    asyncio.run(gateway_main.recover_pending_deliveries_once())

    assert [request[0] for request in requests] == ["GET", "GET", "POST", "POST", "GET"]
    assert requests[3][1].endswith("/delivery-2/process")


def test_recovery_poller_cancellation_propagates_for_clean_shutdown(monkeypatch):
    async def run():
        sleeping = asyncio.Event()

        async def wait_for_shutdown(_seconds):
            sleeping.set()
            await asyncio.Future()

        monkeypatch.setattr(gateway_main.asyncio, "sleep", wait_for_shutdown)
        task = asyncio.create_task(gateway_main.recover_pending_deliveries())
        await sleeping.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())


def test_removed_api_key_does_not_strand_delivery_or_allow_cross_tenant_processing(
    delivery_client,
    monkeypatch,
):
    with delivery_main.SessionFactory() as db:
        for tenant_id in ("tenant-a", "tenant-b"):
            db.add(
                delivery_main.Delivery(
                    delivery_id=f"delivery-{tenant_id}",
                    event_id=f"event-{tenant_id}",
                    tenant_id=tenant_id,
                    event_type="test",
                    payload={},
                    destination_url="https://receiver.example/hook",
                    status="pending",
                )
            )
        db.commit()

    monkeypatch.setenv("RELAYX_API_KEYS", '{"tenant-b":"tenant-b-rotated-api-key-123456"}')
    assert set(parse_api_keys().values()) == {"tenant-b"}

    tenant_b_headers = internal_headers("delivery", "tenant-b")
    tenant_b_pending = delivery_client.get(
        "/internal/deliveries/recoverable",
        headers=tenant_b_headers,
    )
    unauthorized_inventory = delivery_client.get(
        "/internal/deliveries/recovery-tenants",
        headers=tenant_b_headers,
    )
    cross_tenant_process = delivery_client.post(
        "/internal/deliveries/delivery-tenant-a/process",
        headers=tenant_b_headers,
    )

    assert tenant_b_pending.json() == ["delivery-tenant-b"]
    assert unauthorized_inventory.status_code == 401
    assert cross_tenant_process.json() == {"scheduled": False}

    webhook_calls = []
    event_contexts = []

    async def successful_webhook(_url, _payload, _timeout, idempotency_key=None):
        webhook_calls.append(idempotency_key)
        return httpx.Response(
            200,
            request=httpx.Request("POST", "https://receiver.example/hook"),
        )

    async def no_processing_status_sync(*_args):
        return None

    monkeypatch.setattr(delivery_main, "post_webhook", successful_webhook)
    monkeypatch.setattr(delivery_main, "set_event_status", no_processing_status_sync)

    async def route_internal_request(method, url, **kwargs):
        if url.startswith(gateway_main.EVENT_SERVICE_URL):
            event_contexts.append(
                decode_tenant_context(kwargs["headers"]["X-RelayX-Tenant-Context"])
            )
            return httpx.Response(
                204,
                request=httpx.Request(method, url),
            )
        response = delivery_client.request(
            method,
            urlsplit(url).path,
            headers=kwargs.get("headers"),
            json=kwargs.get("json"),
        )
        return httpx.Response(
            response.status_code,
            content=response.content,
            headers={"content-type": response.headers.get("content-type", "application/json")},
            request=httpx.Request(method, url),
        )

    monkeypatch.setattr(gateway_main, "downstream", route_internal_request)
    asyncio.run(gateway_main.recover_pending_deliveries_once())

    with delivery_main.SessionFactory() as db:
        deliveries = {
            delivery.tenant_id: delivery.status
            for delivery in db.query(delivery_main.Delivery).all()
        }
        outbox_items = db.query(delivery_main.DeliveryStatusOutbox).all()

    assert deliveries == {"tenant-a": "succeeded", "tenant-b": "succeeded"}
    assert set(webhook_calls) == {"event-tenant-a", "event-tenant-b"}
    assert set(event_contexts) == {"tenant-a", "tenant-b"}
    assert len(outbox_items) == 2
    assert all(item.completed_at is not None for item in outbox_items)


def test_empty_recovery_tenant_inventory_is_safe(monkeypatch):
    requests = []

    async def empty_inventory(method, url, **_kwargs):
        requests.append((method, url))
        return httpx.Response(200, json=[])

    monkeypatch.setattr(gateway_main, "downstream", empty_inventory)

    asyncio.run(gateway_main.recover_pending_deliveries_once())

    assert len(requests) == 1
    assert requests[0][1].endswith("/internal/deliveries/recovery-tenants")


def test_status_outbox_retries_failures_and_preserves_tenant_context(
    delivery_client,
    event_client,
    monkeypatch,
):
    event_ids = {}
    for event_type in ("first", "second"):
        response = event_client.post(
            "/events",
            headers=internal_headers("event", "tenant-a"),
            json={
                "event_type": event_type,
                "payload": {},
                "destination_url": "https://receiver.example/hook",
            },
        )
        assert response.status_code == 201
        event_ids[event_type] = response.json()["event_id"]

    with delivery_main.SessionFactory() as db:
        for index, event_type in enumerate(("first", "second"), start=1):
            db.add(
                delivery_main.Delivery(
                    delivery_id=f"delivery-outbox-{index}",
                    event_id=event_ids[event_type],
                    tenant_id="tenant-a",
                    event_type=event_type,
                    payload={},
                    destination_url="https://receiver.example/hook",
                    status="pending",
                )
            )
        db.commit()

    async def successful_webhook(_url, _payload, _timeout, idempotency_key=None):
        return httpx.Response(
            200,
            request=httpx.Request("POST", "https://receiver.example/hook"),
        )

    async def no_processing_status_sync(*_args):
        return None

    monkeypatch.setattr(delivery_main, "post_webhook", successful_webhook)
    monkeypatch.setattr(delivery_main, "set_event_status", no_processing_status_sync)
    for index in range(1, 3):
        asyncio.run(
            delivery_main.process_delivery(
                f"delivery-outbox-{index}",
                delivery_main.InternalContext("gateway", "tenant-a", ""),
            )
        )

    with delivery_main.SessionFactory() as db:
        outbox = db.query(delivery_main.DeliveryStatusOutbox).order_by(
            delivery_main.DeliveryStatusOutbox.id
        ).all()
        outbox_ids = {item.event_id: item.id for item in outbox}
        assert len(outbox) == 2
        assert all(item.completed_at is None for item in outbox)

    other_tenant_headers = internal_headers("delivery", "tenant-b")
    assert delivery_client.get(
        "/internal/delivery-status-outbox",
        headers=other_tenant_headers,
    ).json() == []
    assert delivery_client.post(
        f"/internal/delivery-status-outbox/{outbox_ids[event_ids['first']]}/complete",
        headers=other_tenant_headers,
    ).json() == {"completed": False}

    first_event_failure = {event_ids["first"]}
    event_calls = []
    event_contexts = []

    async def route_status_sync(method, url, **kwargs):
        if url.startswith(gateway_main.EVENT_SERVICE_URL):
            event_id = urlsplit(url).path.split("/")[-2]
            event_calls.append(event_id)
            event_contexts.append(
                decode_tenant_context(kwargs["headers"]["X-RelayX-Tenant-Context"])
            )
            if event_id in first_event_failure:
                first_event_failure.remove(event_id)
                raise HTTPException(status_code=503, detail="unavailable")
            response = event_client.request(
                method,
                urlsplit(url).path,
                headers=kwargs.get("headers"),
                json=kwargs.get("json"),
            )
        else:
            response = delivery_client.request(
                method,
                urlsplit(url).path,
                headers=kwargs.get("headers"),
                json=kwargs.get("json"),
            )
        result = httpx.Response(
            response.status_code,
            content=response.content,
            headers={"content-type": response.headers.get("content-type", "application/json")},
            request=httpx.Request(method, url),
        )
        try:
            result.raise_for_status()
        except httpx.HTTPStatusError as error:
            raise HTTPException(
                status_code=error.response.status_code,
                detail="Downstream request failed",
            ) from error
        return result

    monkeypatch.setattr(gateway_main, "downstream", route_status_sync)
    asyncio.run(gateway_main.synchronize_delivery_statuses("tenant-a"))

    with delivery_main.SessionFactory() as db:
        first_outbox = db.get(
            delivery_main.DeliveryStatusOutbox,
            outbox_ids[event_ids["first"]],
        )
        second_outbox = db.get(
            delivery_main.DeliveryStatusOutbox,
            outbox_ids[event_ids["second"]],
        )
        assert first_outbox.retry_count == 1
        assert first_outbox.next_attempt_at > datetime.now(timezone.utc).replace(tzinfo=None)
        assert first_outbox.completed_at is None
        assert second_outbox.completed_at is not None
    first_event = event_client.get(
        f"/events/{event_ids['first']}",
        headers=internal_headers("event", "tenant-a"),
    ).json()
    second_event = event_client.get(
        f"/events/{event_ids['second']}",
        headers=internal_headers("event", "tenant-a"),
    ).json()

    assert first_event["status"] == "pending"
    assert second_event["status"] == "succeeded"
    with delivery_main.SessionFactory() as db:
        first_outbox = db.get(
            delivery_main.DeliveryStatusOutbox,
            outbox_ids[event_ids["first"]],
        )
        second_outbox = db.get(
            delivery_main.DeliveryStatusOutbox,
            outbox_ids[event_ids["second"]],
        )
        first_outbox.next_attempt_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()

    asyncio.run(gateway_main.synchronize_delivery_statuses("tenant-a"))
    asyncio.run(gateway_main.synchronize_delivery_statuses("tenant-a"))

    first_event = event_client.get(
        f"/events/{event_ids['first']}",
        headers=internal_headers("event", "tenant-a"),
    ).json()
    assert first_event["status"] == "succeeded"
    assert event_calls.count(event_ids["first"]) == 2
    assert event_calls.count(event_ids["second"]) == 1
    assert event_contexts == ["tenant-a", "tenant-a", "tenant-a"]
    with delivery_main.SessionFactory() as db:
        assert db.query(delivery_main.DeliveryStatusOutbox).count() == 2
        assert all(
            item.completed_at is not None
            for item in db.query(delivery_main.DeliveryStatusOutbox).all()
        )
