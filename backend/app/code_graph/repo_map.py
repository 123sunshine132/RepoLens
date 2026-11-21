"""NetworkX PageRank and Personalized PageRank RepoMap under a hard token budget."""

from collections import defaultdict
from uuid import UUID

import networkx as nx
from pydantic import BaseModel
from sqlalchemy import select

from app.core.config import get_settings
from app.db.models import File, Symbol, SymbolEdge
from app.db.session import get_session_factory
from app.indexing.chunker import count_tokens


class RepoMapSymbol(BaseModel):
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
    start_byte: int
    end_byte: int
    is_exported: bool
    code_hash: str
    pagerank_score: float


class RepoMapResult(BaseModel):
    version_id: UUID
    build_id: UUID
    kind: str = "pagerank"
    token_count: int
    token_budget: int
    truncated: bool
    has_more: bool
    rendered_map: str
    symbols: list[RepoMapSymbol]


def _matches_focus(sym: Symbol, path: str, focus_terms: list[str]) -> bool:
    q_low = sym.qualified_name.lower()
    n_low = sym.name.lower()
    p_low = path.lower()
    for raw in focus_terms:
        term = raw.strip().lower()
        if not term:
            continue
        if (
            q_low == term
            or n_low == term
            or q_low.endswith(f".{term}")
            or p_low == term
            or p_low.endswith(f"/{term}")
        ):
            return True
    return False


def _pagerank_power_iteration(
    graph: nx.DiGraph,
    *,
    alpha: float = 0.85,
    personalization: dict[UUID, float] | None = None,
    max_iter: int = 100,
    tol: float = 1e-6,
) -> dict[UUID, float]:
    """Pure-Python weighted power-iteration PageRank over a NetworkX DiGraph (no SciPy required)."""
    nodes = list(graph.nodes())
    n = len(nodes)
    if n == 0:
        return {}
    if personalization is None:
        p = {node: 1.0 / n for node in nodes}
    else:
        total_p = sum(personalization.get(node, 0.0) for node in nodes)
        p = {node: personalization.get(node, 0.0) / total_p for node in nodes}

    out_weights: dict[UUID, list[tuple[UUID, float]]] = {}
    dangling: list[UUID] = []
    for node in nodes:
        edges = [
            (nbr, float(data.get("weight", 1.0)))
            for _, nbr, data in graph.out_edges(node, data=True)
            if float(data.get("weight", 1.0)) > 0.0
        ]
        total_w = sum(w for _, w in edges)
        if total_w > 0.0:
            out_weights[node] = [(nbr, w / total_w) for nbr, w in edges]
        else:
            out_weights[node] = []
            dangling.append(node)

    scores = dict(p)
    for _ in range(max_iter):
        prev = scores
        dangling_sum = alpha * sum(prev[node] for node in dangling)
        scores = {node: dangling_sum * p[node] + (1.0 - alpha) * p[node] for node in nodes}
        for node, nbrs in out_weights.items():
            share = alpha * prev[node]
            for nbr, frac in nbrs:
                scores[nbr] += share * frac
        err = sum(abs(scores[node] - prev[node]) for node in nodes)
        if err < n * tol:
            break
    return scores


def compute_pagerank_scores(
    symbols: list[tuple[Symbol, str, bool]],
    edges: list[tuple[UUID, UUID, float]],
    focus_symbols: list[str] | None = None,
) -> dict[UUID, float]:
    """Compute PageRank or Personalized PageRank over the build's symbol graph."""
    if not symbols:
        return {}
    graph = nx.DiGraph()
    sym_meta: dict[UUID, tuple[Symbol, str, bool]] = {}
    for sym, path, is_test in symbols:
        graph.add_node(sym.id)
        sym_meta[sym.id] = (sym, path, is_test)

    # Containment edges give classes/modules gentle structural weight from their members.
    for sym, _, _ in symbols:
        if sym.parent_symbol_id is not None and sym.parent_symbol_id in sym_meta:
            graph.add_edge(sym.parent_symbol_id, sym.id, weight=0.25)
            graph.add_edge(sym.id, sym.parent_symbol_id, weight=0.15)

    for src_id, dst_id, weight in edges:
        if src_id not in sym_meta or dst_id not in sym_meta or src_id == dst_id or weight <= 0:
            continue
        if graph.has_edge(src_id, dst_id):
            graph[src_id][dst_id]["weight"] += weight
        else:
            graph.add_edge(src_id, dst_id, weight=weight)

    focus_terms = [t for t in (focus_symbols or []) if t.strip()]
    matched_focus: set[UUID] = set()
    personalization: dict[UUID, float] | None = None
    if focus_terms:
        matched_focus = {
            sid
            for sid, (sym, path, _) in sym_meta.items()
            if _matches_focus(sym, path, focus_terms)
        }
        if matched_focus:
            n = len(sym_meta)
            base = 0.20 / n
            boost = 0.80 / len(matched_focus)
            personalization = {
                sid: base + (boost if sid in matched_focus else 0.0) for sid in sym_meta
            }

    if graph.number_of_edges() == 0:
        uniform = 1.0 / len(sym_meta)
        raw_scores = {
            sid: (personalization[sid] if personalization else uniform) for sid in sym_meta
        }
    else:
        raw_scores = _pagerank_power_iteration(graph, alpha=0.85, personalization=personalization)

    # Downweight test files unless explicitly focused so production architecture leads RepoMap.
    adjusted: dict[UUID, float] = {}
    for sid, score in raw_scores.items():
        _, _, is_test = sym_meta[sid]
        factor = 0.35 if (is_test and sid not in matched_focus) else 1.0
        adjusted[sid] = float(score) * factor
    return adjusted


