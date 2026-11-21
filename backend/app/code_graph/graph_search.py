"""Paginated symbol/relation queries and intent-driven bounded 1-hop graph expansion."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import aliased

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.db.models import CodeChunk, File, Symbol, SymbolEdge
from app.db.session import get_session_factory

RelationQueryKind = Literal["callers", "callees", "references", "tests"]


class SymbolSummary(BaseModel):
    id: UUID
    build_id: UUID
    file_id: UUID
    parent_symbol_id: UUID | None
    path: str
    kind: str
    name: str
    qualified_name: str
    signature: str
    docstring: str | None
    start_line: int
    end_line: int
    is_exported: bool


class SymbolDetail(SymbolSummary):
    callers_count: int
    callees_count: int
    references_count: int
    tests_count: int


class RelationEdgeItem(BaseModel):
    edge_id: UUID
    relation_type: str
    target_name: str
    resolution_status: str
    resolution_method: str
    heuristic_weight: float
    evidence_file_path: str
    start_line: int
    peer_symbol_id: UUID | None
    peer_name: str | None
    peer_qualified_name: str | None
    peer_kind: str | None
    peer_file_path: str | None
    peer_start_line: int | None
    peer_end_line: int | None


class RelationPage(BaseModel):
    build_id: UUID
    symbol_id: UUID
    relation_kind: RelationQueryKind
    items: list[RelationEdgeItem]
    total_count: int
    page: int
    page_size: int
    truncated: bool


class GraphExpandedEvidence(BaseModel):
    chunk_id: UUID
    path: str
    symbol_id: UUID
    qualified_name: str
    chunk_type: str
    source_spans: list[list[int]]
    content: str
    chunk_metadata: dict[str, object]
    via_seed_symbol_id: UUID
    relation_type: str
    direction: Literal["outgoing", "incoming"]
    resolution_status: str
    resolution_method: str
    heuristic_weight: float


INTENT_PRIORITY: dict[str, dict[tuple[str, str], float]] = {
    "CALL_FLOW": {
        ("outgoing", "CALLS"): 1.0,
        ("outgoing", "INHERITS"): 0.85,
        ("incoming", "CALLS"): 0.65,
        ("outgoing", "REFERENCES"): 0.50,
    },
    "IMPACT_ANALYSIS": {
        ("incoming", "CALLS"): 1.0,
        ("incoming", "REFERENCES"): 0.90,
        ("incoming", "TESTS"): 0.85,
        ("incoming", "INHERITS"): 0.80,
        ("outgoing", "CALLS"): 0.40,
    },
    "TEST_DISCOVERY": {
        ("incoming", "TESTS"): 1.0,
        ("incoming", "CALLS"): 0.80,
        ("incoming", "REFERENCES"): 0.65,
    },
    "ARCHITECTURE": {
        ("outgoing", "INHERITS"): 0.95,
        ("incoming", "INHERITS"): 0.95,
        ("outgoing", "CALLS"): 0.85,
        ("incoming", "CALLS"): 0.85,
        ("outgoing", "IMPORTS_SYMBOL"): 0.65,
    },
}

DEFAULT_PRIORITY: dict[tuple[str, str], float] = {
    ("outgoing", "CALLS"): 1.0,
    ("outgoing", "INHERITS"): 0.85,
    ("incoming", "CALLS"): 0.80,
    ("outgoing", "REFERENCES"): 0.65,
    ("incoming", "REFERENCES"): 0.60,
    ("incoming", "INHERITS"): 0.60,
    ("outgoing", "IMPORTS_SYMBOL"): 0.50,
}


async def query_symbols(
    build_id: UUID,
    *,
    query: str | None = None,
    kind: str | None = None,
    path: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[SymbolSummary], int]:
    """Search symbols within one build, prioritizing exact and suffix matches."""
    async with get_session_factory()() as db:
        filters = [Symbol.build_id == build_id]
        if kind:
            filters.append(Symbol.kind == kind)
        if path:
            filters.append(File.path == path)
        if query:
            term = query.strip()
            filters.append(
                or_(
                    Symbol.qualified_name.ilike(f"%{term}%"),
                    Symbol.name.ilike(f"%{term}%"),
                )
            )
            rank_expr = case(
                (func.lower(Symbol.qualified_name) == term.lower(), 0),
                (func.lower(Symbol.name) == term.lower(), 1),
                (Symbol.qualified_name.ilike(f"%.{term}"), 2),
                else_=3,
            )
            order = (rank_expr, File.path, Symbol.start_line)
        else:
            order = (File.path, Symbol.start_line)

        total = int(
            await db.scalar(
                select(func.count())
                .select_from(Symbol)
                .join(File, File.id == Symbol.file_id)
                .where(*filters)
            )
            or 0
        )
        rows = (
            await db.execute(
                select(Symbol, File.path)
                .join(File, File.id == Symbol.file_id)
                .where(*filters)
                .order_by(*order)
                .offset(offset)
                .limit(limit)
            )
        ).all()

    return (
        [
            SymbolSummary(
                id=sym.id,
                build_id=sym.build_id,
                file_id=sym.file_id,
                parent_symbol_id=sym.parent_symbol_id,
                path=file_path,
                kind=sym.kind,
                name=sym.name,
                qualified_name=sym.qualified_name,
                signature=sym.signature,
                docstring=sym.docstring,
                start_line=sym.start_line,
                end_line=sym.end_line,
                is_exported=sym.is_exported,
            )
            for sym, file_path in rows
        ],
        total,
    )


async def get_symbol_detail(build_id: UUID, symbol_id: UUID) -> SymbolDetail:
    async with get_session_factory()() as db:
        row = (
            await db.execute(
                select(Symbol, File.path)
                .join(File, File.id == Symbol.file_id)
                .where(Symbol.build_id == build_id, Symbol.id == symbol_id)
            )
        ).first()
        if row is None:
            raise AppError("NOT_FOUND", "Symbol not found.", 404)
        sym, file_path = row
        callers = int(
            await db.scalar(
                select(func.count())
                .select_from(SymbolEdge)
                .where(
                    SymbolEdge.build_id == build_id,
                    SymbolEdge.target_symbol_id == symbol_id,
                    SymbolEdge.relation_type == "CALLS",
                )
            )
            or 0
        )
        callees = int(
            await db.scalar(
                select(func.count())
                .select_from(SymbolEdge)
                .where(
                    SymbolEdge.build_id == build_id,
                    SymbolEdge.source_symbol_id == symbol_id,
                    SymbolEdge.relation_type == "CALLS",
                )
            )
            or 0
        )
        refs = int(
            await db.scalar(
                select(func.count())
                .select_from(SymbolEdge)
                .where(
                    SymbolEdge.build_id == build_id,
                    SymbolEdge.target_symbol_id == symbol_id,
                    SymbolEdge.relation_type.in_(
                        ["REFERENCES", "IMPORTS_SYMBOL", "INHERITS", "CALLS", "TESTS"]
                    ),
                )
            )
            or 0
        )
        tests = int(
            await db.scalar(
                select(func.count())
                .select_from(SymbolEdge)
                .where(
                    SymbolEdge.build_id == build_id,
                    SymbolEdge.target_symbol_id == symbol_id,
                    SymbolEdge.relation_type == "TESTS",
                )
            )
            or 0
        )

    return SymbolDetail(
        id=sym.id,
        build_id=sym.build_id,
        file_id=sym.file_id,
        parent_symbol_id=sym.parent_symbol_id,
        path=file_path,
        kind=sym.kind,
        name=sym.name,
        qualified_name=sym.qualified_name,
        signature=sym.signature,
        docstring=sym.docstring,
        start_line=sym.start_line,
        end_line=sym.end_line,
        is_exported=sym.is_exported,
        callers_count=callers,
        callees_count=callees,
        references_count=refs,
        tests_count=tests,
    )


async def query_symbol_relations(
    build_id: UUID,
    symbol_id: UUID,
    relation_kind: RelationQueryKind,
    *,
    page: int = 1,
    page_size: int | None = None,
) -> RelationPage:
    """Return one page of symbol relations sorted by heuristic_weight DESC, path ASC."""
    settings = get_settings()
    limit = min(page_size or settings.relation_page_limit, settings.relation_page_limit)
    offset = (max(1, page) - 1) * limit

    evidence_file = aliased(File)
    peer_sym = aliased(Symbol)
    peer_file = aliased(File)

    async with get_session_factory()() as db:
        exists = await db.scalar(
            select(Symbol.id).where(Symbol.build_id == build_id, Symbol.id == symbol_id)
        )
        if exists is None:
            raise AppError("NOT_FOUND", "Symbol not found.", 404)

        if relation_kind == "callers":
            predicate = (
                SymbolEdge.build_id == build_id,
                SymbolEdge.target_symbol_id == symbol_id,
                SymbolEdge.relation_type == "CALLS",
            )
            peer_join = SymbolEdge.source_symbol_id == peer_sym.id
        elif relation_kind == "callees":
            predicate = (
                SymbolEdge.build_id == build_id,
                SymbolEdge.source_symbol_id == symbol_id,
                SymbolEdge.relation_type == "CALLS",
            )
            peer_join = SymbolEdge.target_symbol_id == peer_sym.id
        elif relation_kind == "tests":
            predicate = (
                SymbolEdge.build_id == build_id,
                SymbolEdge.target_symbol_id == symbol_id,
                SymbolEdge.relation_type == "TESTS",
            )
            peer_join = SymbolEdge.source_symbol_id == peer_sym.id
        else:
            predicate = (
                SymbolEdge.build_id == build_id,
                SymbolEdge.target_symbol_id == symbol_id,
                SymbolEdge.relation_type.in_(
                    ["REFERENCES", "IMPORTS_SYMBOL", "INHERITS", "CALLS", "TESTS"]
                ),
            )
            peer_join = SymbolEdge.source_symbol_id == peer_sym.id

        total_count = int(
            await db.scalar(select(func.count()).select_from(SymbolEdge).where(*predicate)) or 0
        )
        rows = (
            await db.execute(
                select(SymbolEdge, evidence_file.path, peer_sym, peer_file.path)
                .join(evidence_file, evidence_file.id == SymbolEdge.evidence_file_id)
                .outerjoin(peer_sym, peer_join)
                .outerjoin(peer_file, peer_file.id == peer_sym.file_id)
                .where(*predicate)
                .order_by(
                    SymbolEdge.heuristic_weight.desc(),
                    evidence_file.path.asc(),
                    SymbolEdge.start_line.asc(),
                    SymbolEdge.id.asc(),
                )
                .offset(offset)
                .limit(limit)
            )
        ).all()

    items = [
        RelationEdgeItem(
            edge_id=edge.id,
            relation_type=edge.relation_type,
            target_name=edge.target_name,
            resolution_status=edge.resolution_status,
            resolution_method=edge.resolution_method,
            heuristic_weight=edge.heuristic_weight,
            evidence_file_path=ev_path,
            start_line=edge.start_line,
            peer_symbol_id=peer.id if peer else None,
            peer_name=peer.name if peer else None,
            peer_qualified_name=peer.qualified_name if peer else None,
            peer_kind=peer.kind if peer else None,
            peer_file_path=p_path,
            peer_start_line=peer.start_line if peer else None,
            peer_end_line=peer.end_line if peer else None,
        )
        for edge, ev_path, peer, p_path in rows
    ]
    return RelationPage(
        build_id=build_id,
        symbol_id=symbol_id,
        relation_kind=relation_kind,
        items=items,
        total_count=total_count,
        page=max(1, page),
        page_size=limit,
        truncated=(offset + len(items)) < total_count,
    )


async def expand_from_seeds(
    build_id: UUID,
    seed_symbol_ids: list[UUID],
    *,
    intent: str = "CODE_QA",
    exclude_chunk_ids: set[UUID] | None = None,
    max_seeds: int | None = None,
    max_neighbors: int | None = None,
    include_tests: bool = True,
    only_tests: bool = False,
) -> list[GraphExpandedEvidence]:
    """Bounded 1-hop intent-driven graph expansion preserving edge provenance."""
    settings = get_settings()
    seed_limit = max_seeds if max_seeds is not None else settings.graph_max_seeds
    neighbor_limit = max_neighbors if max_neighbors is not None else settings.graph_max_neighbors
    excluded_chunks = exclude_chunk_ids or set()

    seeds: list[UUID] = []
    for sid in seed_symbol_ids:
        if sid not in seeds:
            seeds.append(sid)
        if len(seeds) >= seed_limit:
            break
    if not seeds:
        return []

    priorities = INTENT_PRIORITY.get(intent.upper(), DEFAULT_PRIORITY)
    seed_rank = {sid: idx for idx, sid in enumerate(seeds)}

    async with get_session_factory()() as db:
        edges = (
            await db.scalars(
                select(SymbolEdge).where(
                    SymbolEdge.build_id == build_id,
                    SymbolEdge.target_symbol_id.is_not(None),
                    SymbolEdge.resolution_status.in_(["RESOLVED", "CANDIDATE"]),
                    SymbolEdge.heuristic_weight > 0.0,
                    or_(
                        SymbolEdge.source_symbol_id.in_(seeds),
                        SymbolEdge.target_symbol_id.in_(seeds),
                    ),
                )
            )
        ).all()

        # Score best edge per unique neighbor symbol.
        best_by_neighbor: dict[
            UUID, tuple[float, UUID, SymbolEdge, Literal["outgoing", "incoming"]]
        ] = {}
        seed_set = set(seeds)
        for edge in edges:
            if edge.target_symbol_id is None:
                continue
            candidates: list[tuple[UUID, UUID, Literal["outgoing", "incoming"]]] = []
            if edge.source_symbol_id in seed_set and edge.target_symbol_id not in seed_set:
                candidates.append((edge.source_symbol_id, edge.target_symbol_id, "outgoing"))
            if edge.target_symbol_id in seed_set and edge.source_symbol_id not in seed_set:
                candidates.append((edge.target_symbol_id, edge.source_symbol_id, "incoming"))
            for seed_id, neighbor_id, direction in candidates:
                p_weight = priorities.get((direction, edge.relation_type), 0.25)
                score = p_weight * edge.heuristic_weight / (1.0 + 0.15 * seed_rank[seed_id])
                prev = best_by_neighbor.get(neighbor_id)
                if prev is None or score > prev[0]:
                    best_by_neighbor[neighbor_id] = (score, seed_id, edge, direction)

        if not best_by_neighbor:
            return []

        neighbor_query = (
            select(Symbol, File.path, File.is_test)
            .join(File, File.id == Symbol.file_id)
            .where(Symbol.build_id == build_id, Symbol.id.in_(best_by_neighbor))
        )
        if only_tests:
            neighbor_query = neighbor_query.where(File.is_test.is_(True))
        elif not include_tests:
            neighbor_query = neighbor_query.where(File.is_test.is_(False))
        sym_rows = (await db.execute(neighbor_query)).all()
        sym_info = {sym.id: (sym, path, is_test) for sym, path, is_test in sym_rows}

        # Skip module summaries and downweight test neighbors unless TEST_DISCOVERY.
        scored_neighbors: list[
            tuple[float, UUID, UUID, SymbolEdge, Literal["outgoing", "incoming"]]
        ] = []
        for nid, (score, seed_id, edge, direction) in best_by_neighbor.items():
            info = sym_info.get(nid)
            if info is None:
                continue
            sym, _, is_test = info
            if sym.kind == "module":
                continue
            adj = score
            if intent.upper() == "TEST_DISCOVERY":
                adj *= 1.3 if is_test else 0.4
            elif is_test and intent.upper() != "IMPACT_ANALYSIS":
                adj *= 0.35
            scored_neighbors.append((adj, nid, seed_id, edge, direction))

        scored_neighbors.sort(
            key=lambda item: (-item[0], sym_info[item[1]][1], sym_info[item[1]][0].start_line)
        )
        selected = scored_neighbors[:neighbor_limit]
        if not selected:
            return []

        selected_ids = [item[1] for item in selected]
        chunk_rows = (
            await db.execute(
                select(CodeChunk, File.path)
                .join(File, File.id == CodeChunk.file_id)
                .where(CodeChunk.build_id == build_id, CodeChunk.symbol_id.in_(selected_ids))
                .order_by(CodeChunk.start_line.asc(), CodeChunk.id.asc())
            )
        ).all()

    chunks_by_symbol: dict[UUID, list[tuple[CodeChunk, str]]] = {}
    for chunk, path in chunk_rows:
        if chunk.symbol_id is not None and chunk.id not in excluded_chunks:
            chunks_by_symbol.setdefault(chunk.symbol_id, []).append((chunk, path))

    expanded: list[GraphExpandedEvidence] = []
    for _, nid, seed_id, edge, direction in selected:
        sym, _, _ = sym_info[nid]
        sym_chunks = chunks_by_symbol.get(nid)
        if not sym_chunks:
            continue
        # Prefer full definition chunks (`function`, `method`, `function_part`, `class_summary`).
        chunk, path = sym_chunks[0]
        expanded.append(
            GraphExpandedEvidence(
                chunk_id=chunk.id,
                path=path,
                symbol_id=nid,
                qualified_name=sym.qualified_name,
                chunk_type=chunk.chunk_type,
                source_spans=chunk.source_spans,
                content=chunk.content,
                chunk_metadata=dict(chunk.chunk_metadata or {}),
                via_seed_symbol_id=seed_id,
                relation_type=edge.relation_type,
                direction=direction,
                resolution_status=edge.resolution_status,
                resolution_method=edge.resolution_method,
                heuristic_weight=edge.heuristic_weight,
            )
        )
    return expanded
