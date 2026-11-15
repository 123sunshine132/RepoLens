from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete

from app.api.v1.repositories import ImportRequest, import_repository
from app.core.config import get_settings
from app.db.models import IndexBuild, Repository
from app.db.session import close_engine, get_session_factory
from app.indexing.lifecycle import claim, locked_job
from app.indexing.pipeline import run
from app.main import create_app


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
    request = ImportRequest(git_url=f"https://github.com/phase1-test/{repo_name}")
    try:
        yield request, tmp_path
    finally:
        async with get_session_factory()() as db, db.begin():
            await db.execute(delete(Repository).where(Repository.name == repo_name))
        await close_engine()


async def test_concurrent_import_reuses_version_and_job(source_case):
    import asyncio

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
