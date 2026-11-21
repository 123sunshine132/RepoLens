import asyncio
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from qdrant_client import AsyncQdrantClient
from sqlalchemy import delete, select, text

from app.api.v1.repositories import ImportRequest, cancel, import_repository, versions
from app.core.config import get_settings
from app.core.exceptions import AppError
from app.db.models import IndexBuild, IndexJob, Repository, now
from app.db.session import close_engine, get_session_factory
from app.indexing.lifecycle import claim, locked_job
from app.indexing.pipeline import run
from app.main import create_app
from app.providers.remote import EmbeddingProvider
from worker.maintenance import delete_collection, inspect_job


@pytest_asyncio.fixture
async def source_case(tmp_path: Path, monkeypatch):
    async def remote(*args):
        return "a" * 40, "main", "main"

    async def no_dispatch(*args):
        return False

    monkeypatch.setattr("app.api.v1.repositories.resolve_ref", remote)
    monkeypatch.setattr("app.api.v1.repositories.dispatch", no_dispatch)
    monkeypatch.setattr(get_settings(), "repo_storage_dir", tmp_path)
    repo_name = f"test-{uuid4().hex}"
    request = ImportRequest(git_url=f"https://github.com/phase1-test/{repo_name}", parse_only=True)
    try:
        yield request, tmp_path
    finally:
        async with get_session_factory()() as db, db.begin():
            await db.execute(delete(Repository).where(Repository.name == repo_name))
        await close_engine()


async def test_concurrent_import_reuses_version_and_job(source_case):
    request, _ = source_case
    results = await asyncio.gather(*(import_repository(request) for _ in range(5)))
    assert len({r["repository_id"] for r in results}) == 1
    assert len({r["version_id"] for r in results}) == 1
    assert len({r["build_id"] for r in results}) == 1
    assert len({r["job_id"] for r in results}) == 1
    assert sum(not r["reused"] for r in results) == 1
    forced = await import_repository(request.model_copy(update={"force_reindex": True}))
    assert forced["version_id"] == results[0]["version_id"]
    assert forced["build_id"] != results[0]["build_id"]


async def test_resume_parsed_build_search_and_upstream_failure(source_case, monkeypatch):
    from app.providers.remote import EmbeddingProvider, RerankerProvider

    request, root = source_case
    imported = await import_repository(request)
    bid, jid = imported["build_id"], imported["job_id"]
    snapshot = root / "snapshot"
    snapshot.mkdir()
    (snapshot / "client.py").write_text("def fetchData():\n    return 'hello'\n")

    async def checkout_once(*args, **kwargs):
        return snapshot

    async def no_checkout(*args, **kwargs):
        pytest.fail("Vector continuation attempted to check out source.")

    async def embed(self, texts):
        return [[1.0, 0.0] for _ in texts]

    async def rerank(self, query, documents, top_n):
        return [(i, 1.0) for i in range(min(top_n, len(documents)))]

    async def fail_rerank(self, query, documents, top_n):
        raise AppError("RERANKER_UPSTREAM_ERROR", "Model request failed.", 502)

    settings = get_settings()
    monkeypatch.setattr(settings, "embedding_base_url", "http://embedding.test/v1")
    monkeypatch.setattr(settings, "embedding_dim", 2)
    monkeypatch.setattr(settings, "reranker_enabled", True)
    monkeypatch.setattr(settings, "reranker_base_url", "http://reranker.test/v1/reranks")
    monkeypatch.setattr(EmbeddingProvider, "embed_documents", embed)
    monkeypatch.setattr(RerankerProvider, "rerank", rerank)
    monkeypatch.setattr("app.indexing.pipeline.checkout", checkout_once)
    await run(jid, "parse-worker")
    monkeypatch.setattr("app.indexing.pipeline.checkout", no_checkout)
    req = request.model_copy(update={"parse_only": False})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://test"
    ) as client:
        payload = {"build_id": str(bid), "query": "fetchData"}
        assert (await client.post("/api/v1/search", json=payload)).status_code == 409
        resumed, duplicate = await asyncio.gather(import_repository(req), import_repository(req))
        assert resumed["build_id"] == duplicate["build_id"] == bid
        vid_job = resumed["job_id"]
        assert vid_job == duplicate["job_id"] and vid_job != jid
        try:
            await asyncio.gather(run(vid_job, "first"), run(vid_job, "duplicate"))
            current = (await versions(imported["repository_id"]))[0]
            assert current["active_build_id"] == bid
            assert current["builds"][0]["sparse_config"]["avg_len"] > 0
            response = await client.post("/api/v1/search", json=payload)
            assert response.status_code == 200, response.text
            result = response.json()
            assert result["dense"] and result["sparse"] and result["fused"] and result["reranked"]
            assert result["reranker_applied"] and result["results"][0]["path"] == "client.py"
            assert all(hit["source_spans"] for hit in result["results"])
            monkeypatch.setattr(RerankerProvider, "rerank", fail_rerank)
            failed = await client.post("/api/v1/search", json=payload)
            assert failed.status_code == 502
            assert failed.json()["error"]["code"] == "RERANKER_UPSTREAM_ERROR"
            dense = await client.post("/api/v1/search", json={**payload, "mode": "dense"})
            assert dense.status_code == 200 and not dense.json()["reranker_applied"]
        finally:
            current = (await versions(imported["repository_id"]))[0]
            await delete_collection(current["builds"][0]["qdrant_collection"])


