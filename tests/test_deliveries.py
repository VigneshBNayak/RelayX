import asyncio
import concurrent.futures
import ipaddress
import socket
import threading
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from conftest import internal_headers
from services.delivery_service.app import main as delivery_main
from services.delivery_service.app import webhook


def seed_delivery(event_id, tenant_id, state, updated_at):
    with delivery_main.SessionFactory() as db:
        db.add(
            delivery_main.Delivery(
                delivery_id=f"delivery-{event_id}",
                event_id=event_id,
                tenant_id=tenant_id,
                event_type="test",
                payload={},
                destination_url="https://receiver.example/hook",
                status=state,
                updated_at=updated_at,
            )
        )
        db.commit()


def mock_delivery_http(monkeypatch, fail_first_four=False):
    calls = {"posts": 0, "idempotency_keys": []}
    real_client = httpx.AsyncClient

    def handler(request):
        if request.method == "PATCH":
            return httpx.Response(200, json={"status": "ok"})
        calls["posts"] += 1
        if fail_first_four and calls["posts"] <= 4:
            return httpx.Response(503, text="temporary failure")
        return httpx.Response(200, text="accepted")

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        delivery_main.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=transport, **kwargs),
    )

    async def accept_destination(_url):
        return None

    monkeypatch.setattr(delivery_main, "validate_destination", accept_destination)

    async def fake_post_webhook(url, payload, timeout, idempotency_key=None):
        calls["idempotency_keys"].append(idempotency_key)
        calls["posts"] += 1
        if fail_first_four and calls["posts"] <= 4:
            return httpx.Response(503, text="temporary failure", request=httpx.Request("POST", url))
        return httpx.Response(200, text="accepted", request=httpx.Request("POST", url))

    monkeypatch.setattr(delivery_main, "post_webhook", fake_post_webhook)

    async def owned_event(_event_id, _tenant_id):
        return None

    monkeypatch.setattr(delivery_main, "verify_event_ownership", owned_event)
    return calls


def test_webhook_delivery_success_and_failure_retry(delivery_client, monkeypatch):
    calls = mock_delivery_http(monkeypatch, fail_first_four=True)
    payload = {
        "event_id": "event-1",
        "event_type": "order.created",
        "payload": {"order_id": "order-42"},
        "destination_url": "https://receiver.example/hook",
    }

    tenant_headers = internal_headers("delivery", "tenant-a")
    queued = delivery_client.post("/deliveries", json=payload, headers=tenant_headers)
    assert queued.status_code == 202
    failed = delivery_client.get("/deliveries/event-1", headers=tenant_headers).json()
    assert failed["status"] == "failed"
    assert failed["attempt_count"] == 4
    assert calls["posts"] == 4

    pending_sync = delivery_client.get(
        "/internal/delivery-status-outbox",
        headers=tenant_headers,
    ).json()
    assert len(pending_sync) == 1
    assert pending_sync[0]["status"] == "failed"
    completed_sync = delivery_client.post(
        f"/internal/delivery-status-outbox/{pending_sync[0]['id']}/complete",
        headers=tenant_headers,
    )
    assert completed_sync.json() == {"completed": True}

    retried = delivery_client.post("/deliveries/event-1/retry", headers=tenant_headers)
    assert retried.status_code == 202
    succeeded = delivery_client.get("/deliveries/event-1", headers=tenant_headers).json()
    assert succeeded["status"] == "succeeded"
    assert succeeded["attempt_count"] == 5
    assert len(succeeded["attempts"]) == 5
    assert calls["idempotency_keys"] == ["event-1"] * 5


def test_production_rejects_private_webhook_destinations(delivery_client, monkeypatch):
    monkeypatch.setenv("RELAYX_ENV", "production")
    response = delivery_client.post(
        "/deliveries",
        json={
            "event_id": "event-private",
            "event_type": "test",
            "payload": {},
            "destination_url": "http://127.0.0.1/hook",
        },
        headers=internal_headers("delivery", "tenant-a"),
    )

    assert response.status_code == 422


