from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel, field_validator

from app.core.config import Settings
from app.core.exceptions import AppError, register_exception_handlers
from app.core.logging import _redact_sensitive_values
from worker.tasks import ping


def test_unified_app_error_envelope() -> None:
    test_app = FastAPI()
    register_exception_handlers(test_app)

    @test_app.get("/boom")
    async def boom() -> None:
        raise AppError(code="INVALID_REPO_URL", message="Bad URL", status_code=400)

    client = TestClient(test_app)
    resp = client.get("/boom")

    assert resp.status_code == 400
    assert resp.json() == {
        "error": {
            "code": "INVALID_REPO_URL",
            "message": "Bad URL",
            "details": None,
        }
    }


def test_validation_error_with_value_error_returns_422() -> None:
    test_app = FastAPI()
    register_exception_handlers(test_app)

    class CreateRepoBody(BaseModel):
        branch: str

        @field_validator("branch")
        @classmethod
        def validate_branch(cls, value: str) -> str:
            if ".." in value:
                raise ValueError("branch must not contain '..'")
            return value

    @test_app.post("/repos")
    async def create_repo(body: CreateRepoBody) -> dict[str, str]:
        return {"branch": body.branch}

    client = TestClient(test_app, raise_server_exceptions=False)
    resp = client.post("/repos", json={"branch": "main..bad"})

    assert resp.status_code == 422
    payload = resp.json()
    assert payload["error"]["code"] == "VALIDATION_ERROR"
    assert payload["error"]["message"] == "Request validation failed."
    details = payload["error"]["details"]
    assert isinstance(details, list) and len(details) == 1
    assert details[0]["loc"] == ["body", "branch"]
    assert details[0]["ctx"]["error"] == "branch must not contain '..'"


def test_http_and_unexpected_exception_handlers() -> None:
    test_app = FastAPI()
    register_exception_handlers(test_app)

    @test_app.get("/missing")
    async def missing() -> None:
        raise HTTPException(status_code=404, detail="Not found")

    @test_app.get("/crash")
    async def crash() -> None:
        raise RuntimeError("secret db connection string")

    client = TestClient(test_app, raise_server_exceptions=False)

    resp_404 = client.get("/missing")
    assert resp_404.status_code == 404
    assert resp_404.json()["error"]["code"] == "HTTP_404"

    resp_500 = client.get("/crash")
    assert resp_500.status_code == 500
    assert resp_500.json() == {
        "error": {
            "code": "INTERNAL_SERVER_ERROR",
            "message": "An unexpected internal error occurred.",
            "details": None,
        }
    }


def test_logging_redacts_secrets() -> None:
    event = {
        "event": "api_call",
        "llm_api_key": "sk-secret-123",
        "repo": "tiangolo/typer",
    }
    redacted = _redact_sensitive_values(None, "info", event)
    assert redacted["llm_api_key"] == "***REDACTED***"
    assert redacted["repo"] == "tiangolo/typer"


def test_settings_defaults() -> None:
    settings = Settings()
    assert settings.app_port == 8000
    assert settings.max_repo_size_mb == 200


def test_celery_ping_task() -> None:
    assert ping() == "pong"
