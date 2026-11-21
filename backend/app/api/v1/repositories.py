"""Repository/build lifecycle and immutable source browsing."""

from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Query
from pydantic import BaseModel, model_validator
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.db.models import IndexBuild, IndexJob, Repository, RepositoryVersion, now
from app.db.session import get_session_factory
from app.indexing.lifecycle import dispatch
from app.ingestion.github_loader import normalize_url, resolve_ref, safe_path, source_lines

router = APIRouter()


def record(obj: Any) -> dict[str, Any]:
    return {c.key: getattr(obj, c.key) for c in obj.__table__.columns}


class ImportRequest(BaseModel):
    git_url: str
    ref: str | None = None
    force_reindex: bool = False
    parse_only: bool = False


class BuildRequest(BaseModel):
    purpose: Literal["SERVING", "EVALUATION"] = "SERVING"
    chunk_strategy: Literal["ast", "fixed"] = "ast"
    parse_only: bool = False

    @model_validator(mode="after")
    def fixed_for_evaluation(self) -> "BuildRequest":
        if self.chunk_strategy == "fixed" and self.purpose != "EVALUATION":
            raise ValueError("Fixed windows require an EVALUATION build.")
        return self


async def new_build(db, version: RepositoryVersion, options: BuildRequest | None = None):
    settings = get_settings()
    options = options or BuildRequest()
    number = await db.scalar(
        select(func.coalesce(func.max(IndexBuild.build_no), 0)).where(
            IndexBuild.version_id == version.id
        )
    )
    build_id = uuid4()
    build = IndexBuild(
        id=build_id,
        version_id=version.id,
        build_no=number + 1,
        purpose=options.purpose,
        parser_version="v1.3-phase3.5",
        chunk_strategy=options.chunk_strategy,
        qdrant_collection=f"{settings.qdrant_collection_prefix}{build_id.hex}",
        embedding_model=settings.embedding_model,
        embedding_dim=settings.embedding_dim,
    )
    db.add(build)
    await db.flush()
    job = IndexJob(
        id=uuid4(), build_id=build.id, kind="PARSE_ONLY" if options.parse_only else "FULL"
    )
    db.add(job)
    await db.flush()
    return build, job


@router.post("/repositories", status_code=202)
async def import_repository(body: ImportRequest):
    url, owner, name = normalize_url(body.git_url)
    sha, ref, default = await resolve_ref(url, body.ref)
    async with get_session_factory()() as db, db.begin():
        await db.execute(
            insert(Repository)
            .values(id=uuid4(), remote_url=url, owner=owner, name=name, default_branch=default)
            .on_conflict_do_nothing(index_elements=[Repository.remote_url])
        )
        repo = (
            await db.scalars(
                select(Repository).where(Repository.remote_url == url).with_for_update()
            )
        ).one()
        if repo.status != "ACTIVE":
            raise AppError("REPOSITORY_DELETING", "Repository deletion is in progress.", 409)
        version = await db.scalar(
            select(RepositoryVersion)
            .where(RepositoryVersion.repository_id == repo.id, RepositoryVersion.commit_sha == sha)
            .with_for_update()
        )
        if version is None:
            version = RepositoryVersion(
                id=uuid4(),
                repository_id=repo.id,
                commit_sha=sha,
                ref_name=ref,
                snapshot_path=f"{repo.id}/{sha}",
            )
            db.add(version)
            await db.flush()
        build = None
        job = None
        if not body.force_reindex:
            build = await db.scalar(
                select(IndexBuild)
                .where(
                    IndexBuild.version_id == version.id,
                    IndexBuild.purpose == "SERVING",
                    IndexBuild.status.in_(["PENDING", "BUILDING", "PARSED", "READY"]),
                )
                .order_by(IndexBuild.build_no.desc())
                .limit(1)
            )
        reused = build is not None
        dispatch_needed = not reused
        if build is None:
            build, job = await new_build(db, version, BuildRequest(parse_only=body.parse_only))
        else:
            job = await db.scalar(
                select(IndexJob)
                .where(IndexJob.build_id == build.id)
                .order_by(IndexJob.created_at.desc())
                .limit(1)
            )
            if (
                build.status == "PARSED"
                and not body.parse_only
                and (job is None or job.status not in {"QUEUED", "RUNNING"})
            ):
                job = IndexJob(id=uuid4(), build_id=build.id, kind="VECTOR_ONLY", stage="EMBEDDING")
                db.add(job)
                dispatch_needed = True
        output = {
            "repository_id": repo.id,
            "version_id": version.id,
            "build_id": build.id,
            "job_id": job.id if job else None,
            "commit_sha": sha,
            "status": build.status,
            "reused": reused,
        }
    if job and dispatch_needed:
        await dispatch(job.id)
    return output