def test_non_public_ip_destinations_are_rejected(delivery_client):
    headers = internal_headers("delivery", "tenant-a")
    addresses = [
        "http://localhost/hook",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://127.0.0.1/hook",
        "http://10.1.2.3/hook",
        "http://169.254.169.254/latest/meta-data/",
        "http://224.0.0.1/hook",
        "http://240.0.0.1/hook",
        "http://[::1]/hook",
        "http://[fc00::1]/hook",
        "http://[fd00:ec2::254]/latest/meta-data/",
        "http://[fe80::1]/hook",
        "http://[ff02::1]/hook",
    ]
    for index, destination in enumerate(addresses):
        response = delivery_client.post(
            "/deliveries",
            json={
                "event_id": f"blocked-{index}",
                "event_type": "test",
                "payload": {},
                "destination_url": destination,
            },
            headers=headers,
        )
        assert response.status_code == 422, destination


def test_dns_resolution_to_private_address_is_rejected(monkeypatch):
    async def private_resolver(_host, _port, **_kwargs):
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                ("10.0.0.7", 443),
            )
        ]

    with pytest.raises(webhook.UnsafeDestination):
        asyncio.run(webhook.resolve_public_addresses("public.example", 443, private_resolver))


class FakeReader:
    def __init__(self, response):
        self.response = response
        self.reads = 0

    async def read(self, _size):
        self.reads += 1
        if self.reads == 1:
            return self.response
        return b""


class FakeWriter:
    def __init__(self):
        self.data = bytearray()

    def write(self, data):
        self.data.extend(data)

    async def drain(self):
        return None

    def close(self):
        return None

    async def wait_closed(self):
        return None


def public_resolver(address="93.184.216.34"):
    async def resolve(_host, port, **_kwargs):
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                (address, port),
            )
        ]

    return resolve