async def test_pipeline_and_http_source_guards(source_case, monkeypatch):
    request, root = source_case
    imported = await import_repository(request)
    snapshot = root / str(imported["repository_id"]) / imported["commit_sha"]
    snapshot.mkdir(parents=True)
    (snapshot / "src").mkdir()
    (snapshot / "src/client.py").write_text(
        "class Client:\n    def get(self):\n"
        "        def nested():\n            return 1\n        return nested()\n"
    )

    async def checked_out(*args, **kwargs):
        return snapshot

    monkeypatch.setattr("app.indexing.pipeline.checkout", checked_out)
    await run(imported["job_id"], "test-worker")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://test"
    ) as client:
        prefix = f"/api/v1/repositories/{imported['repository_id']}"
        assert (await client.get(prefix + "/tree")).status_code == 409
        selected = {"build_id": str(imported["build_id"])}
        tree = await client.get(prefix + "/tree", params=selected)
        assert tree.status_code == 200 and tree.json()["files"] == ["src/client.py"]
        preview = await client.get(
            prefix + "/files/content",
            params={**selected, "path": "src/client.py", "start_line": 2, "end_line": 2},
        )
        assert preview.status_code == 200 and preview.json()["content"] == "    def get(self):\n"
        assert (
            await client.get(
                prefix + "/files/content", params={**selected, "path": "../../etc/passwd"}
            )
        ).status_code == 400
        assert (
            await client.get(
                prefix + "/files/content",
                params={**selected, "path": "src/client.py", "start_line": 3, "end_line": 1},
            )
        ).status_code == 422
        assert (
            await client.get(prefix + "/tree", params={"build_id": str(uuid4())})
        ).status_code == 404
        mapping = (await client.get(prefix + "/repo-map", params=selected)).json()
        assert {s["qualified_name"] for s in mapping["symbols"]} == {
            "client",
            "client.Client",
            "client.Client.get",
            "client.Client.get.nested",
        }
        by_name = {s["qualified_name"]: s for s in mapping["symbols"]}
        assert (
            by_name["client.Client.get.nested"]["parent_symbol_id"]
            == by_name["client.Client.get"]["id"]
        )
        assert by_name["client.Client.get"]["parent_symbol_id"] == by_name["client.Client"]["id"]
        async with get_session_factory()() as db:
            build = await db.get(IndexBuild, imported["build_id"])
            assert build and build.status == "PARSED"


async def test_snapshot_publish_fenced_by_deletion(source_case, monkeypatch):
    from app.api.v1.repositories import delete_repository
    from app.indexing.lifecycle import Fenced, assert_active
    from app.ingestion.github_loader import checkout

    request, root = source_case
    imported = await import_repository(request)
    jid = imported["job_id"]
    assert await claim(jid, "worker")

    async def git(*args, **kwargs):
        directory = kwargs.get("cwd")
        if "init" in args:
            directory = Path(args[-1])
            (directory / ".git").mkdir()
            (directory / "source.py").write_text("pass\n")
        if "rev-parse" in args:
            return "a" * 40
        return ""

    monkeypatch.setattr("app.ingestion.github_loader.git", git)
    await delete_repository(imported["repository_id"])

    async def publish(temp, target):
        async with locked_job(jid) as (_, repo, _, build, job):
            assert_active(repo, build, job, "worker")
            temp.rename(target)

    with pytest.raises(Fenced):
        await checkout(request.git_url, "a" * 40, imported["repository_id"], jid, publish)
    assert not (root / str(imported["repository_id"]) / ("a" * 40)).exists()
    assert not list(root.rglob(".tmp_*"))


