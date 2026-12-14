from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session

from services.common.db import Base, ensure_tenant_column
from services.delivery_service.app.main import backfill_terminal_delivery_status_outbox
from services.delivery_service.app.models import Delivery, DeliveryStatusOutbox


def test_legacy_rows_are_quarantined_without_losing_existing_fields():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE events ("
                "event_id VARCHAR(36) PRIMARY KEY, "
                "event_type VARCHAR(200) NOT NULL, "
                "payload JSON NOT NULL, "
                "idempotency_key VARCHAR(255))"
            )
        )
        connection.execute(
            text(
                "INSERT INTO events (event_id, event_type, payload, idempotency_key) "
                "VALUES ('event-1', 'order.created', '{\"order_id\":\"42\"}', 'old-key')"
            )
        )
        connection.execute(text("CREATE UNIQUE INDEX ix_events_idempotency_key ON events (idempotency_key)"))

    ensure_tenant_column("events", engine)

    with engine.connect() as connection:
        row = connection.execute(
            text("SELECT event_id, event_type, payload, tenant_id FROM events")
        ).one()

    assert row.event_id == "event-1"
    assert row.event_type == "order.created"
    assert row.payload == '{"order_id":"42"}'
    assert row.tenant_id == "__relayx_unassigned__"
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO events (event_id, event_type, payload, idempotency_key, tenant_id) "
                "VALUES ('event-2', 'order.created', '{}', 'shared-key', 'tenant-a'), "
                "('event-3', 'order.created', '{}', 'shared-key', 'tenant-b')"
            )
        )
    engine.dispose()


def test_legacy_tenant_is_quarantined_and_known_tenant_is_preserved():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE deliveries ("
                "delivery_id VARCHAR(36) PRIMARY KEY, tenant_id VARCHAR(128))"
            )
        )
        connection.execute(
            text(
                "INSERT INTO deliveries (delivery_id, tenant_id) VALUES "
                "('old-delivery', 'legacy'), ('owned-delivery', 'tenant-a')"
            )
        )

    ensure_tenant_column("deliveries", engine)

    with engine.connect() as connection:
        rows = dict(connection.execute(text("SELECT delivery_id, tenant_id FROM deliveries")).all())
    engine.dispose()

    assert rows == {
        "old-delivery": "__relayx_unassigned__",
        "owned-delivery": "tenant-a",
    }


def test_existing_delivery_schema_gets_additive_status_outbox_table():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE deliveries ("
                "delivery_id VARCHAR(36) PRIMARY KEY, "
                "tenant_id VARCHAR(128))"
            )
        )

    assert DeliveryStatusOutbox.__tablename__ in Base.metadata.tables
    Base.metadata.create_all(engine)

    inspector = inspect(engine)
    assert inspector.has_table("delivery_status_outbox")
    assert {
        column["name"] for column in inspector.get_columns("delivery_status_outbox")
    } >= {"delivery_id", "event_id", "tenant_id", "status", "completed_at"}
    engine.dispose()


def test_terminal_delivery_status_backfill_is_idempotent():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(
            Delivery(
                delivery_id="delivery-backfill",
                event_id="event-backfill",
                tenant_id="tenant-a",
                event_type="test",
                payload={},
                destination_url="https://receiver.example/hook",
                status="succeeded",
                attempt_count=1,
            )
        )
        db.commit()

    backfill_terminal_delivery_status_outbox(engine)
    backfill_terminal_delivery_status_outbox(engine)

    with Session(engine) as db:
        operations = db.query(DeliveryStatusOutbox).all()
    engine.dispose()

    assert len(operations) == 1
    assert operations[0].event_id == "event-backfill"
    assert operations[0].tenant_id == "tenant-a"
    assert operations[0].status == "succeeded"
    assert operations[0].completed_at is None
