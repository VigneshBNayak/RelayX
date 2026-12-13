from fastapi.testclient import TestClient

from services.analytics_service.app.main import app as analytics_app
from services.api_gateway.app.main import app as gateway_app
from services.delivery_service.app.main import app as delivery_app
from services.event_service.app.main import app as event_app


def test_each_service_health_endpoint():
    for application in (gateway_app, event_app, delivery_app, analytics_app):
        with TestClient(application) as client:
            response = client.get("/health")
            assert response.status_code == 200
            assert response.json()["status"] == "ok"
