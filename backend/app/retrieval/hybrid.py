"""Retrieve ranked source evidence from one ready build, with optional graph expansion."""

import asyncio
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, Field, StringConstraints
from qdrant_client import AsyncQdrantClient, models
from qdrant_client.http.exceptions import ApiException
from sqlalchemy import select
from sqlalchemy.orm import aliased

from app.code_graph.graph_search import GraphExpandedEvidence, expand_from_seeds
from app.core.config import Settings, get_settings
from app.core.exceptions import AppError
from app.db.models import CodeChunk, File, IndexBuild, Repository, RepositoryVersion, Symbol
from app.db.session import get_session_factory
from app.indexing.vectors import DENSE, SPARSE
from app.ingestion.github_loader import safe_path
from app.parser.python_parser import parse
from app.providers.remote import EmbeddingProvider, RerankerProvider
from app.providers.sparse import encoder_for
from app.retrieval.context_builder import ContextPack, RawEvidenceCandidate, build_context_pack


class SearchRequest(BaseModel):
    build_id: UUID
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4096)]
    mode: Literal["dense", "hybrid"] = "hybrid"
    top_k: Annotated[int | None, Field(default=None, ge=1, le=50)] = None
    include_tests: bool = True
    only_tests: bool = False
    build_context: bool = False
    expand_graph: bool = False
    max_context_chunks: Annotated[int | None, Field(default=None, ge=1, le=20)] = None
    intent: str = "CODE_QA"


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
    graph_expanded: list[GraphExpandedEvidence] = Field(default_factory=list)
    baseline_context_pack: ContextPack | None = None
    context_pack: ContextPack | None = None


async def load_build_context(build_id: UUID) -> tuple[IndexBuild, RepositoryVersion]:
    async with get_session_factory()() as db:
        row = (
            await db.execute(
                select(IndexBuild, RepositoryVersion)
                .join(RepositoryVersion, RepositoryVersion.id == IndexBuild.version_id)
                .join(Repository, Repository.id == RepositoryVersion.repository_id)
                .where(IndexBuild.id == build_id, Repository.status == "ACTIVE")
            )
        ).first()
    if row is None:
        raise AppError("NOT_FOUND", "Build not found.", 404)
    build, version = row
    if build.status != "READY":
        raise AppError("BUILD_NOT_READY", "Build has no verified vector index.", 409)
    return build, version


async def load_build(build_id: UUID) -> IndexBuild:
    build, _ = await load_build_context(build_id)
    return build


def ranked(points: list[models.ScoredPoint]) -> list[RankedHit]:
    return [
        RankedHit(chunk_id=UUID(str(point.id)), rank=rank, score=point.score)
        for rank, point in enumerate(points, 1)
    ]


def _build_qdrant_filter(*, include_tests: bool, only_tests: bool) -> models.Filter | None:
    if only_tests:
        return models.Filter(
            must=[models.FieldCondition(key="is_test", match=models.MatchValue(value=True))]
        )
    if not include_tests:
        return models.Filter(
            must=[models.FieldCondition(key="is_test", match=models.MatchValue(value=False))]
        )
    return None


async def retrieve(
    qdrant: AsyncQdrantClient,
    collection: str,
    dense: list[float],
    sparse: models.SparseVector | None,
    settings: Settings,
    *,
    include_debug: bool = True,
    query_filter: models.Filter | None = None,
) -> tuple[list[RankedHit], list[RankedHit], list[RankedHit]]:
    if sparse is None:
        kwargs: dict[str, Any] = {
            "query": dense,
            "using": DENSE,
            "limit": settings.dense_top_k,
            "with_payload": False,
        }
        if query_filter is not None:
            kwargs["query_filter"] = query_filter
        response = await qdrant.query_points(collection, **kwargs)
        return ranked(response.points), [], []

    prefetch = [
        models.Prefetch(
            query=dense,
            using=DENSE,
            limit=settings.dense_top_k,
            filter=query_filter,
        )
    ]
    if sparse.indices:
        prefetch.append(
            models.Prefetch(
                query=sparse,
                using=SPARSE,
                limit=settings.bm25_top_k,
                filter=query_filter,
            )
        )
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
        models.QueryRequest(
            query=route.query,
            using=route.using,
            limit=route.limit,
            filter=query_filter,
        )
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
            dict(chunk.chunk_metadata or {}),
        )
        for chunk, path, symbol in records
    }


def _snapshot_class_headers(snapshot_root: Path, path: str) -> dict[int, list[int]]:
    """Key declaration spans by the indexed byte offset, which can start at a decorator."""
    try:
        source = safe_path(snapshot_root, path).read_bytes()
        symbols, _, _ = parse(source, path)
    except (AppError, OSError, UnicodeError):
        return {}
    headers: dict[int, list[int]] = {}
    for symbol in symbols:
        if symbol.kind == "class":
            start_line = symbol.declaration.start_point.row + 1
            end_line = start_line + symbol.signature.count("\n")
            headers[symbol.node.start_byte] = [start_line, end_line]
    return headers


async def load_method_class_headers(
    build_id: UUID, symbol_ids: set[UUID], snapshot_root: Path | None
) -> dict[UUID, list[int]]:
    """Look up each method's actual parent class declaration in the indexed snapshot."""
    if not symbol_ids or snapshot_root is None:
        return {}
    parent_sym = aliased(Symbol)
    async with get_session_factory()() as db:
        rows = (
            await db.execute(
                select(Symbol.id, File.path, parent_sym.start_byte)
                .join(parent_sym, Symbol.parent_symbol_id == parent_sym.id)
                .join(File, File.id == parent_sym.file_id)
                .where(
                    Symbol.build_id == build_id,
                    Symbol.id.in_(symbol_ids),
                    Symbol.kind == "method",
                    parent_sym.kind == "class",
                )
            )
        ).all()
    file_headers: dict[str, dict[int, list[int]]] = {}
    headers: dict[UUID, list[int]] = {}
    for sym_id, path, cls_start_byte in rows:
        if path not in file_headers:
            file_headers[path] = await asyncio.to_thread(
                _snapshot_class_headers, snapshot_root, path
            )
        header = file_headers[path].get(cls_start_byte)
        if header is not None:
            headers[sym_id] = header
    return headers


