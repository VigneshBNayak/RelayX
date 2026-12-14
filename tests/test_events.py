import asyncio

from sqlalchemy.exc import SQLAlchemyError

from conftest import internal_headers
from services.event_service.app import main as event_main


def test_event_creation_idempotency_and_retrieval(event_client):
    payload = {
        "event_type": "order.created",
        "payload": {"order_id": "order-42"},
        "destination_url": "https://example.com/hooks",
    }
    headers = internal_headers("event", "tenant-a")
    created = event_client.post(
        "/events",
        json=payload,
        headers={**headers, "Idempotency-Key": "order-42"},
    )
    replayed = event_client.post(
        "/events",
        json=payload,
        headers={**headers, "Idempotency-Key": "order-42"},
    )

    assert created.status_code == 201
    assert replayed.status_code == 200
    assert replayed.json()["event_id"] == created.json()["event_id"]
    assert event_client.get(
        f"/events/{created.json()['event_id']}",
        headers=headers,
    ).json()["event_type"] == "order.created"


def test_idempotency_keys_are_scoped_per_tenant(event_client):
    payload = {
        "event_type": "order.created",
        "payload": {},
        "destination_url": "https://example.com/hooks",
    }
    key = "shared-idempotency-key"
    first = event_client.post(
        "/events",
        json=payload,
        headers={**internal_headers("event", "tenant-a"), "Idempotency-Key": key},
    )
    second = event_client.post(
        "/events",
        json=payload,
        headers={**internal_headers("event", "tenant-b"), "Idempotency-Key": key},
    )

    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["event_id"] != second.json()["event_id"]


def test_event_list_is_tenant_scoped(event_client):
    for tenant in ("tenant-a", "tenant-b"):
        event_client.post(
            "/events",
            json={
                "event_type": "private.event",
                "payload": {},
                "destination_url": "https://example.com/hook",
            },
            headers=internal_headers("event", tenant),
        )

    tenant_a_events = event_client.get(
        "/events",
        headers=internal_headers("event", "tenant-a"),
    ).json()
    tenant_b_events = event_client.get(
        "/events",
        headers=internal_headers("event", "tenant-b"),
    ).json()

    assert len(tenant_a_events) == len(tenant_b_events) == 1
    assert tenant_a_events[0]["event_id"] != tenant_b_events[0]["event_id"]


def test_event_validation_and_health(event_client):
    invalid = event_client.post(
        "/events",
        json={"event_type": "", "payload": {}},
        headers=internal_headers("event", "tenant-a"),
    )

    assert invalid.status_code == 422
    assert event_client.get("/health").json()["status"] == "ok"


def test_event_cross_tenant_access_is_denied(event_client):
    tenant_a = internal_headers("event", "tenant-a")
    tenant_b = internal_headers("event", "tenant-b")
    created = event_client.post(
        "/events",
        json={
            "event_type": "private.event",
            "payload": {"secret": "redacted"},
            "destination_url": "https://example.com/hook",
        },
        headers=tenant_a,
    )

    denied = event_client.get(
        f"/events/{created.json()['event_id']}",
        headers=tenant_b,
    )
    assert created.status_code == 201
    assert denied.status_code == 404


def test_event_rejects_missing_or_invalid_internal_credentials(event_client):
    payload = {
        "event_type": "private.event",
        "payload": {},
        "destination_url": "https://example.com/hook",
    }
    missing = event_client.post("/events", json=payload)
    invalid = event_client.post(
        "/events",
        json=payload,
        headers={"X-RelayX-Service-Key": "invalid-service-key"},
    )
    missing_context_headers = internal_headers("event", "tenant-a")
    missing_context_headers.pop("X-RelayX-Tenant-Context")
    missing_context = event_client.get("/events", headers=missing_context_headers)
    invalid_context_headers = internal_headers("event", "tenant-a")
    invalid_context_headers["X-RelayX-Tenant-Context"] += "tampered"
    invalid_context = event_client.get("/events", headers=invalid_context_headers)
    forbidden_caller = event_client.post(
        "/events",
        json=payload,
        headers=internal_headers("event", "tenant-a", caller="analytics"),
    )

    assert missing.status_code == 401
    assert invalid.status_code == 401
    assert missing_context.status_code == 401
    assert invalid_context.status_code == 401
    assert forbidden_caller.status_code == 401


def test_event_database_errors_do_not_expose_exception_details():
    response = asyncio.run(
        event_main.database_error_handler(None, SQLAlchemyError("password=private-value"))
    )

    assert response.status_code == 503
    assert b"private-value" not in response.body