def test_public_destination_connection_is_pinned_and_keeps_tls_hostname():
    connections = []

    async def connector(address, port, use_tls, server_hostname, _timeout):
        connections.append((address, port, use_tls, server_hostname))
        return FakeReader(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"), FakeWriter()

    async def run():
        transport = webhook.PinnedWebhookTransport(
            timeout=1,
            resolver=public_resolver(),
            connector=connector,
        )
        async with httpx.AsyncClient(transport=transport) as client:
            response = await client.post("https://hooks.example/path", json={"test": True})
        return response

    response = asyncio.run(run())
    assert response.status_code == 200
    assert connections == [("93.184.216.34", 443, True, "hooks.example")]


def test_post_webhook_sends_event_id_as_idempotency_key(monkeypatch):
    writers = []

    async def resolve_public_address(_host, _port, _resolver=None):
        return [ipaddress.ip_address("93.184.216.34")]

    async def connector(_address, _port, _use_tls, _server_hostname, _timeout):
        writer = FakeWriter()
        writers.append(writer)
        return FakeReader(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"), writer

    monkeypatch.setattr(webhook, "resolve_public_addresses", resolve_public_address)
    monkeypatch.setattr(webhook, "_open_pinned_connection", connector)

    response = asyncio.run(
        webhook.post_webhook(
            "https://hooks.example/path",
            {"id": "event-123"},
            timeout=1,
            idempotency_key="event-123",
        )
    )

    assert response.status_code == 200
    assert b"idempotency-key: event-123" in bytes(writers[0].data).lower()


def test_dns_rebinding_after_validation_is_blocked_before_connect():
    answers = iter(["93.184.216.34", "10.0.0.8"])
    connections = []

    async def changing_resolver(_host, port, **_kwargs):
        address = next(answers)
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                (address, port),
            )
        ]

    async def connector(*args):
        connections.append(args)
        return FakeReader(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"), FakeWriter()

    async def run():
        await webhook.validate_destination(
            "https://hooks.example/path",
            changing_resolver,
        )
        transport = webhook.PinnedWebhookTransport(1, changing_resolver, connector)
        async with httpx.AsyncClient(transport=transport) as client:
            await client.post("https://hooks.example/path")

    with pytest.raises(httpx.ConnectError):
        asyncio.run(run())
    assert connections == []


def test_private_redirect_is_not_followed():
    connections = []

    async def connector(address, port, use_tls, server_hostname, timeout):
        connections.append(address)
        return (
            FakeReader(
                b"HTTP/1.1 302 Found\r\n"
                b"Location: http://169.254.169.254/latest/meta-data/\r\n"
                b"Content-Length: 0\r\n\r\n"
            ),
            FakeWriter(),
        )

    async def run():
        transport = webhook.PinnedWebhookTransport(
            1,
            public_resolver(),
            connector,
        )
        async with httpx.AsyncClient(transport=transport, follow_redirects=False) as client:
            response = await client.post("https://hooks.example/path")
            response.raise_for_status()

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(run())
    assert connections == ["93.184.216.34"]


def test_each_retry_resolves_and_revalidates_destination(delivery_client, monkeypatch):
    resolve_count = {"count": 0}
    connector_count = {"count": 0}

    async def changing_resolver(_host, port, **_kwargs):
        resolve_count["count"] += 1
        address = "10.0.0.9" if resolve_count["count"] >= 3 else "93.184.216.34"
        return [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                (address, port),
            )
        ]

    async def connector(*_args):
        connector_count["count"] += 1
        return (
            FakeReader(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n"),
            FakeWriter(),
        )

    async def no_status_sync(*_args):
        return None

    async def owned_event(_event_id, _tenant_id):
        return None

    original_resolver = webhook.resolve_public_addresses

    async def patched_resolver(host, port, resolver=None):
        return await original_resolver(host, port, resolver or changing_resolver)

    monkeypatch.setattr(delivery_main, "verify_event_ownership", owned_event)
    monkeypatch.setattr(webhook, "resolve_public_addresses", patched_resolver)
    monkeypatch.setattr(webhook, "_open_pinned_connection", connector)
    monkeypatch.setattr(delivery_main, "set_event_status", no_status_sync)
    response = delivery_client.post(
        "/deliveries",
        json={
            "event_id": "rebinding-retry-event",
            "event_type": "test",
            "payload": {},
            "destination_url": "https://hooks.example/path",
        },
        headers=internal_headers("delivery", "tenant-a"),
    )
    result = delivery_client.get(
        "/deliveries/rebinding-retry-event",
        headers=internal_headers("delivery", "tenant-a"),
    ).json()

    assert response.status_code == 202
    assert result["status"] == "failed"
    assert result["attempt_count"] == 4
    assert resolve_count["count"] == 5
    assert connector_count["count"] == 1


def test_cross_tenant_delivery_access_and_retry_are_denied(delivery_client, monkeypatch):
    mock_delivery_http(monkeypatch)
    tenant_a = internal_headers("delivery", "tenant-a")
    tenant_b = internal_headers("delivery", "tenant-b")
    created = delivery_client.post(
        "/deliveries",
        json={
            "event_id": "tenant-a-event",
            "event_type": "private.event",
            "payload": {"secret": "redacted"},
            "destination_url": "https://receiver.example/hook",
        },
        headers=tenant_a,
    )

    denied_read = delivery_client.get(
        "/deliveries/tenant-a-event",
        headers=tenant_b,
    )
    denied_retry = delivery_client.post(
        "/deliveries/tenant-a-event/retry",
        headers=tenant_b,
    )

    assert created.status_code == 202
    assert denied_read.status_code == 404
    assert denied_retry.status_code == 404


def test_delivery_history_redacts_destination_and_omits_response_body(delivery_client, monkeypatch):
    mock_delivery_http(monkeypatch)
    headers = internal_headers("delivery", "tenant-a")
    created = delivery_client.post(
        "/deliveries",
        json={
            "event_id": "safe-history-event",
            "event_type": "test",
            "payload": {},
            "destination_url": "https://receiver.example/hook?token=destination-secret&region=west",
        },
        headers=headers,
    )
    history = delivery_client.get("/deliveries/safe-history-event", headers=headers)

    assert created.status_code == 202
    assert history.status_code == 200
    assert history.json()["destination_url"].endswith("?token=%5BREDACTED%5D&region=west")
    assert "tenant_id" not in history.json()
    assert "response_body" not in history.text
    assert "accepted" not in history.text
    assert "destination-secret" not in history.text


def test_delivery_creation_rejects_event_not_owned_by_tenant(delivery_client, monkeypatch):
    async def event_not_owned(_event_id, _tenant_id):
        raise HTTPException(status_code=404, detail="Event not found")

    monkeypatch.setattr(delivery_main, "verify_event_ownership", event_not_owned)
    async def accept_destination(_url):
        return None
    monkeypatch.setattr(delivery_main, "validate_destination", accept_destination)
    response = delivery_client.post(
        "/deliveries",
        json={
            "event_id": "tenant-b-event",
            "event_type": "private.event",
            "payload": {},
            "destination_url": "https://receiver.example/hook",
        },
        headers=internal_headers("delivery", "tenant-a"),
    )

    assert response.status_code == 404


def test_delivery_list_is_tenant_scoped(delivery_client, monkeypatch):
    mock_delivery_http(monkeypatch)
    tenant_headers = {
        tenant: internal_headers("delivery", tenant)
        for tenant in ("tenant-a", "tenant-b")
    }
    for tenant, headers in tenant_headers.items():
        response = delivery_client.post(
            "/deliveries",
            json={
                "event_id": f"{tenant}-event",
                "event_type": "private.event",
                "payload": {},
                "destination_url": "https://receiver.example/hook",
            },
            headers=headers,
        )
        assert response.status_code == 202

    tenant_a_deliveries = delivery_client.get("/deliveries", headers=tenant_headers["tenant-a"]).json()
    tenant_b_deliveries = delivery_client.get("/deliveries", headers=tenant_headers["tenant-b"]).json()

    assert [item["event_id"] for item in tenant_a_deliveries] == ["tenant-a-event"]
    assert [item["event_id"] for item in tenant_b_deliveries] == ["tenant-b-event"]


def test_delivery_service_rejects_missing_or_invalid_internal_credentials(delivery_client):
    missing = delivery_client.get("/deliveries")
    invalid = delivery_client.get("/deliveries", headers={"X-RelayX-Service-Key": "invalid-service-key"})
    missing_context_headers = internal_headers("delivery", "tenant-a")
    missing_context_headers.pop("X-RelayX-Tenant-Context")
    missing_context = delivery_client.get("/deliveries", headers=missing_context_headers)

    assert missing.status_code == 401
    assert invalid.status_code == 401
    assert missing_context.status_code == 401


def test_recoverable_delivery_query_is_tenant_scoped_and_excludes_fresh_processing(
    delivery_client,
):
    now = datetime.now(timezone.utc)
    seed_delivery("pending-a", "tenant-a", "pending", now)
    seed_delivery(
        "stale-a",
        "tenant-a",
        "processing",
        now - timedelta(seconds=delivery_main.PROCESSING_STALE_AFTER_SECONDS + 1),
    )
    seed_delivery("fresh-a", "tenant-a", "processing", now)
    seed_delivery("pending-b", "tenant-b", "pending", now)

    tenant_a = delivery_client.get(
        "/internal/deliveries/recoverable",
        headers=internal_headers("delivery", "tenant-a"),
    )
    tenant_b = delivery_client.get(
        "/internal/deliveries/recoverable",
        headers=internal_headers("delivery", "tenant-b"),
    )

    assert tenant_a.status_code == 200
    assert set(tenant_a.json()) == {"delivery-pending-a", "delivery-stale-a"}
    assert tenant_b.status_code == 200
    assert tenant_b.json() == ["delivery-pending-b"]


def test_recovery_claims_stale_delivery_once_and_processes_it(delivery_client, monkeypatch):
    seed_delivery(
        "crashed-delivery",
        "tenant-a",
        "processing",
        datetime.now(timezone.utc)
        - timedelta(seconds=delivery_main.PROCESSING_STALE_AFTER_SECONDS + 1),
    )
    webhook_calls = []

    async def successful_webhook(url, _payload, _timeout, idempotency_key=None):
        webhook_calls.append((url, idempotency_key))
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
        )

    async def no_status_sync(*_args):
        return None

    monkeypatch.setattr(delivery_main, "post_webhook", successful_webhook)
    monkeypatch.setattr(delivery_main, "set_event_status", no_status_sync)
    tenant_a = internal_headers("delivery", "tenant-a")

    recovered = delivery_client.post(
        "/internal/deliveries/delivery-crashed-delivery/process",
        headers=tenant_a,
    )
    duplicate = delivery_client.post(
        "/internal/deliveries/delivery-crashed-delivery/process",
        headers=tenant_a,
    )
    cross_tenant = delivery_client.post(
        "/internal/deliveries/delivery-crashed-delivery/process",
        headers=internal_headers("delivery", "tenant-b"),
    )
    with delivery_main.SessionFactory() as db:
        delivery = db.query(delivery_main.Delivery).filter_by(
            event_id="crashed-delivery"
        ).one()

    assert recovered.status_code == 202
    assert recovered.json() == {"scheduled": True}
    assert duplicate.json() == {"scheduled": False}
    assert cross_tenant.json() == {"scheduled": False}
    assert webhook_calls == [
        ("https://receiver.example/hook", "crashed-delivery")
    ]
    assert delivery.status == "succeeded"
    assert delivery.attempt_count == 1