def resolve_snapshot_dir(version: RepositoryVersion) -> Path | None:
    if version.snapshot_status != "READY":
        return None
    try:
        root = safe_path(get_settings().repo_storage_dir, version.snapshot_path)
        return root if root.is_dir() else None
    except Exception:
        return None


async def search_build(body: SearchRequest, *, include_debug: bool = True) -> SearchResponse:
    build, version = await load_build_context(body.build_id)
    settings = get_settings()
    result_limit = body.top_k or settings.reranker_top_n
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

    query_filter = _build_qdrant_filter(
        include_tests=body.include_tests, only_tests=body.only_tests
    )
    qdrant = AsyncQdrantClient(url=settings.qdrant_url, api_key=settings.qdrant_api_key, timeout=10)
    try:
        dense, sparse, fused = await retrieve(
            qdrant,
            build.qdrant_collection,
            query_vector,
            sparse_query,
            settings,
            include_debug=include_debug,
            query_filter=query_filter,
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
                result_limit,
            )
        reranked = [
            RankedHit(chunk_id=candidates[idx].chunk_id, rank=rank, score=score)
            for rank, (idx, score) in enumerate(order, 1)
        ]
    dense_rank, sparse_rank, fused_rank, reranked_rank = (
        {hit.chunk_id: hit.rank for hit in route} for route in (dense, sparse, fused, reranked)
    )
    top_hits = [
        SearchResult(
            **evidence[hit.chunk_id][0].model_dump(),
            rank=hit.rank,
            score=hit.score,
            dense_rank=dense_rank.get(hit.chunk_id),
            sparse_rank=sparse_rank.get(hit.chunk_id),
            fused_rank=fused_rank.get(hit.chunk_id),
            reranked_rank=reranked_rank.get(hit.chunk_id),
        )
        for hit in (reranked or candidates)[:result_limit]
    ]

    graph_expanded: list[GraphExpandedEvidence] = []
    baseline_context_pack: ContextPack | None = None
    context_pack: ContextPack | None = None
    if body.build_context or body.expand_graph:
        seed_symbols = [hit.symbol_id for hit in top_hits if hit.symbol_id is not None]
        if body.expand_graph:
            graph_expanded = await expand_from_seeds(
                build.id,
                seed_symbols,
                intent=body.intent,
                exclude_chunk_ids={hit.chunk_id for hit in top_hits},
                include_tests=body.include_tests,
                only_tests=body.only_tests,
            )
        all_sym_ids = set(seed_symbols) | {item.symbol_id for item in graph_expanded}
        snapshot_root = resolve_snapshot_dir(version)
        class_headers = await load_method_class_headers(build.id, all_sym_ids, snapshot_root)
        primary_source = "hybrid_rerank" if body.mode == "hybrid" else "dense_retrieval"
        base_candidates: list[RawEvidenceCandidate] = []
        for hit in top_hits:
            meta = evidence[hit.chunk_id][2]
            base_candidates.append(
                RawEvidenceCandidate(
                    chunk_id=hit.chunk_id,
                    path=hit.path,
                    symbol_id=hit.symbol_id,
                    qualified_name=hit.qualified_name,
                    chunk_type=hit.chunk_type,
                    source_spans=hit.source_spans,
                    content=hit.content,
                    source=primary_source,
                    class_header_span=class_headers.get(hit.symbol_id) if hit.symbol_id else None,
                    metadata=meta,
                )
            )
        effective_max_chunks = (
            min(body.max_context_chunks, settings.context_max_chunks)
            if body.max_context_chunks is not None
            else settings.context_max_chunks
        )
        pack_kwargs: dict[str, Any] = {
            "snapshot_root": snapshot_root,
            "max_chunks": effective_max_chunks,
        }
        if body.expand_graph:
            baseline_context_pack = build_context_pack(
                build.id,
                version.commit_sha,
                base_candidates,
                **pack_kwargs,
            )
            expanded_candidates = [
                *base_candidates,
                *[
                    RawEvidenceCandidate(
                        chunk_id=item.chunk_id,
                        path=item.path,
                        symbol_id=item.symbol_id,
                        qualified_name=item.qualified_name,
                        chunk_type=item.chunk_type,
                        source_spans=item.source_spans,
                        content=item.content,
                        source="graph_expansion",
                        resolution_method=item.resolution_method,
                        heuristic_weight=item.heuristic_weight,
                        class_header_span=class_headers.get(item.symbol_id),
                        metadata=dict(item.chunk_metadata),
                    )
                    for item in graph_expanded
                ],
            ]
            context_pack = build_context_pack(
                build.id,
                version.commit_sha,
                expanded_candidates,
                **pack_kwargs,
            )
        else:
            context_pack = build_context_pack(
                build.id,
                version.commit_sha,
                base_candidates,
                **pack_kwargs,
            )

    return SearchResponse(
        build_id=build.id,
        mode=body.mode,
        reranker_applied=bool(reranked),
        dense=dense,
        sparse=sparse,
        fused=fused,
        reranked=reranked,
        results=top_hits,
        graph_expanded=graph_expanded,
        baseline_context_pack=baseline_context_pack,
        context_pack=context_pack,
    )
