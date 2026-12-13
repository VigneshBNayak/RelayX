def test_event_creation_idempotency_and_retrieval(event_client):
    payload = {
        "event_type": "order.created",
        "payload": {"order_id": "order-42"},
        "destination_url": "https://example.com/hooks",
    }
    created = event_client.post("/events", json=payload, headers={"Idempotency-Key": "order-42"})
    replayed = event_client.post("/events", json=payload, headers={"Idempotency-Key": "order-42"})

    assert created.status_code == 201
    assert replayed.status_code == 200
    assert replayed.json()["event_id"] == created.json()["event_id"]
    assert event_client.get(f"/events/{created.json()['event_id']}").json()["event_type"] == "order.created"


def test_event_validation_and_health(event_client):
    invalid = event_client.post("/events", json={"event_type": "", "payload": {}})

    assert invalid.status_code == 422
    assert event_client.get("/health").json()["status"] == "ok"
