import importlib
import base64
import os
import secrets

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest
from fastapi.testclient import TestClient

from services.common.auth import create_internal_headers, service_key_environment_name

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["RETRY_BACKOFF_BASE_SECONDS"] = "0"
os.environ["REDIS_URL"] = "redis://127.0.0.1:1/0"
os.environ["RELAYX_API_KEYS"] = '{"tenant-a":"tenant-a-api-key-123456","tenant-b":"tenant-b-api-key-123456"}'
os.environ["RELAYX_REQUIRE_HTTPS"] = "false"

for _first, _second in (
    ("event", "gateway"),
    ("delivery", "gateway"),
    ("analytics", "gateway"),
    ("delivery", "event"),
    ("analytics", "event"),
    ("analytics", "delivery"),
):
    os.environ[service_key_environment_name(_first, _second)] = secrets.token_urlsafe(32)

_test_private_key = Ed25519PrivateKey.generate()
_test_private_pem = _test_private_key.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.PKCS8,
    encryption_algorithm=serialization.NoEncryption(),
)
_test_public_pem = _test_private_key.public_key().public_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PublicFormat.SubjectPublicKeyInfo,
)
os.environ["RELAYX_TENANT_CONTEXT_PRIVATE_KEY_B64"] = base64.b64encode(_test_private_pem).decode("ascii")
os.environ["RELAYX_TENANT_CONTEXT_PUBLIC_KEY_B64"] = base64.b64encode(_test_public_pem).decode("ascii")
_database = importlib.import_module("services.common.db")
Base = _database.Base
SessionFactory = _database.SessionFactory


def internal_headers(service: str, tenant_id: str, caller: str = "gateway") -> dict[str, str]:
    return create_internal_headers(caller, service, tenant_id)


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