def test_concurrent_recovery_claim_is_atomic_and_tenant_bound(delivery_client):
    seed_delivery(
        "claim-once",
        "tenant-a",
        "processing",
        datetime.now(timezone.utc)
        - timedelta(seconds=delivery_main.PROCESSING_STALE_AFTER_SECONDS + 1),
    )

    assert delivery_main.claim_delivery(
        "delivery-claim-once",
        "tenant-a",
        recover_stale_processing=True,
    )
    assert not delivery_main.claim_delivery(
        "delivery-claim-once",
        "tenant-a",
        recover_stale_processing=True,
    )
    assert not delivery_main.claim_delivery(
        "delivery-claim-once",
        "tenant-b",
        recover_stale_processing=True,
    )


def test_concurrent_sqlite_recovery_claims_allow_only_one_worker(tmp_path, monkeypatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'recovery-claims.db'}",
        connect_args={"check_same_thread": False},
    )
    delivery_main.Base.metadata.create_all(engine)
    isolated_factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr(delivery_main, "SessionFactory", isolated_factory)
    with isolated_factory() as db:
        db.add(
            delivery_main.Delivery(
                delivery_id="delivery-concurrent",
                event_id="event-concurrent",
                tenant_id="tenant-a",
                event_type="test",
                payload={},
                destination_url="https://receiver.example/hook",
                status="processing",
                updated_at=datetime.now(timezone.utc)
                - timedelta(seconds=delivery_main.PROCESSING_STALE_AFTER_SECONDS + 1),
            )
        )
        db.commit()

    barrier = threading.Barrier(2)

    def claim():
        barrier.wait()
        return delivery_main.claim_delivery(
            "delivery-concurrent",
            "tenant-a",
            recover_stale_processing=True,
        )

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: claim(), range(2)))
    finally:
        engine.dispose()

    assert sorted(results) == [False, True]


