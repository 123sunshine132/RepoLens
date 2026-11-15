"""Real PostgreSQL/Qdrant fault tests. Every fixture is scoped and cleaned."""

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from qdrant_client import AsyncQdrantClient, models
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app.api.v1.repositories import BuildRequest, cancel, delete_repository, new_build, reindex
from app.core.config import get_settings
from app.db.models import CodeChunk, File, IndexBuild, IndexJob, Repository, RepositoryVersion, now
from app.db.session import close_engine, get_session_factory
from app.indexing.lifecycle import Fenced, claim, dispatch, finish, heartbeat, locked_job
from worker.maintenance import delete_collection, inspect_job


@pytest_asyncio.fixture
async def dataset(monkeypatch):
    async def do_not_enqueue_fixture(*args, **kwargs):
        return False

    monkeypatch.setattr("app.api.v1.repositories.dispatch", do_not_enqueue_fixture)
    rid, vid = uuid4(), uuid4()
    async with get_session_factory()() as db, db.begin():
        db.add(
            Repository(
                id=rid,
                remote_url=f"https://github.com/phase1-test/{rid}.git",
                owner="phase1-test",
                name=str(rid),
                default_branch="main",
            )
        )
        await db.flush()
        version = RepositoryVersion(
            id=vid,
            repository_id=rid,
            commit_sha="a" * 40,
            ref_name="main",
            snapshot_path=f"{rid}/" + "a" * 40,
        )
        db.add(version)
        await db.flush()
        build, job = await new_build(db, version)
        bid, jid = build.id, job.id
    try:
        yield rid, vid, bid, jid
    finally:
        async with get_session_factory()() as db:
            names = list(
                await db.scalars(
                    select(IndexBuild.qdrant_collection).where(IndexBuild.version_id == vid)
                )
            )
        for name in names:
            await delete_collection(name)
        async with get_session_factory()() as db, db.begin():
            await db.execute(delete(Repository).where(Repository.id == rid))
        await close_engine()


async def add_vector_artifact(bid):
    async with get_session_factory()() as db, db.begin():
        build = await db.get(IndexBuild, bid)
        assert build
        collection = build.qdrant_collection
        fid, cid = uuid4(), uuid4()
        db.add(
            File(
                id=fid,
                build_id=bid,
                path="test.py",
                content_hash="a" * 64,
                size_bytes=5,
                line_count=1,
                language="python",
                is_test=True,
                parse_status="SUCCESS",
            )
        )
        await db.flush()
        db.add(
            CodeChunk(
                id=cid,
                build_id=bid,
                file_id=fid,
                chunk_type="module_summary",
                content="pass\n",
                search_text="pass\n",
                content_hash="a" * 64,
                token_count=2,
                start_line=1,
                end_line=1,
                source_spans=[[1, 1]],
            )
        )
    client = AsyncQdrantClient(url=get_settings().qdrant_url, timeout=30)
    try:
        await client.create_collection(
            collection, vectors_config=models.VectorParams(size=2, distance=models.Distance.COSINE)
        )
        await client.upsert(
            collection, points=[models.PointStruct(id=str(cid), vector=[1.0, 0.0])], wait=True
        )
    finally:
        await client.close()


async def test_duplicate_claim_and_parsed_does_not_activate(dataset):
    _, vid, bid, jid = dataset
    results = await asyncio.gather(claim(jid, "one"), claim(jid, "two"))
    assert sum(results) == 1
    owner = "one" if results[0] else "two"
    await finish(jid, owner, parsed=True)
    assert not await claim(jid, "duplicate")
    async with get_session_factory()() as db:
        build, version, job = (
            await db.get(IndexBuild, bid),
            await db.get(RepositoryVersion, vid),
            await db.get(IndexJob, jid),
        )
        assert build and version and job
        assert (build.status, job.status, version.active_build_id) == ("PARSED", "SUCCESS", None)


async def test_orphan_dispatch_recovery_and_busy_queue(dataset, monkeypatch):
    from worker.celery_app import celery_app

    _, _, _, jid = dataset
    calls = []

    def send(*args, **kwargs):
        calls.append(kwargs["task_id"])

    monkeypatch.setattr(celery_app, "send_task", send)
    async with locked_job(jid) as (_, _, _, _, job):
        job.created_at = now() - timedelta(seconds=100)
    await inspect_job(jid)
    assert calls == [str(jid)]
    async with locked_job(jid) as (_, _, _, _, job):
        assert job.enqueued_at is not None
        job.dispatch_attempts = 100
        job.last_dispatch_at = now() - timedelta(seconds=301)
    await inspect_job(jid)
    async with locked_job(jid) as (_, _, _, _, job):
        assert job.status == "QUEUED" and job.dispatch_attempts == 100
    assert await claim(jid, "available-worker")
    await finish(jid, "available-worker", parsed=True)


