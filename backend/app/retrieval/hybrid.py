"""Retrieve ranked source evidence from one ready build."""

import asyncio
from typing import Annotated, Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, StringConstraints
from qdrant_client import AsyncQdrantClient, models
from qdrant_client.http.exceptions import ApiException
from sqlalchemy import select

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError
from app.db.models import CodeChunk, File, IndexBuild, Repository, RepositoryVersion, Symbol
from app.db.session import get_session_factory
from app.indexing.vectors import DENSE, SPARSE
from app.providers.remote import EmbeddingProvider, RerankerProvider
from app.providers.sparse import encoder_for


class SearchRequest(BaseModel):
    build_id: UUID
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4096)]
    mode: Literal["dense", "hybrid"] = "hybrid"


class RankedHit(BaseModel):
    chunk_id: UUID
    rank: int
    score: float


class Evidence(BaseModel):
    chunk_id: UUID
    path: str
    symbol_id: UUID | None
    qualified_name: str | None
    chunk_type: str
    source_spans: list[list[int]]
    content: str


class SearchResult(Evidence):
    rank: int
    score: float
    dense_rank: int | None
    sparse_rank: int | None
    fused_rank: int | None
    reranked_rank: int | None


class SearchResponse(BaseModel):
    build_id: UUID
    mode: Literal["dense", "hybrid"]
    reranker_applied: bool
    dense: list[RankedHit]
    sparse: list[RankedHit]
    fused: list[RankedHit]
    reranked: list[RankedHit]
    results: list[SearchResult]


async def load_build(build_id: UUID) -> IndexBuild:
    async with get_session_factory()() as db:
        build = await db.scalar(
            select(IndexBuild)
            .join(RepositoryVersion, RepositoryVersion.id == IndexBuild.version_id)
            .join(Repository, Repository.id == RepositoryVersion.repository_id)
            .where(IndexBuild.id == build_id, Repository.status == "ACTIVE")
        )
    if build is None:
        raise AppError("NOT_FOUND", "Build not found.", 404)
    if build.status != "READY":
        raise AppError("BUILD_NOT_READY", "Build has no verified vector index.", 409)
    return build


def ranked(points: list[models.ScoredPoint]) -> list[RankedHit]:
    return [
        RankedHit(chunk_id=UUID(str(point.id)), rank=rank, score=point.score)
        for rank, point in enumerate(points, 1)
    ]


async def retrieve(
    qdrant: AsyncQdrantClient,
    collection: str,
    dense: list[float],
    sparse: models.SparseVector | None,
    settings: Settings,
    *,
    include_debug: bool = True,
) -> tuple[list[RankedHit], list[RankedHit], list[RankedHit]]:
    if sparse is None:
        response = await qdrant.query_points(
            collection, query=dense, using=DENSE, limit=settings.dense_top_k, with_payload=False
        )
        return ranked(response.points), [], []

    prefetch = [models.Prefetch(query=dense, using=DENSE, limit=settings.dense_top_k)]
    if sparse.indices:
        prefetch.append(models.Prefetch(query=sparse, using=SPARSE, limit=settings.bm25_top_k))
    fusion = models.FusionQuery(fusion=models.Fusion.RRF)
    if not include_debug:
        response = await qdrant.query_points(
            collection,
            prefetch=prefetch,
            query=fusion,
            limit=settings.fusion_top_k,
            with_payload=False,
        )
        return [], [], ranked(response.points)

    requests = [
        models.QueryRequest(query=route.query, using=route.using, limit=route.limit)
        for route in prefetch
    ]
    requests.append(
        models.QueryRequest(prefetch=prefetch, query=fusion, limit=settings.fusion_top_k)
    )
    responses = await qdrant.query_batch_points(collection, requests)
    return (
        ranked(responses[0].points),
        ranked(responses[1].points) if sparse.indices else [],
        ranked(responses[-1].points),
    )