@pytest.mark.parametrize("endpoint", ["tree", "files/content", "repo-map"])
@pytest.mark.parametrize("selection", ["foreign_build", "foreign_version", "missing_version"])
async def test_explicit_source_not_in_repository_returns_404(source_case, endpoint, selection):
    request, _ = source_case
    target = await import_repository(request)
    other = await import_repository(
        request.model_copy(update={"git_url": request.git_url + "-other"})
    )
    try:
        if selection == "foreign_build":
            params = {"build_id": str(other["build_id"])}
        else:
            params = {
                "version_id": str(
                    other["version_id"] if selection == "foreign_version" else uuid4()
                )
            }
        if endpoint == "files/content":
            params["path"] = "source.py"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app()), base_url="http://test"
        ) as client:
            url = f"/api/v1/repositories/{target['repository_id']}/{endpoint}"
            response = await client.get(url, params=params)
            assert response.status_code == 404
            assert response.json()["error"]["code"] == "NOT_FOUND"
            unselected = await client.get(
                url, params={"path": "source.py"} if endpoint == "files/content" else {}
            )
            assert unselected.status_code == 409
            assert unselected.json()["error"]["code"] == "SOURCE_SELECTION_REQUIRED"
    finally:
        async with get_session_factory()() as db, db.begin():
            await db.execute(delete(Repository).where(Repository.id == other["repository_id"]))


@pytest_asyncio.fixture
async def vector_case(source_case, monkeypatch):
    request, root = source_case
    snapshot = root / "snapshot"
    snapshot.mkdir()
    for name in ("client", "models", "test_client"):
        (snapshot / f"{name}.py").write_text(f"def fetch_data_{name}():\n    return '{name}'\n")
    settings = get_settings()
    monkeypatch.setattr(settings, "embedding_dim", 2)
    monkeypatch.setattr(settings, "embedding_base_url", "https://embedding.test/v1")
    monkeypatch.setattr(settings, "qdrant_collection_prefix", "repolens_review_test_")

    async def checkout(*args, **kwargs):
        return snapshot

    async def embed(self, texts):
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr("app.indexing.pipeline.checkout", checkout)
    monkeypatch.setattr(EmbeddingProvider, "embed_documents", embed)
    imported = await import_repository(request)
    qdrant = AsyncQdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app()), base_url="http://test/api/v1/"
        ) as client:
            yield request, imported, settings, client, qdrant
    finally:
        try:
            for version in await versions(imported["repository_id"]):
                for build in version["builds"]:
                    await delete_collection(build["qdrant_collection"])
        finally:
            await qdrant.close()


async def test_fixed_evaluation_search_without_reranker(vector_case, monkeypatch):
    _, imported, settings, client, _ = vector_case
    await run(imported["job_id"], "parse")
    reindex_url = (
        f"repositories/{imported['repository_id']}/versions/{imported['version_id']}/reindex"
    )
    options = {"chunk_strategy": "fixed"}
    rejected = await client.post(reindex_url, json={**options, "purpose": "SERVING"})
    assert rejected.status_code == 422
    accepted = await client.post(reindex_url, json={**options, "purpose": "EVALUATION"})
    assert accepted.status_code == 202, accepted.text
    task = accepted.json()
    await run(UUID(task["job_id"]), "evaluation-worker")
    version = (await versions(imported["repository_id"]))[0]
    build = next(build for build in version["builds"] if str(build["id"]) == task["build_id"])
    assert version["active_build_id"] is None and build["status"] == "READY"
    assert build["purpose"] == "EVALUATION" and build["chunk_strategy"] == "fixed"

    monkeypatch.setattr(settings, "reranker_enabled", False)
    monkeypatch.setattr(settings, "reranker_top_n", 2)
    query = {"build_id": task["build_id"], "query": "fetch_data_client"}
    response = await client.post("search", json=query)
    assert response.status_code == 200, response.text
    result = response.json()
    assert not result["reranker_applied"] and not result["reranked"]
    assert len(result["results"]) == 2 < len(result["fused"])
    assert [hit["chunk_id"] for hit in result["results"]] == [
        hit["chunk_id"] for hit in result["fused"][:2]
    ]
    assert all(hit["symbol_id"] is None and hit["source_spans"] for hit in result["results"])