async def test_broker_failures_reach_limit(dataset, monkeypatch):
    from worker.celery_app import celery_app

    _, _, bid, jid = dataset

    def broken(*args, **kwargs):
        raise ConnectionError("injected broker outage")

    monkeypatch.setattr(celery_app, "send_task", broken)
    for _ in range(3):
        assert not await dispatch(jid)
    await inspect_job(jid)
    async with get_session_factory()() as db:
        job, build = await db.get(IndexJob, jid), await db.get(IndexBuild, bid)
        assert job and build
        assert job.error_message == "BROKER_DISPATCH_FAILED" and build.status == "FAILED"


async def test_stale_worker_fenced_before_commit(dataset):
    _, _, bid, jid = dataset
    assert await claim(jid, "slow")
    await add_vector_artifact(bid)
    await heartbeat(jid, "slow", "VERIFYING")
    async with locked_job(jid) as (_, _, _, _, job):
        job.heartbeat_at = now() - timedelta(seconds=601)
    await inspect_job(jid)
    with pytest.raises(Fenced):
        await finish(jid, "slow")
    with pytest.raises(Fenced):
        await heartbeat(jid, "slow")


async def test_out_of_order_serving_and_evaluation(dataset):
    rid, vid, old, old_job = dataset
    second = await reindex(rid, vid, BuildRequest())
    newer, new_job = second["build_id"], second["job_id"]
    # Stop real dispatch from consuming these fixtures: no worker shares this host-side queue in CI.
    assert await claim(old_job, "old")
    assert await claim(new_job, "new")
    await add_vector_artifact(old)
    await add_vector_artifact(newer)
    await finish(new_job, "new")
    await finish(old_job, "old")
    evaluation = await reindex(rid, vid, BuildRequest(purpose="EVALUATION"))
    assert await claim(evaluation["job_id"], "eval")
    await add_vector_artifact(evaluation["build_id"])
    await finish(evaluation["job_id"], "eval")
    async with get_session_factory()() as db:
        version = await db.get(RepositoryVersion, vid)
        assert version and version.active_build_id == newer


async def test_delete_between_check_and_commit_rolls_back(dataset):
    rid, vid, bid, jid = dataset
    assert await claim(jid, "worker")
    await add_vector_artifact(bid)
    await heartbeat(jid, "worker", "VERIFYING")
    await delete_repository(rid)
    with pytest.raises(Fenced):
        await finish(jid, "worker")
    async with get_session_factory()() as db:
        version, build = await db.get(RepositoryVersion, vid), await db.get(IndexBuild, bid)
        assert version and build
        assert version.active_build_id is None and build.status != "READY"
    await delete_collection(f"repolens_build_{bid.hex}")


async def test_partial_unique_job_and_cancel(dataset):
    rid, _, bid, jid = dataset
    with pytest.raises(IntegrityError):
        async with get_session_factory()() as db, db.begin():
            db.add(IndexJob(build_id=bid))
    await cancel(rid, bid)
    assert not await claim(jid, "late")


async def test_vector_count_mismatch_rolls_back(dataset):
    from app.core.exceptions import AppError

    _, vid, bid, jid = dataset
    assert await claim(jid, "worker")
    await add_vector_artifact(bid)
    client = AsyncQdrantClient(url=get_settings().qdrant_url, timeout=30)
    try:
        await client.delete(
            f"repolens_build_{bid.hex}", models.FilterSelector(filter=models.Filter()), wait=True
        )
    finally:
        await client.close()
    with pytest.raises(AppError, match="Verified vector count"):
        await finish(jid, "worker")
    async with get_session_factory()() as db:
        build = await db.get(IndexBuild, bid)
        job = await db.get(IndexJob, jid)
        version = await db.get(RepositoryVersion, vid)
        assert build and job and version
        assert build.status == "BUILDING" and job.status == "RUNNING"
        assert version.active_build_id is None