async def fetch_evidence(build_id: UUID, ids: set[UUID]):
    if not ids:
        return {}
    async with get_session_factory()() as db:
        records = (
            await db.execute(
                select(CodeChunk, File.path, Symbol.qualified_name)
                .join(File, File.id == CodeChunk.file_id)
                .outerjoin(Symbol, Symbol.id == CodeChunk.symbol_id)
                .where(CodeChunk.build_id == build_id, CodeChunk.id.in_(ids))
            )
        ).all()
    if len(records) != len(ids):
        raise AppError("VECTOR_EVIDENCE_MISMATCH", "Indexed evidence is unavailable.", 502)
    return {
        chunk.id: (
            Evidence(
                chunk_id=chunk.id,
                path=path,
                symbol_id=chunk.symbol_id,
                qualified_name=symbol,
                chunk_type=chunk.chunk_type,
                source_spans=chunk.source_spans,
                content=chunk.content,
            ),
            chunk.search_text,
        )
        for chunk, path, symbol in records
    }


async def search_build(body: SearchRequest, *, include_debug: bool = True) -> SearchResponse:
    build = await load_build(body.build_id)
    settings = get_settings()
    if (build.embedding_model, build.embedding_dim) != (
        settings.embedding_model,
        settings.embedding_dim,
    ):
        raise AppError("EMBEDDING_BUILD_MISMATCH", "Build uses a different embedding model.", 409)
    async with httpx.AsyncClient(timeout=settings.embedding_timeout) as http:
        query_vector = await EmbeddingProvider(settings, http).embed_query(body.query)
    sparse_query = None
    if body.mode == "hybrid":
        try:
            sparse_query = await asyncio.to_thread(
                lambda: encoder_for(build.sparse_config).encode_query(body.query)
            )
        except (KeyError, TypeError, ValueError):
            raise AppError(
                "SPARSE_CONFIG_INVALID", "Build sparse configuration is invalid.", 409
            ) from None

    qdrant = AsyncQdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key, timeout=10)
    try:
        dense, sparse, fused = await retrieve(
            qdrant,
            build.qdrant_collection,
            query_vector,
            sparse_query,
            settings,
            include_debug=include_debug,
        )
    except ApiException:
        raise AppError("VECTOR_SEARCH_FAILED", "Vector retrieval failed.", 502) from None
    finally:
        await qdrant.close()

    candidates = fused if body.mode == "hybrid" else dense
    evidence = await fetch_evidence(build.id, {hit.chunk_id for hit in candidates})
    reranked = []
    if body.mode == "hybrid" and settings.reranker_enabled and candidates:
        async with httpx.AsyncClient(timeout=settings.reranker_timeout) as http:
            order = await RerankerProvider(settings, http).rerank(
                body.query,
                [evidence[hit.chunk_id][1] for hit in candidates],
                settings.reranker_top_n,
            )
        reranked = [
            RankedHit(chunk_id=candidates[idx].chunk_id, rank=rank, score=score)
            for rank, (idx, score) in enumerate(order, 1)
        ]
    dense_rank, sparse_rank, fused_rank, reranked_rank = (
        {hit.chunk_id: hit.rank for hit in route} for route in (dense, sparse, fused, reranked)
    )
    return SearchResponse(
        build_id=build.id,
        mode=body.mode,
        reranker_applied=bool(reranked),
        dense=dense,
        sparse=sparse,
        fused=fused,
        reranked=reranked,
        results=[
            SearchResult(
                **evidence[hit.chunk_id][0].model_dump(),
                rank=hit.rank,
                score=hit.score,
                dense_rank=dense_rank.get(hit.chunk_id),
                sparse_rank=sparse_rank.get(hit.chunk_id),
                fused_rank=fused_rank.get(hit.chunk_id),
                reranked_rank=reranked_rank.get(hit.chunk_id),
            )
            for hit in (reranked or candidates)[: settings.reranker_top_n]
        ],
    )