async def test_vector_payload_and_embedding_model_mismatch(vector_case, monkeypatch):
    request, _, settings, client, qdrant = vector_case
    full = await import_repository(
        request.model_copy(update={"parse_only": False, "force_reindex": True})
    )
    await run(full["job_id"], "full")
    version = (await versions(full["repository_id"]))[0]
    build = version["builds"][0]
    assert build["status"] == "READY" and version["active_build_id"] == full["build_id"]
    points, cursor = await qdrant.scroll(build["qdrant_collection"], limit=100, with_payload=True)
    assert points and cursor is None
    tests_found = set()
    symbol_names = set()
    for point in points:
        payload = point.payload
        assert payload is not None
        assert payload["repo_id"] == str(full["repository_id"])
        assert payload["version_id"] == str(full["version_id"])
        assert payload["build_id"] == str(full["build_id"])
        assert payload["path"] == payload["file_path"]
        assert payload["is_test"] is (payload["path"] == "test_client.py")
        assert payload["chunk_id"] == point.id
        tests_found.add(payload["is_test"])
        symbol_names.add(payload["symbol_name"])
    assert tests_found == {True, False}
    assert "fetch_data_test_client" in symbol_names

    monkeypatch.setattr(settings, "embedding_model", "different-model")
    response = await client.post(
        "search", json={"build_id": str(full["build_id"]), "query": "client"}
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "EMBEDDING_BUILD_MISMATCH"


@pytest.mark.parametrize("active_status", ["QUEUED", "RUNNING"])
async def test_cancel_parsed_build_with_vector_continuation(vector_case, active_status):
    request, imported, settings, client, _ = vector_case
    parsed_job = imported["job_id"]
    await run(parsed_job, "parse")
    resumed = await import_repository(request.model_copy(update={"parse_only": False}))
    build_id, vector_job = resumed["build_id"], resumed["job_id"]
    assert resumed["status"] == "PARSED" and vector_job != parsed_job
    if active_status == "RUNNING":
        assert await claim(vector_job, "vector")

    path = f"repositories/{imported['repository_id']}/builds/{build_id}/cancel"
    response = await client.post(path)
    assert response.status_code == 200 and response.json()["status"] == "CANCELLED"
    async with get_session_factory()() as db, db.begin():
        jobs = {
            job.id: job
            for job in await db.scalars(select(IndexJob).where(IndexJob.build_id == build_id))
        }
        assert {job.id: job.status for job in jobs.values()} == {
            parsed_job: "SUCCESS",
            vector_job: "CANCELLED",
        }
        assert jobs[vector_job].finished_at is not None
        # Reproduce the orphaned RUNNING task left behind by the old cancel implementation.
        jobs[vector_job].status = "RUNNING"
        jobs[vector_job].heartbeat_at = now() - timedelta(
            seconds=settings.job_stale_timeout_seconds + 1
        )

    await inspect_job(vector_job)
    async with get_session_factory()() as db:
        job = await db.get(IndexJob, vector_job)
        build = await db.get(IndexBuild, build_id)
        assert job and job.status == "CANCELLED" and job.error_message is None
        assert build and build.status == "CANCELLED" and build.error_message is None


async def test_fenced_mid_embedding_cleans_partial_collection(vector_case, monkeypatch):
    request, imported, settings, _, qdrant = vector_case
    await run(imported["job_id"], "parse")
    resumed = await import_repository(request.model_copy(update={"parse_only": False}))
    bid, jid = resumed["build_id"], resumed["job_id"]
    collection = (await versions(imported["repository_id"]))[0]["builds"][0]["qdrant_collection"]
    monkeypatch.setattr(settings, "embedding_batch_size", 1)
    progress = []

    async def embed(self, texts):
        async with get_session_factory()() as db:
            job = await db.get(IndexJob, jid)
            assert job and job.stage == "EMBEDDING"
            progress.append(job.progress)
        if len(progress) == 2:
            assert (await qdrant.count(collection, exact=True)).count == 1
            result = await cancel(imported["repository_id"], bid)
            assert result["status"] == "CANCELLED"
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(EmbeddingProvider, "embed_documents", embed)
    await run(jid, "vector")
    assert len(progress) == 2 and progress[0] == 1 < progress[1] < 99
    assert not await qdrant.collection_exists(collection)
    async with get_session_factory()() as db:
        job = await db.get(IndexJob, jid)
        assert job and job.status == "CANCELLED"


async def test_cancel_waiting_for_repository_lock_cancels_new_vector_job(vector_case):
    _, imported, _, _, _ = vector_case
    await run(imported["job_id"], "parse")
    bid, rid = imported["build_id"], imported["repository_id"]
    vector_job = uuid4()
    async with asyncio.TaskGroup() as tasks, get_session_factory()() as writer, writer.begin():
        repo = await writer.get(Repository, rid, with_for_update=True)
        assert repo
        pid = await writer.scalar(text("SELECT pg_backend_pid()"))
        cancelling = tasks.create_task(cancel(rid, bid))
        waiting = text(
            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
            "WHERE :blocker = ANY(pg_blocking_pids(pid)))"
        )
        async with get_session_factory()() as monitor, asyncio.timeout(10):
            while not await monitor.scalar(waiting, {"blocker": pid}):
                await asyncio.sleep(0.02)
        # The import path also serializes creation of a vector job on the repository lock.
        writer.add(IndexJob(id=vector_job, build_id=bid, kind="VECTOR_ONLY", stage="EMBEDDING"))

    assert cancelling.result()["status"] == "CANCELLED"
    async with get_session_factory()() as db:
        parsed = await db.get(IndexJob, imported["job_id"])
        queued = await db.get(IndexJob, vector_job)
        assert parsed and parsed.status == "SUCCESS"
        assert queued and queued.status == "CANCELLED"
