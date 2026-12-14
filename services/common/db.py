import os
from collections.abc import Generator

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import StaticPool


class Base(DeclarativeBase):
    pass


def build_session_factory() -> sessionmaker[Session]:
    url = os.getenv("DATABASE_URL", "sqlite:///./relayx.db")
    options = {"check_same_thread": False} if url.startswith("sqlite") else {}
    pool = StaticPool if url in {"sqlite://", "sqlite:///:memory:"} else None
    engine = create_engine(url, pool_pre_ping=True, connect_args=options, poolclass=pool)
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


SessionFactory = build_session_factory()


def get_db() -> Generator[Session, None, None]:
    session = SessionFactory()
    try:
        yield session
    finally:
        session.close()


def ensure_tenant_column(table_name: str, engine: Engine | None = None) -> None:
    if table_name not in {"events", "deliveries"}:
        raise ValueError("Unsupported table for tenant migration")
    engine = engine or SessionFactory.kw["bind"]
    inspector = inspect(engine)
    if table_name not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns(table_name)}
    indexes = (
        inspector.get_indexes(table_name)
        if table_name == "events" and "idempotency_key" in columns
        else []
    )
    if "tenant_id" not in columns:
        if engine.dialect.name not in {"postgresql", "sqlite"}:
            raise RuntimeError(f"Unsupported database dialect for tenant migration: {engine.dialect.name}")
        statement = text(f'ALTER TABLE "{table_name}" ADD COLUMN tenant_id VARCHAR(128)')
    else:
        statement = None
    with engine.begin() as connection:
        if statement is not None:
            connection.execute(statement)
        connection.execute(
            text(
                f'UPDATE "{table_name}" SET tenant_id = :unassigned '
                "WHERE tenant_id IS NULL OR tenant_id = 'legacy'"
            ),
            {"unassigned": "__relayx_unassigned__"},
        )
        connection.execute(text(f'CREATE INDEX IF NOT EXISTS ix_{table_name}_tenant_id ON "{table_name}" (tenant_id)'))
        if table_name == "events" and "idempotency_key" in columns:
            for index in indexes:
                if index.get("unique") and index.get("column_names") == ["idempotency_key"]:
                    quoted_name = engine.dialect.identifier_preparer.quote(index["name"])
                    connection.execute(text(f"DROP INDEX IF EXISTS {quoted_name}"))
            connection.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_events_tenant_id_idempotency_key "
                    "ON events (tenant_id, idempotency_key)"
                )
            )