def test_concurrent_processing_runs_only_one_webhook(monkeypatch):
    delivery_id = "delivery-single-worker"
    seed_delivery(
        "single-worker",
        "tenant-a",
        "pending",
        datetime.now(timezone.utc),
    )
    auth = delivery_main.InternalContext(
        caller="gateway",
        tenant_id="tenant-a",
        token="",
    )
    webhook_calls = []

    async def no_status_sync(*_args):
        return None

    async def successful_webhook(_url, _payload, _timeout, idempotency_key=None):
        webhook_calls.append(idempotency_key)
        await asyncio.sleep(0)
        return httpx.Response(
            200,
            request=httpx.Request("POST", "https://receiver.example/hook"),
        )

    monkeypatch.setattr(delivery_main, "set_event_status", no_status_sync)
    monkeypatch.setattr(delivery_main, "post_webhook", successful_webhook)

    async def run_concurrent_workers():
        await asyncio.gather(
            delivery_main.process_delivery(delivery_id, auth),
            delivery_main.process_delivery(delivery_id, auth),
        )

    asyncio.run(run_concurrent_workers())

    assert webhook_calls == ["single-worker"]


def test_crash_after_remote_acceptance_can_retry_with_same_idempotency_key(
    monkeypatch,
):
    delivery_id = "delivery-accepted-event"
    seed_delivery(
        "accepted-event",
        "tenant-a",
        "pending",
        datetime.now(timezone.utc),
    )
    auth = delivery_main.InternalContext(
        caller="gateway",
        tenant_id="tenant-a",
        token="",
    )
    keys_seen = []

    async def no_status_sync(*_args):
        return None

    async def accept_then_crash(_url, _payload, _timeout, idempotency_key=None):
        keys_seen.append(idempotency_key)
        raise asyncio.CancelledError()

    monkeypatch.setattr(delivery_main, "set_event_status", no_status_sync)
    monkeypatch.setattr(delivery_main, "post_webhook", accept_then_crash)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(delivery_main.process_delivery(delivery_id, auth))

    with delivery_main.SessionFactory() as db:
        delivery = db.query(delivery_main.Delivery).filter_by(
            delivery_id=delivery_id
        ).one()
        delivery.updated_at = datetime.now(timezone.utc) - timedelta(
            seconds=delivery_main.PROCESSING_STALE_AFTER_SECONDS + 1
        )
        db.commit()

    assert delivery_main.claim_delivery(
        delivery_id,
        "tenant-a",
        recover_stale_processing=True,
    )

    async def accepted_successfully(_url, _payload, _timeout, idempotency_key=None):
        keys_seen.append(idempotency_key)
        return httpx.Response(
            200,
            request=httpx.Request("POST", "https://receiver.example/hook"),
        )

    monkeypatch.setattr(delivery_main, "post_webhook", accepted_successfully)
    asyncio.run(
        delivery_main.process_delivery(
            delivery_id,
            auth,
            already_claimed=True,
        )
    )

    with delivery_main.SessionFactory() as db:
        delivery = db.query(delivery_main.Delivery).filter_by(
            delivery_id=delivery_id
        ).one()

    assert keys_seen == ["accepted-event", "accepted-event"]
    assert delivery.status == "succeeded"


