from worker.celery_app import celery_app


@celery_app.task(name="repolens.health.ping")
def ping() -> str:
    """Minimal Phase 0 worker health check task."""
    return "pong"
