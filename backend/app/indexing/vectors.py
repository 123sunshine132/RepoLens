"""Create one verified dense and BM25 collection per build."""

import asyncio
from uuid import UUID

import httpx
from qdrant_client import AsyncQdrantClient, models
from sqlalchemy import select

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.db.models import CodeChunk, File, Symbol, now
from app.db.session import get_session_factory
from app.indexing.lifecycle import assert_active, heartbeat, locked_job
from app.providers.remote import EmbeddingProvider
from app.providers.sparse import corpus_config, encoder_for

DENSE = "dense"
SPARSE = "bm25"


async def index_vectors(job_id: UUID, wid: str) -> None:
    settings = get_settings()
    async with locked_job(job_id) as (_, repo, version, build, job):
        assert_active(repo, build, job, wid)
        repo_id, version_id = repo.id, version.id
        build_id, collection = build.id, build.qdrant_collection
        progress_start = 50 if job.kind == "FULL" else 1
        job.stage, job.progress, job.heartbeat_at = "EMBEDDING", progress_start, now()
    async with get_session_factory()() as db:
        records = (
            await db.execute(
                select(CodeChunk, File.path, File.is_test, Symbol.name, Symbol.qualified_name)
                .join(File, File.id == CodeChunk.file_id)
                .outerjoin(Symbol, Symbol.id == CodeChunk.symbol_id)
                .where(CodeChunk.build_id == build_id)
                .order_by(File.path, CodeChunk.start_line, CodeChunk.id)
            )
        ).all()
    if not records:
        raise AppError("EMPTY_BUILD", "Build contains no searchable code evidence.", 409)
    sparse_config = await asyncio.to_thread(
        corpus_config, [chunk.search_text for chunk, *_ in records]
    )
    sparse = encoder_for(sparse_config)
    qdrant = AsyncQdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key, timeout=10)
    try:
        async with httpx.AsyncClient(timeout=settings.embedding_timeout) as http:
            embedding = EmbeddingProvider(settings, http)
            async with locked_job(job_id) as (_, repo, _, build, job):
                assert_active(repo, build, job, wid)
                build.embedding_model = settings.embedding_model
                build.embedding_dim = settings.embedding_dim
                build.sparse_config = sparse_config
                created = await qdrant.create_collection(
                    collection,
                    vectors_config={
                        DENSE: models.VectorParams(
                            size=settings.embedding_dim, distance=models.Distance.COSINE
                        )
                    },
                    sparse_vectors_config={
                        SPARSE: models.SparseVectorParams(modifier=models.Modifier.IDF)
                    },
                )
                if not created:
                    raise AppError(
                        "VECTOR_COLLECTION_CREATE_FAILED", "Collection unavailable.", 502
                    )
            batch_size = settings.embedding_batch_size
            for offset in range(0, len(records), batch_size):
                await heartbeat(job_id, wid, "EMBEDDING")
                batch = records[offset : offset + batch_size]
                texts = [chunk.search_text for chunk, *_ in batch]
                dense_vectors = await embedding.embed_documents(texts)
                sparse_vectors = await asyncio.to_thread(sparse.encode_documents, texts)
                points = []
                for (chunk, path, is_test, symbol_name, qualified_name), dense, lexical in zip(
                    batch, dense_vectors, sparse_vectors, strict=True
                ):
                    vectors: dict[str, models.Vector] = {DENSE: dense}
                    if lexical.indices:
                        vectors[SPARSE] = lexical
                    points.append(
                        models.PointStruct(
                            id=str(chunk.id),
                            vector=vectors,
                            payload={
                                "build_id": str(build_id),
                                "chunk_id": str(chunk.id),
                                "file_id": str(chunk.file_id),
                                "repo_id": str(repo_id),
                                "version_id": str(version_id),
                                "path": path,
                                "file_path": path,
                                "is_test": is_test,
                                "symbol_id": str(chunk.symbol_id) if chunk.symbol_id else None,
                                "symbol_name": symbol_name,
                                "qualified_name": qualified_name,
                                "chunk_type": chunk.chunk_type,
                                "source_spans": chunk.source_spans,
                                "start_line": chunk.start_line,
                                "end_line": chunk.end_line,
                            },
                        )
                    )
                async with locked_job(job_id) as (_, repo, _, build, job):
                    assert_active(repo, build, job, wid)
                    result = await qdrant.upsert(collection, points, wait=True)
                    if result.status != models.UpdateStatus.COMPLETED:
                        raise AppError("VECTOR_WRITE_FAILED", "Vector write did not complete.", 502)
                    written = offset + len(batch)
                    job.progress = progress_start + written * (99 - progress_start) // len(records)
                    job.heartbeat_at = now()
        await heartbeat(job_id, wid, "VERIFYING")
    finally:
        await qdrant.close()