@router.get("/repositories")
async def repositories(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    async with get_session_factory()() as db:
        return [
            record(r)
            for r in await db.scalars(
                select(Repository)
                .order_by(Repository.created_at.desc())
                .offset(offset)
                .limit(limit)
            )
        ]


@router.get("/repositories/{repo_id}")
async def repository(repo_id: UUID):
    async with get_session_factory()() as db:
        repo = await db.get(Repository, repo_id)
        if repo is None:
            raise AppError("NOT_FOUND", "Repository not found.", 404)
        return record(repo)


@router.get("/repositories/{repo_id}/versions")
async def versions(repo_id: UUID):
    await repository(repo_id)
    async with get_session_factory()() as db:
        result = []
        for version in await db.scalars(
            select(RepositoryVersion)
            .where(RepositoryVersion.repository_id == repo_id)
            .order_by(RepositoryVersion.created_at.desc())
        ):
            builds = await db.scalars(
                select(IndexBuild)
                .where(IndexBuild.version_id == version.id)
                .order_by(IndexBuild.build_no.desc())
            )
            result.append({**record(version), "builds": [record(b) for b in builds]})
        return result


@router.post("/repositories/{repo_id}/versions/{version_id}/reindex", status_code=202)
async def reindex(repo_id: UUID, version_id: UUID, body: BuildRequest | None = None):
    async with get_session_factory()() as db, db.begin():
        repo = await db.get(Repository, repo_id, with_for_update=True)
        version = await db.get(RepositoryVersion, version_id, with_for_update=True)
        if repo is None or version is None or version.repository_id != repo_id:
            raise AppError("NOT_FOUND", "Repository version not found.", 404)
        if repo.status != "ACTIVE":
            raise AppError("REPOSITORY_DELETING", "Repository deletion is in progress.", 409)
        build, job = await new_build(db, version, body)
        result = {"build_id": build.id, "job_id": job.id, "status": build.status}
    await dispatch(job.id)
    return result


@router.get("/index-jobs/{job_id}")
async def job_status(job_id: UUID):
    from worker.maintenance import inspect_job

    await inspect_job(job_id)
    async with get_session_factory()() as db:
        job = await db.get(IndexJob, job_id)
        if job is None:
            raise AppError("NOT_FOUND", "Task not found.", 404)
        build = await db.get(IndexBuild, job.build_id)
        return {**record(job), "build_status": build.status if build else None}


@router.post("/repositories/{repo_id}/builds/{build_id}/cancel")
async def cancel(repo_id: UUID, build_id: UUID):
    async with get_session_factory()() as db, db.begin():
        repo = await db.get(Repository, repo_id, with_for_update=True)
        if repo is None:
            raise AppError("NOT_FOUND", "Build not found.", 404)
        version = await db.scalar(
            select(RepositoryVersion)
            .join(IndexBuild, IndexBuild.version_id == RepositoryVersion.id)
            .where(RepositoryVersion.repository_id == repo.id, IndexBuild.id == build_id)
            .with_for_update(of=RepositoryVersion)
        )
        if version is None:
            raise AppError("NOT_FOUND", "Build not found.", 404)
        build = await db.get(IndexBuild, build_id, with_for_update=True)
        if build is None:
            raise AppError("NOT_FOUND", "Build not found.", 404)
        if build.status in {"PENDING", "BUILDING", "PARSED"}:
            build.status = "CANCELLED"
            await db.execute(
                update(IndexJob)
                .where(IndexJob.build_id == build.id, IndexJob.status.in_(["QUEUED", "RUNNING"]))
                .values(status="CANCELLED", finished_at=now())
            )
    return {"build_id": build_id, "status": build.status}


@router.delete("/repositories/{repo_id}", status_code=202)
async def delete_repository(repo_id: UUID):
    async with get_session_factory()() as db, db.begin():
        repo = await db.get(Repository, repo_id, with_for_update=True)
        if repo is None:
            raise AppError("NOT_FOUND", "Repository not found.", 404)
        repo.status = "DELETING"
        jobs = await db.scalars(
            select(IndexJob)
            .join(IndexBuild)
            .join(RepositoryVersion, RepositoryVersion.id == IndexBuild.version_id)
            .where(
                RepositoryVersion.repository_id == repo_id,
                IndexJob.status.in_(["QUEUED", "RUNNING"]),
            )
        )
        for job in jobs:
            job.status, job.finished_at = "CANCELLED", now()
            build = await db.get(IndexBuild, job.build_id)
            if build:
                build.status = "CANCELLED"
    return {"repository_id": repo_id, "status": "DELETING"}


async def resolve_source(db, repo_id: UUID, version_id: UUID | None, build_id: UUID | None):
    repo = await db.get(Repository, repo_id)
    if repo is None or repo.status != "ACTIVE":
        raise AppError("NOT_FOUND", "Repository not available.", 404)
    build = await db.get(IndexBuild, build_id) if build_id else None
    if build_id and build is None:
        raise AppError("NOT_FOUND", "Build not found.", 404)
    if build:
        if version_id is not None and version_id != build.version_id:
            raise AppError("VERSION_MISMATCH", "Build does not belong to selected version.", 404)
        version_id = build.version_id
    query = select(RepositoryVersion).where(RepositoryVersion.repository_id == repo_id)
    if version_id:
        query = query.where(RepositoryVersion.id == version_id)
    else:
        query = query.where(RepositoryVersion.active_build_id.is_not(None))
    version = await db.scalar(query.order_by(RepositoryVersion.created_at.desc()).limit(1))
    if version is None:
        if version_id is not None:
            raise AppError("NOT_FOUND", "Repository version not found.", 404)
        raise AppError("SOURCE_SELECTION_REQUIRED", "Select a version or build explicitly.", 409)
    if not build and version.active_build_id:
        build = await db.get(IndexBuild, version.active_build_id)
    if version.snapshot_status != "READY":
        raise AppError("SNAPSHOT_NOT_READY", "Source snapshot is not ready.", 409)
    root = safe_path(get_settings().repo_storage_dir, version.snapshot_path)
    return version, build, root


@router.get("/repositories/{repo_id}/tree")
async def tree(repo_id: UUID, version_id: UUID | None = None, build_id: UUID | None = None):
    async with get_session_factory()() as db:
        version, build, root = await resolve_source(db, repo_id, version_id, build_id)
        return {
            "version_id": version.id,
            "build_id": build.id if build else None,
            "files": sorted(
                p.relative_to(root).as_posix()
                for p in root.rglob("*")
                if p.is_file() and not p.is_symlink()
            ),
        }


@router.get("/repositories/{repo_id}/files/content")
async def content(
    repo_id: UUID,
    path: str,
    version_id: UUID | None = None,
    build_id: UUID | None = None,
    start_line: int = Query(1, ge=1),
    end_line: int | None = Query(None, ge=1),
):
    async with get_session_factory()() as db:
        version, build, root = await resolve_source(db, repo_id, version_id, build_id)
        target = safe_path(root, path)
        if not target.is_file() or target.is_symlink():
            raise AppError("NOT_FOUND", "File not found.", 404)
        if target.stat().st_size > get_settings().max_file_size_bytes:
            raise AppError("FILE_TOO_LARGE", "File exceeds read limit.", 413)
        try:
            lines = source_lines(target.read_bytes().decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise AppError("INVALID_ENCODING", "Source is not UTF-8.", 422) from exc
        end = len(lines) if end_line is None else min(end_line, len(lines))
        if start_line > max(1, len(lines)) or (end_line is not None and end_line < start_line):
            raise AppError("INVALID_LINE_RANGE", "Requested line range is invalid.", 422)
        return {
            "version_id": version.id,
            "build_id": build.id if build else None,
            "path": path,
            "start_line": start_line,
            "end_line": end,
            "line_count": len(lines),
            "content": "".join(lines[start_line - 1 : end]),
        }


@router.get("/repositories/{repo_id}/repo-map")
async def repo_map(
    repo_id: UUID,
    version_id: UUID | None = None,
    build_id: UUID | None = None,
    focus_symbols: Annotated[list[str] | None, Query()] = None,
    token_budget: Annotated[int | None, Query(ge=100, le=10000)] = None,
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    from app.code_graph.repo_map import build_repo_map

    async with get_session_factory()() as db:
        version, build, _ = await resolve_source(db, repo_id, version_id, build_id)
        if build is None:
            raise AppError("BUILD_SELECTION_REQUIRED", "Select a parsed build explicitly.", 409)
        vid, bid = version.id, build.id
    effective_budget = (
        min(token_budget, get_settings().repo_map_token_budget)
        if token_budget is not None
        else get_settings().repo_map_token_budget
    )
    result = await build_repo_map(
        vid,
        bid,
        focus_symbols=focus_symbols,
        token_budget=effective_budget,
        limit=limit,
        offset=offset,
    )
    return result.model_dump()
