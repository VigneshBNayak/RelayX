import os
from collections.abc import Generator

from sqlalchemy import create_engine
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
