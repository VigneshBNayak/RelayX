import httpx
from fastapi.testclient import TestClient

from services.api_gateway.app import main as gateway_main


class FakeRedis:
    async def incr(self, _key):
        return 1

    async def expire(self, _key, _seconds):
        return True

    async def setex(self, _key, _seconds, _value):
        return True

    async def get(self, _key):
        return None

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
                    "event_type": "order.created",
                    "payload": {"order_id": "42"},
                    "destination_url": "https://example.com/hook",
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
            headers={"Idempotency-Key": "customer-request-1"},
            json={
                "event_type": "order.created",
                "payload": {"order_id": "42"},
                "destination_url": "https://example.com/hook",
            },
        )

    assert result.status_code == 201
    assert [call[1].rsplit("/", 1)[-1] for call in calls] == ["events", "deliveries"]
    assert calls[0][2]["headers"] == {"Idempotency-Key": "customer-request-1"}
