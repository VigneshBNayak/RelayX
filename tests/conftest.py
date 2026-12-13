import importlib
import os

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["RETRY_BACKOFF_BASE_SECONDS"] = "0"
os.environ["REDIS_URL"] = "redis://127.0.0.1:1/0"

import pytest
from fastapi.testclient import TestClient

from services.common.db import Base, SessionFactory
@pytest.fixture(autouse=True)
def clean_database():
    importlib.import_module("services.delivery_service.app.models")
    importlib.import_module("services.event_service.app.models")
    Base.metadata.drop_all(bind=SessionFactory.kw["bind"])
    Base.metadata.create_all(bind=SessionFactory.kw["bind"])
    yield
    Base.metadata.drop_all(bind=SessionFactory.kw["bind"])


@pytest.fixture
def event_client():
    from services.event_service.app.main import app

    with TestClient(app) as client:
        yield client


@pytest.fixture
def delivery_client():
    from services.delivery_service.app.main import app

    with TestClient(app) as client:
        yield client
