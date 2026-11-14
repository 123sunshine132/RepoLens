from fastapi.testclient import TestClient

from app.api.v1 import health
from app.main import app


def test_health_ok(monkeypatch) -> None:
    async def ok_check(*_args, **_kwargs) -> health.ComponentStatus:
        return health.ComponentStatus(status="ok")

    monkeypatch.setattr(health, "check_postgres", ok_check)
    monkeypatch.setattr(health, "check_qdrant", ok_check)
    monkeypatch.setattr(health, "check_redis", ok_check)
    monkeypatch.setattr(health, "check_snapshot_storage", ok_check)

    client = TestClient(app)
    resp = client.get("/api/v1/health")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["status"] == "ok"
    assert payload["components"]["postgres"]["status"] == "ok"
    assert payload["components"]["qdrant"]["status"] == "ok"
    assert payload["components"]["redis"]["status"] == "ok"
    assert payload["components"]["snapshot_storage"]["status"] == "ok"


def test_health_degraded_returns_503(monkeypatch) -> None:
    async def ok_check(*_args, **_kwargs) -> health.ComponentStatus:
        return health.ComponentStatus(status="ok")

    async def fail_check(*_args, **_kwargs) -> health.ComponentStatus:
        return health.ComponentStatus(status="error", detail="ConnectionRefusedError")

    monkeypatch.setattr(health, "check_postgres", fail_check)
    monkeypatch.setattr(health, "check_qdrant", ok_check)
    monkeypatch.setattr(health, "check_redis", ok_check)
    monkeypatch.setattr(health, "check_snapshot_storage", ok_check)

    client = TestClient(app)
    resp = client.get("/api/v1/health")

    assert resp.status_code == 503
    payload = resp.json()
    assert payload["status"] == "degraded"
    assert payload["components"]["postgres"]["status"] == "error"
    assert payload["components"]["postgres"]["detail"] == "ConnectionRefusedError"
