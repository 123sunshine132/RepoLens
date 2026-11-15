from worker.celery_app import celery_app


@celery_app.task(name="repolens.health.ping")
def ping() -> str:
    """Minimal Phase 0 worker health check task."""
    return "pong"


@celery_app.task(name="repolens.index")
def index_repository(job_id: str) -> None:
    import asyncio
    import socket
    from uuid import UUID, uuid4

    from app.db.session import close_engine
    from app.indexing.pipeline import run

    async def execute() -> None:
        try:
            await run(UUID(job_id), f"{socket.gethostname()}:{uuid4()}")
        finally:
            await close_engine()

    asyncio.run(execute())
