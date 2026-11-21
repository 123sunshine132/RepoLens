"""Symbol lookup and paginated code-graph relation APIs."""

from uuid import UUID

from fastapi import APIRouter, Query

from app.api.v1.repositories import resolve_source
from app.code_graph.graph_search import (
    RelationPage,
    SymbolDetail,
    SymbolSummary,
    get_symbol_detail,
    query_symbol_relations,
    query_symbols,
)
from app.core.config import get_settings
from app.core.exceptions import AppError
from app.db.session import get_session_factory

router = APIRouter()


async def _resolve_build_id(repo_id: UUID, version_id: UUID | None, build_id: UUID | None) -> UUID:
    async with get_session_factory()() as db:
        _, build, _ = await resolve_source(db, repo_id, version_id, build_id)
    if build is None:
        raise AppError("BUILD_SELECTION_REQUIRED", "Select a parsed build explicitly.", 409)
    return build.id


@router.get("/repositories/{repo_id}/symbols")
async def list_symbols(
    repo_id: UUID,
    q: str | None = None,
    kind: str | None = None,
    path: str | None = None,
    version_id: UUID | None = None,
    build_id: UUID | None = None,
    limit: int = Query(20, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> dict[str, object]:
    resolved_build = await _resolve_build_id(repo_id, version_id, build_id)
    items: list[SymbolSummary]
    items, total = await query_symbols(
        resolved_build, query=q, kind=kind, path=path, limit=limit, offset=offset
    )
    return {
        "build_id": resolved_build,
        "total_count": total,
        "limit": limit,
        "offset": offset,
        "truncated": (offset + len(items)) < total,
        "items": [item.model_dump() for item in items],
    }


@router.get("/repositories/{repo_id}/symbols/{symbol_id}", response_model=SymbolDetail)
async def symbol_detail(
    repo_id: UUID,
    symbol_id: UUID,
    version_id: UUID | None = None,
    build_id: UUID | None = None,
) -> SymbolDetail:
    resolved_build = await _resolve_build_id(repo_id, version_id, build_id)
    return await get_symbol_detail(resolved_build, symbol_id)


@router.get("/repositories/{repo_id}/symbols/{symbol_id}/callers", response_model=RelationPage)
async def symbol_callers(
    repo_id: UUID,
    symbol_id: UUID,
    version_id: UUID | None = None,
    build_id: UUID | None = None,
    page: int = Query(1, ge=1),
    page_size: int | None = Query(None, ge=1),
) -> RelationPage:
    resolved_build = await _resolve_build_id(repo_id, version_id, build_id)
    limit = min(page_size or get_settings().relation_page_limit, get_settings().relation_page_limit)
    return await query_symbol_relations(
        resolved_build, symbol_id, "callers", page=page, page_size=limit
    )


@router.get("/repositories/{repo_id}/symbols/{symbol_id}/callees", response_model=RelationPage)
async def symbol_callees(
    repo_id: UUID,
    symbol_id: UUID,
    version_id: UUID | None = None,
    build_id: UUID | None = None,
    page: int = Query(1, ge=1),
    page_size: int | None = Query(None, ge=1),
) -> RelationPage:
    resolved_build = await _resolve_build_id(repo_id, version_id, build_id)
    limit = min(page_size or get_settings().relation_page_limit, get_settings().relation_page_limit)
    return await query_symbol_relations(
        resolved_build, symbol_id, "callees", page=page, page_size=limit
    )


@router.get("/repositories/{repo_id}/symbols/{symbol_id}/references", response_model=RelationPage)
async def symbol_references(
    repo_id: UUID,
    symbol_id: UUID,
    version_id: UUID | None = None,
    build_id: UUID | None = None,
    page: int = Query(1, ge=1),
    page_size: int | None = Query(None, ge=1),
) -> RelationPage:
    resolved_build = await _resolve_build_id(repo_id, version_id, build_id)
    limit = min(page_size or get_settings().relation_page_limit, get_settings().relation_page_limit)
    return await query_symbol_relations(
        resolved_build, symbol_id, "references", page=page, page_size=limit
    )
