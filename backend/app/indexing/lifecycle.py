"""Database-authoritative leases and atomic build transitions."""

from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import UUID

from sqlalchemy import select, update

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.db.models import IndexBuild, IndexJob, Repository, RepositoryVersion, now
from app.db.session import get_session_factory


class Fenced(AppError):
    def __init__(self) -> None:
        super().__init__("JOB_FENCED", "Task no longer owns this build.", 409)


@asynccontextmanager
async def locked_job(job_id: UUID):
    """All mutations acquire locks in repository -> version -> build -> job order."""
    async with get_session_factory()() as db, db.begin():
        ids = (
            await db.execute(
                select(Repository.id, RepositoryVersion.id, IndexBuild.id)
                .join(RepositoryVersion, RepositoryVersion.repository_id == Repository.id)
                .join(IndexBuild, IndexBuild.version_id == RepositoryVersion.id)
                .join(IndexJob, IndexJob.build_id == IndexBuild.id)
                .where(IndexJob.id == job_id)
            )
        ).first()
        if ids is None:
            raise Fenced()
        repo = await db.get(Repository, ids[0], with_for_update=True)
        version = await db.get(RepositoryVersion, ids[1], with_for_update=True)
        build = await db.get(IndexBuild, ids[2], with_for_update=True)
        job = await db.get(IndexJob, job_id, with_for_update=True)
        if repo is None or version is None or build is None or job is None:
            raise Fenced()
        yield db, repo, version, build, job


def assert_active(repo: Repository, build: IndexBuild, job: IndexJob, wid: str) -> None:
    if (
        repo.status != "ACTIVE"
        or build.status != "BUILDING"
        or job.status != "RUNNING"
        or job.worker_id != wid
    ):
        raise Fenced()


async def claim(job_id: UUID, wid: str) -> bool:
    async with locked_job(job_id) as (db, repo, _, build, job):
        if repo.status != "ACTIVE" or job.status != "QUEUED" or build.status != "PENDING":
            return False
        stamp = now()
        claimed = await db.execute(
            update(IndexJob)
            .where(IndexJob.id == job_id, IndexJob.status == "QUEUED")
            .values(status="RUNNING", worker_id=wid, started_at=stamp, heartbeat_at=stamp)
            .returning(IndexJob.id)
        )
        if claimed.scalar_one_or_none() is None:
            return False
        build.status = "BUILDING"
        return True


async def heartbeat(
    job_id: UUID,
    wid: str,
    stage: str | None = None,
    processed: int | None = None,
    total: int | None = None,
) -> None:
    async with locked_job(job_id) as (_, repo, _, build, job):
        assert_active(repo, build, job, wid)
        job.heartbeat_at = now()
        if stage:
            job.stage = stage
        if total is not None:
            job.total_files = total
        if processed is not None:
            job.processed_files = processed
            job.progress = min(99, int(processed * 100 / max(1, job.total_files)))


async def _finish(job_id: UUID, wid: str, *, parsed: bool = False) -> None:
    async with locked_job(job_id) as (db, repo, version, build, job):
        assert_active(repo, build, job, wid)
        if not parsed:
            # Production vector verification is introduced in Phase 2.
            # This function additionally checks the authoritative count, never a boolean stub.
            from sqlalchemy import func

            from app.db.models import CodeChunk

            expected = await db.scalar(
                select(func.count()).select_from(CodeChunk).where(CodeChunk.build_id == build.id)
            )
            from qdrant_client import AsyncQdrantClient

            settings = get_settings()
            client = AsyncQdrantClient(
                url=settings.qdrant_url, api_key=settings.qdrant_api_key, timeout=10
            )
            try:
                verified_points = (await client.count(build.qdrant_collection, exact=True)).count
            finally:
                await client.close()
            if expected != verified_points or not expected:
                raise AppError(
                    "VECTOR_VERIFICATION_REQUIRED", "Verified vector count required.", 409
                )
        job.status, job.progress, job.finished_at = "SUCCESS", 100, now()
        build.status = "PARSED" if parsed else "READY"
        if not parsed:
            build.ready_at = now()
            current = (
                await db.get(IndexBuild, version.active_build_id)
                if version.active_build_id
                else None
            )
            if build.purpose == "SERVING" and (
                current is None or current.build_no < build.build_no
            ):
                version.active_build_id = build.id


async def fail(job_id: UUID, wid: str, message: str) -> None:
    async with locked_job(job_id) as (_, repo, version, build, job):
        assert_active(repo, build, job, wid)
        if version.snapshot_status != "READY":
            version.snapshot_status = "FAILED"
        job.status = build.status = "FAILED"
        job.error_message = build.error_message = message[:2000]
        job.finished_at = now()


def recovery_action(job: IndexJob, current_time=None) -> str | None:
    settings = get_settings()
    current = current_time or now()
    if job.status == "RUNNING":
        if current - (job.heartbeat_at or job.started_at or job.created_at) > timedelta(
            seconds=settings.job_stale_timeout_seconds
        ):
            return "WORKER_STALE_TIMEOUT"
    elif job.status == "QUEUED":
        if job.enqueued_at is None:
            if job.dispatch_attempts >= settings.max_job_dispatch_attempts:
                return "BROKER_DISPATCH_FAILED"
            if current - (job.last_dispatch_at or job.created_at) >= timedelta(
                seconds=30 * 2**job.dispatch_attempts
            ):
                return "DISPATCH"
        elif current - job.enqueued_at > timedelta(seconds=settings.job_max_queue_wait_seconds):
            return "QUEUE_WAIT_TIMEOUT"
        elif current - (job.last_dispatch_at or job.enqueued_at) > timedelta(
            seconds=settings.job_redispatch_interval_seconds
        ):
            return "DISPATCH"
    return None


async def dispatch(job_id: UUID) -> bool:
    from worker.celery_app import celery_app

    async with locked_job(job_id) as (_, repo, _, _, job):
        if repo.status != "ACTIVE" or job.status != "QUEUED":
            return False
        job.last_dispatch_at = now()
        if job.enqueued_at is None:
            job.dispatch_attempts += 1
        try:
            # Broker calls have bounded socket timeouts and no implicit retry loop.
            import asyncio

            task_id = str(job.id)
            await asyncio.to_thread(
                celery_app.send_task,
                "repolens.index",
                args=[str(job.id)],
                task_id=task_id,
                retry=False,
            )
            job.celery_task_id = task_id
            job.enqueued_at = job.enqueued_at or now()
            return True
        except Exception:
            return False


async def finish(job_id: UUID, wid: str, *, parsed: bool = False) -> None:
    try:
        await _finish(job_id, wid, parsed=parsed)
    except Fenced:
        from worker.maintenance import delete_collection

        async with get_session_factory()() as db:
            collection = await db.scalar(
                select(IndexBuild.qdrant_collection)
                .join(IndexJob, IndexJob.build_id == IndexBuild.id)
                .where(IndexJob.id == job_id, IndexBuild.status.in_(["FAILED", "CANCELLED"]))
            )
        if collection:
            try:
                await delete_collection(collection)
            except Exception:
                import structlog

                structlog.get_logger(__name__).exception("deferred_collection_cleanup")
        raise