def test_final_delivery_status_is_persisted_for_event_status_synchronization(monkeypatch):
    delivery_id = "delivery-status-sync-event"
    seed_delivery(
        "status-sync-event",
        "tenant-a",
        "pending",
        datetime.now(timezone.utc),
    )
    auth = delivery_main.InternalContext(
        caller="gateway",
        tenant_id="tenant-a",
        token="",
    )
    event_statuses = []

    async def successful_webhook(_url, _payload, _timeout, idempotency_key=None):
        return httpx.Response(
            200,
            request=httpx.Request("POST", "https://receiver.example/hook"),
        )

    async def record_processing_status(_event_id, _auth, event_status):
        event_statuses.append(event_status)

    monkeypatch.setattr(delivery_main, "post_webhook", successful_webhook)
    monkeypatch.setattr(delivery_main, "set_event_status", record_processing_status)

    asyncio.run(delivery_main.process_delivery(delivery_id, auth))

    with delivery_main.SessionFactory() as db:
        delivery = db.query(delivery_main.Delivery).filter_by(
            delivery_id=delivery_id
        ).one()
        outbox = db.query(delivery_main.DeliveryStatusOutbox).filter_by(
            delivery_id=delivery_id
        ).one()

    assert event_statuses == ["processing"]
    assert delivery.status == "succeeded"
    assert outbox.event_id == "status-sync-event"
    assert outbox.tenant_id == "tenant-a"
    assert outbox.status == "succeeded"
    assert outbox.completed_at is None


def test_delivery_retry_waits_for_pending_status_synchronization(delivery_client):
    seed_delivery(
        "failed-awaiting-sync",
        "tenant-a",
        "failed",
        datetime.now(timezone.utc),
    )
    with delivery_main.SessionFactory() as db:
        db.add(
            delivery_main.DeliveryStatusOutbox(
                delivery_id="delivery-failed-awaiting-sync",
                event_id="failed-awaiting-sync",
                tenant_id="tenant-a",
                status="failed",
                delivery_attempt_count=4,
            )
        )
        db.commit()

    response = delivery_client.post(
        "/deliveries/failed-awaiting-sync/retry",
        headers=internal_headers("delivery", "tenant-a"),
    )

    assert response.status_code == 409
    with delivery_main.SessionFactory() as db:
        delivery = db.query(delivery_main.Delivery).filter_by(
            delivery_id="delivery-failed-awaiting-sync"
        ).one()
        outbox = db.query(delivery_main.DeliveryStatusOutbox).filter_by(
            delivery_id="delivery-failed-awaiting-sync"
        ).one()
    assert delivery.status == "failed"
    assert outbox.completed_at is None


def test_delivery_database_errors_do_not_expose_exception_details():
    response = asyncio.run(
        delivery_main.database_error_handler(None, SQLAlchemyError("password=private-value"))
    )

    assert response.status_code == 503
    assert b"private-value" not in response.body
