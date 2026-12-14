import asyncio
from fastapi.testclient import TestClient

from conftest import internal_headers
from services.analytics_service.app import main as analytics_main
from services.common.auth import InternalContext, create_tenant_context_token


def test_analytics_calculations(monkeypatch):
    async def metrics(_tenant_id):
        return (
            [{"status": "succeeded"}, {"status": "failed"}],
            [
                {"status": "succeeded", "attempts": [{"processing_duration": 0.2}]},
                {"status": "failed", "attempts": [{"processing_duration": 0.4}]},
            ],
        )

    monkeypatch.setattr(analytics_main, "get_metrics", metrics)
    auth = InternalContext("gateway", "tenant-a", create_tenant_context_token("tenant-a"))
    result = asyncio.run(analytics_main.overview(auth))

    assert result["event_count"] == 2
    assert result["successful_deliveries"] == 1
    assert result["failed_deliveries"] == 1
    assert result["success_percentage"] == 50.0
    assert result["average_attempt_latency_seconds"] == 0.3


def test_analytics_rejects_missing_or_invalid_internal_credentials():
    with TestClient(analytics_main.app) as client:
        missing = client.get("/analytics/overview")
        invalid = client.get(
            "/analytics/overview",
            headers={"X-RelayX-Service-Key": "invalid-service-key"},
        )
        missing_context_headers = internal_headers("analytics", "tenant-a")
        missing_context_headers.pop("X-RelayX-Tenant-Context")
        missing_tenant = client.get(
            "/analytics/overview",
            headers=missing_context_headers,
        )

    assert missing.status_code == 401
    assert invalid.status_code == 401
    assert missing_tenant.status_code == 401


def test_event_analytics_returns_only_non_sensitive_summary(monkeypatch):
    async def metrics(_tenant_id):
        return (
            [
                {
                    "event_id": "event-1",
                    "tenant_id": "tenant-a",
                    "event_type": "order.created",
                    "status": "succeeded",
                    "payload": {"customer_secret": "private"},
                    "destination_url": "https://example.com/hook?token=private",
                    "idempotency_key": "private-key",
                    "created_at": "2025-01-01T00:00:00",
                    "updated_at": "2025-01-01T00:00:00",
                }
            ],
            [],
        )

    monkeypatch.setattr(analytics_main, "get_metrics", metrics)
    auth = InternalContext("gateway", "tenant-a", create_tenant_context_token("tenant-a"))
    result = asyncio.run(analytics_main.event_analytics(auth))

    assert result["total"] == 1
    assert result["recent_events"] == [
        {
            "event_id": "event-1",
            "event_type": "order.created",
            "status": "succeeded",
            "created_at": "2025-01-01T00:00:00",
            "updated_at": "2025-01-01T00:00:00",
        }
    ]


def test_analytics_endpoint_uses_authenticated_tenant(monkeypatch):
    observed_tenants = []

    async def metrics(auth):
        observed_tenants.append(auth.tenant_id)
        return ([{"status": "succeeded", "event_id": f"{auth.tenant_id}-event"}], [])

    monkeypatch.setattr(analytics_main, "get_metrics", metrics)
    with TestClient(analytics_main.app) as client:
        result = client.get(
            "/analytics/events",
            headers=internal_headers("analytics", "tenant-a"),
        )

    assert result.status_code == 200
    assert observed_tenants == ["tenant-a"]
    assert result.json()["recent_events"][0]["event_id"] == "tenant-a-event"