def render_budgeted_repo_map(
    ranked_symbols: list[tuple[Symbol, str, float]],
    token_budget: int,
) -> tuple[str, int, bool]:
    """Render a compact file-grouped skeleton map strictly within token_budget."""
    header = f"# RepoMap (PageRank, budget={token_budget} tokens)"
    if not ranked_symbols:
        return header, count_tokens(header), False

    # Rank files by sum of top-5 symbol PageRank scores inside each file.
    by_file: dict[str, list[tuple[Symbol, float]]] = defaultdict(list)
    for sym, path, score in ranked_symbols:
        if sym.kind == "module":
            continue
        by_file[path].append((sym, score))

    # Fall back to module entries when a repo only has script-level modules without defs.
    if not by_file:
        for sym, path, score in ranked_symbols:
            by_file[path].append((sym, score))

    file_order = sorted(
        by_file.keys(),
        key=lambda p: (
            -sum(sc for _, sc in sorted(by_file[p], key=lambda item: -item[1])[:5]),
            p,
        ),
    )

    lines: list[str] = [header]
    truncated = False
    for path in file_order:
        file_header = f"\n## {path}"
        if count_tokens("\n".join(lines) + file_header) > token_budget:
            truncated = True
            break
        file_lines = [file_header]
        # Order definitions by PageRank desc (up to 12/file), then display in line order.
        top_syms = sorted(by_file[path], key=lambda item: (-item[1], item[0].start_line))[:12]
        top_syms.sort(key=lambda item: item[0].start_line)
        added_any = False
        for sym, _score in top_syms:
            indent = "    " if sym.kind == "method" else "  "
            sig = " ".join(sym.signature.split()) if sym.signature else f"{sym.kind} {sym.name}"
            if len(sig) > 140:
                sig = sig[:137] + "..."
            entry = f"{indent}{sig} [L{sym.start_line}-L{sym.end_line}]"
            candidate = "\n".join(lines + file_lines + [entry])
            if count_tokens(candidate) > token_budget:
                truncated = True
                break
            file_lines.append(entry)
            added_any = True
        if added_any:
            lines.extend(file_lines)
        if truncated:
            break

    rendered = "\n".join(lines)
    tokens = count_tokens(rendered)
    return rendered, tokens, truncated


async def build_repo_map(
    version_id: UUID,
    build_id: UUID,
    *,
    focus_symbols: list[str] | None = None,
    token_budget: int | None = None,
    limit: int = 200,
    offset: int = 0,
) -> RepoMapResult:
    """Load symbols & edges for one build, compute PageRank, and render budgeted RepoMap."""
    settings = get_settings()
    budget = (
        min(token_budget, settings.repo_map_token_budget)
        if token_budget is not None
        else settings.repo_map_token_budget
    )
    async with get_session_factory()() as db:
        sym_rows = (
            await db.execute(
                select(Symbol, File.path, File.is_test)
                .join(File, Symbol.file_id == File.id)
                .where(Symbol.build_id == build_id)
                .order_by(File.path, Symbol.start_byte)
            )
        ).all()
        edge_rows = (
            await db.execute(
                select(
                    SymbolEdge.source_symbol_id,
                    SymbolEdge.target_symbol_id,
                    SymbolEdge.heuristic_weight,
                ).where(
                    SymbolEdge.build_id == build_id,
                    SymbolEdge.target_symbol_id.is_not(None),
                    SymbolEdge.resolution_status.in_(["RESOLVED", "CANDIDATE"]),
                    SymbolEdge.heuristic_weight > 0.0,
                )
            )
        ).all()

    symbols_input = [(sym, path, is_test) for sym, path, is_test in sym_rows]
    edges_input = [
        (src_id, dst_id, float(weight))
        for src_id, dst_id, weight in edge_rows
        if dst_id is not None
    ]
    scores = compute_pagerank_scores(symbols_input, edges_input, focus_symbols=focus_symbols)

    ranked_all = sorted(
        [(sym, path, scores.get(sym.id, 0.0)) for sym, path, _ in symbols_input],
        key=lambda item: (-item[2], item[1], item[0].start_byte),
    )
    rendered_map, token_count, truncated = render_budgeted_repo_map(ranked_all, budget)

    page_slice = ranked_all[offset : offset + limit + 1]
    has_more = len(page_slice) > limit
    output_symbols = [
        RepoMapSymbol(
            id=sym.id,
            build_id=sym.build_id,
            file_id=sym.file_id,
            parent_symbol_id=sym.parent_symbol_id,
            path=path,
            kind=sym.kind,
            name=sym.name,
            qualified_name=sym.qualified_name,
            signature=sym.signature,
            docstring=sym.docstring,
            start_line=sym.start_line,
            end_line=sym.end_line,
            start_byte=sym.start_byte,
            end_byte=sym.end_byte,
            is_exported=sym.is_exported,
            code_hash=sym.code_hash,
            pagerank_score=round(score, 8),
        )
        for sym, path, score in page_slice[:limit]
    ]
    return RepoMapResult(
        version_id=version_id,
        build_id=build_id,
        kind="pagerank",
        token_count=token_count,
        token_budget=budget,
        truncated=truncated,
        has_more=has_more,
        rendered_map=rendered_map,
        symbols=output_symbols,
    )
