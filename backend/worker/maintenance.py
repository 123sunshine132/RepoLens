"""Broker-independent reconciliation. Launch with python -m worker.maintenance."""

import asyncio
import shutil
from contextlib import suppress
from uuid import UUID

import structlog
from qdrant_client import AsyncQdrantClient
from sqlalchemy import select, text

from app.core.config import get_settings
from app.db.models import IndexBuild, IndexJob, Repository, RepositoryVersion, now
from app.db.session import get_session_factory
from app.indexing.lifecycle import Fenced, dispatch, locked_job, recovery_action
from app.ingestion.github_loader import safe_path

logger = structlog.get_logger(__name__)


async def delete_collection(name: str) -> None:
    settings = get_settings()
    client = AsyncQdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key, timeout=10)
    try:
        if await client.collection_exists(name):
            await client.delete_collection(name)
    finally:
        await client.close()


async def inspect_job(job_id: UUID) -> None:
    action = None
    collection = None
    try:
        async with locked_job(job_id) as (_, _, _, build, job):
            if build.status == "CANCELLED":
                if job.status in {"QUEUED", "RUNNING"}:
                    job.status, job.finished_at = "CANCELLED", now()
                collection = build.qdrant_collection
            else:
                action = recovery_action(job)
                if action and action != "DISPATCH":
                    job.status = build.status = "FAILED"
                    job.error_message = build.error_message = action
                    job.finished_at = now()
                    collection = build.qdrant_collection
    except Fenced:
        return
    if collection:
        try:
            await delete_collection(collection)
        except Exception:
            logger.exception("deferred_collection_cleanup", collection=collection)
    if action == "DISPATCH":
        await dispatch(job_id)


async def cleanup_repository(repo_id: UUID) -> None:
    async with get_session_factory()() as db, db.begin():
        repo = await db.get(Repository, repo_id, with_for_update=True)
        if repo is None or repo.status != "DELETING":
            return
        builds = await db.scalars(
            select(IndexBuild)
            .join(RepositoryVersion, RepositoryVersion.id == IndexBuild.version_id)
            .where(RepositoryVersion.repository_id == repo_id)
        )
        for build in builds:
            await delete_collection(build.qdrant_collection)
        root = safe_path(get_settings().repo_storage_dir, str(repo_id))
        if root.exists():
            await asyncio.to_thread(shutil.rmtree, root)
        await db.delete(repo)


async def tick() -> None:
    # Session-level PG advisory lock avoids duplicate inspectors without a new lock service.
    async with get_session_factory()() as election:
        elected = await election.scalar(text("SELECT pg_try_advisory_lock(72651001)"))
        if not elected:
            return
        try:
            async with get_session_factory()() as db:
                jobs = list(
                    await db.scalars(
                        select(IndexJob.id).where(IndexJob.status.in_(["QUEUED", "RUNNING"]))
                    )
                )
                deleting = list(
                    await db.scalars(select(Repository.id).where(Repository.status == "DELETING"))
                )
                garbage = list(
                    await db.scalars(
                        select(IndexBuild.qdrant_collection).where(
                            IndexBuild.status.in_(["FAILED", "CANCELLED"])
                        )
                    )
                )
            for job_id in jobs:
                try:
                    await inspect_job(job_id)
                except Exception:
                    logger.exception("job_reconciliation_failed", job_id=str(job_id))
            for collection in garbage:
                try:
                    await delete_collection(collection)
                except Exception:
                    logger.exception("collection_cleanup_failed", collection=collection)
            for repo_id in deleting:
                try:
                    await cleanup_repository(repo_id)
                except Exception:
                    logger.exception("repository_cleanup_failed", repository_id=str(repo_id))
        finally:
            await election.execute(text("SELECT pg_advisory_unlock(72651001)"))


async def main() -> None:
    while True:
        try:
            await tick()
        except Exception:
            logger.exception("maintenance_tick_failed")
        await asyncio.sleep(15)


if __name__ == "__main__":
    with suppress(KeyboardInterrupt):
        asyncio.run(main())
