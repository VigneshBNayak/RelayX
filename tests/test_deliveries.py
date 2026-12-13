import httpx

from services.delivery_service.app import main as delivery_main


def mock_delivery_http(monkeypatch, fail_first_four=False):
    calls = {"posts": 0}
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
    return calls


def test_webhook_delivery_success_and_failure_retry(delivery_client, monkeypatch):
    calls = mock_delivery_http(monkeypatch, fail_first_four=True)
    payload = {
        "event_id": "event-1",
        "event_type": "order.created",
        "payload": {"order_id": "order-42"},
        "destination_url": "https://receiver.example/hook",
    }

    queued = delivery_client.post("/deliveries", json=payload)
    assert queued.status_code == 202
    failed = delivery_client.get("/deliveries/event-1").json()
    assert failed["status"] == "failed"
    assert failed["attempt_count"] == 4
    assert calls["posts"] == 4

    retried = delivery_client.post("/deliveries/event-1/retry")
    assert retried.status_code == 202
    succeeded = delivery_client.get("/deliveries/event-1").json()
    assert succeeded["status"] == "succeeded"
    assert succeeded["attempt_count"] == 5
    assert len(succeeded["attempts"]) == 5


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
    )

    assert response.status_code == 422
