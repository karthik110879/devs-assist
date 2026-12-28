from fastapi.testclient import TestClient

from app.core.config import get_settings


def test_live_returns_ok(client: TestClient) -> None:
    response = client.get("/api/v1/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": get_settings().app_name}
    assert response.headers["X-Request-ID"]


def test_ready_reports_unconfigured_connectors(client: TestClient) -> None:
    response = client.get("/api/v1/health/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["checks"]["neo4j"] == {"status": "not_configured", "detail": "not_configured"}
    assert body["checks"]["postgres"] == {
        "status": "not_configured",
        "detail": "not_configured",
    }


def test_ready_returns_ok_when_connector_succeeds(ready_ok_client: TestClient) -> None:
    response = ready_ok_client.get("/api/v1/health/ready")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["service"] == get_settings().app_name
    assert body["checks"]["fake"] == {"status": "ok", "detail": "ok"}


def test_ready_returns_503_when_connector_fails(ready_fail_client: TestClient) -> None:
    response = ready_fail_client.get("/api/v1/health/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "unavailable"
    assert body["service"] == get_settings().app_name
    assert body["checks"]["fake"] == {"status": "failed", "detail": "unavailable"}
