"""Front-loaded Context Builder with exact multi-segment source_spans and hard token budget."""

from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.indexing.chunker import count_tokens
from app.ingestion.github_loader import safe_path, source_lines

EvidenceSource = Literal[
    "hybrid_rerank",
    "dense_retrieval",
    "graph_expansion",
    "tool_read_symbol",
    "tool_lookup",
    "tool_search",
]


class RawEvidenceCandidate(BaseModel):
    """Input evidence item prior to ContextPack assembly and budget enforcement."""

    chunk_id: UUID | None = None
    path: str
    symbol_id: UUID | None = None
    qualified_name: str | None = None
    chunk_type: str = "code"
    source_spans: list[list[int]]
    content: str
    source: EvidenceSource = "hybrid_rerank"
    resolution_method: str | None = None
    heuristic_weight: float | None = None
    class_header_span: list[int] | None = None
    navigational_only: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)


class ContextEvidenceItem(BaseModel):
    """Authoritative evidence entry inside ContextPack, bound to E1..Ek."""

    evidence_id: str
    chunk_id: UUID | None = None
    path: str
    symbol_id: UUID | None = None
    qualified_name: str | None = None
    chunk_type: str
    source_spans: list[list[int]]
    content: str
    rendered_text: str
    token_count: int
    source: EvidenceSource
    resolution_method: str | None = None
    heuristic_weight: float | None = None
    navigational_only: bool = False
    byte_range: list[int] | None = None
    partial_line: int | None = None


class ContextPack(BaseModel):
    """Budgeted evidence bundle shared by Evidence Assessment and Answer Generation."""

    build_id: UUID
    commit_sha: str
    token_count: int
    token_budget: int
    max_chunks: int
    items: list[ContextEvidenceItem]
    evidence_map: dict[str, ContextEvidenceItem]
    rendered_context: str


def normalize_spans(spans: list[list[int]]) -> list[list[int]]:
    """Sort and merge overlapping or immediately adjacent closed line spans."""
    cleaned = sorted(
        ([int(s), int(e)] for s, e in spans if int(s) >= 1 and int(e) >= int(s)),
        key=lambda item: (item[0], item[1]),
    )
    merged: list[list[int]] = []
    for start, end in cleaned:
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _spans_contain(outer: list[list[int]], inner: list[list[int]]) -> bool:
    for start, end in inner:
        if not any(o_start <= start and end <= o_end for o_start, o_end in outer):
            return False
    return True


def _read_file_lines(snapshot_root: Path | None, rel_path: str) -> list[str] | None:
    if snapshot_root is None:
        return None
    try:
        target = safe_path(snapshot_root, rel_path)
        if not target.is_file() or target.is_symlink():
            return None
        return source_lines(target.read_bytes().decode("utf-8"))
    except Exception:
        return None


def _render_from_spans(lines: list[str], spans: list[list[int]]) -> tuple[str, str]:
    """Return `(plain_content, line_numbered_content)` strictly from real source_spans."""
    plain_blocks: list[str] = []
    numbered_blocks: list[str] = []
    for idx, (start, end) in enumerate(spans):
        clamped_start = max(1, start)
        clamped_end = min(len(lines), end)
        if clamped_start > clamped_end:
            continue
        segment = lines[clamped_start - 1 : clamped_end]
        plain_blocks.append("".join(segment).rstrip("\n"))
        if idx > 0:
            numbered_blocks.append("# ... (omitted lines)")
        numbered_blocks.extend(
            f"L{line_no}: {text.rstrip(chr(10))}"
            for line_no, text in enumerate(segment, clamped_start)
        )
    return "\n# ...\n".join(plain_blocks), "\n".join(numbered_blocks)


def _format_numbered_fallback(content: str, spans: list[list[int]]) -> str:
    """Attach line numbers when snapshot file is unavailable (e.g. pure unit tests)."""
    raw_lines = [line.rstrip("\n") for line in source_lines(content)]
    if len(spans) == 1 and len(raw_lines) == (spans[0][1] - spans[0][0] + 1):
        return "\n".join(
            f"L{line_no}: {line}" for line_no, line in enumerate(raw_lines, spans[0][0])
        )
    total_span_lines = sum(end - start + 1 for start, end in spans)
    if total_span_lines == len(raw_lines):
        out: list[str] = []
        cursor = 0
        for idx, (start, end) in enumerate(spans):
            if idx > 0:
                out.append("# ... (omitted lines)")
            for line_no in range(start, end + 1):
                out.append(f"L{line_no}: {raw_lines[cursor]}")
                cursor += 1
        return "\n".join(out)
    return content.rstrip("\n")


def _wrap_evidence(
    evidence_id: str,
    path: str,
    symbol: str | None,
    spans: list[list[int]],
    source: str,
    resolution_method: str | None,
    navigational_only: bool,
    body_text: str,
) -> str:
    attrs = [
        f'id="{evidence_id}"',
        f'path="{path}"',
        f'symbol="{symbol or ""}"',
        f'spans="{spans}"',
        f'source="{source}"',
    ]
    if resolution_method:
        attrs.append(f'resolution_method="{resolution_method}"')
    if navigational_only:
        attrs.append('navigational_only="true"')
    return f"<evidence {' '.join(attrs)}>\n{body_text}\n</evidence>"


def _render_line_span_part(
    lines: list[str] | None,
    header_span: list[int] | None,
    body_line: int,
    raw_content: str,
    byte_range: list[int] | None,
) -> tuple[list[list[int]], str, str]:
    """Preserve partial-line slice & byte bounds while optionally prepending class header."""
    byte_tag = f" [bytes {byte_range[0]}..{byte_range[1]}]" if byte_range else ""
    body_text = raw_content.rstrip("\n")
    body_numbered = f"L{body_line}{byte_tag}: {body_text}"
    if (
        header_span
        and len(header_span) == 2
        and lines is not None
        and 1 <= header_span[0] <= header_span[1] < body_line
        and header_span[1] <= len(lines)
    ):
        h_plain, h_numbered = _render_from_spans(lines, [header_span])
        gap = header_span[1] + 1 < body_line
        plain = f"{h_plain}\n# ...\n{body_text}" if gap else f"{h_plain}\n{body_text}"
        numbered = (
            f"{h_numbered}\n# ... (omitted lines)\n{body_numbered}"
            if gap
            else f"{h_numbered}\n{body_numbered}"
        )
        # Keep header span and partial-line span distinct so byte_range maps strictly to body_line.
        return [[header_span[0], header_span[1]], [body_line, body_line]], plain, numbered
    return [[body_line, body_line]], body_text, body_numbered


def build_context_pack(
    build_id: UUID,
    commit_sha: str,
    candidates: list[RawEvidenceCandidate],
    *,
    snapshot_root: Path | None = None,
    token_budget: int | None = None,
    max_chunks: int | None = None,
) -> ContextPack:
    """Assemble a budgeted, deduplicated ContextPack with exact multi-segment source_spans.

    Preserves candidate priority order (core reranked hits -> tool hits -> graph expansion),
    prepends class declaration headers for methods without bridging omitted body lines or
    expanding partial-line byte slices, and enforces hard token and chunk budgets.
    """
    settings = get_settings()
    budget = (
        min(token_budget, settings.context_token_budget)
        if token_budget is not None
        else settings.context_token_budget
    )
    chunk_limit = (
        min(max_chunks, settings.context_max_chunks)
        if max_chunks is not None
        else settings.context_max_chunks
    )

    file_cache: dict[str, list[str] | None] = {}

    def get_lines(path: str) -> list[str] | None:
        if path not in file_cache:
            file_cache[path] = _read_file_lines(snapshot_root, path)
        return file_cache[path]

    # Pack greedily in priority order under hard token & chunk caps.
    # Merging an adjacent/overlapping chunk into an already-packed item is committed ONLY
    # when the merged pack still fits within `budget`; otherwise the original packed item
    # (and its exact `source_spans`) is preserved intact so trailing neighbors never evict
    # higher-priority core evidence.
    items: list[ContextEvidenceItem] = []
    evidence_map: dict[str, ContextEvidenceItem] = {}
    rendered_blocks: list[str] = []

    byte_slice_types = {"fixed_window", "line_span_part"}
    for raw in candidates:
        spans = normalize_spans(raw.source_spans)
        if not spans:
            continue
        lines = get_lines(raw.path) if raw.chunk_type != "fixed_window" else None
        partial_line: int | None = None
        byte_range = (
            [int(raw.metadata["start_byte"]), int(raw.metadata["end_byte"])]
            if "start_byte" in raw.metadata and "end_byte" in raw.metadata
            else None
        )

        if raw.chunk_type == "line_span_part":
            body_line = spans[0][0]
            partial_line = body_line
            spans, plain, numbered = _render_line_span_part(
                lines, raw.class_header_span, body_line, raw.content, byte_range
            )
        elif raw.chunk_type == "fixed_window":
            plain = raw.content
            numbered = _format_numbered_fallback(plain, spans)
            if byte_range is not None:
                numbered = f"# File bytes [{byte_range[0]}, {byte_range[1]})\n{numbered}"
        else:
            if raw.class_header_span and len(raw.class_header_span) == 2:
                h_start, h_end = raw.class_header_span
                if (
                    h_start >= 1
                    and h_end >= h_start
                    and lines is not None
                    and h_end <= len(lines)
                    and not _spans_contain(spans, [[h_start, h_end]])
                ):
                    spans = normalize_spans([[h_start, h_end], *spans])
            if lines is not None:
                plain, numbered = _render_from_spans(lines, spans)
            else:
                plain = raw.content
                numbered = _format_numbered_fallback(raw.content, spans)

        nav_only = bool(raw.navigational_only or raw.metadata.get("navigational_only"))

        # Check deduplication or budget-safe same-file contiguous overlap merge.
        absorbed = False
        for idx, existing in enumerate(items):
            if existing.path != raw.path:
                continue
            if existing.chunk_type in byte_slice_types or raw.chunk_type in byte_slice_types:
                if (
                    existing.chunk_type == raw.chunk_type
                    and existing.source_spans == spans
                    and byte_range is not None
                    and existing.byte_range == byte_range
                ):
                    absorbed = True
                    break
                continue
            if _spans_contain(existing.source_spans, spans):
                absorbed = True
                break
            # Only merge two single-span non-navigational chunks if they overlap or touch.
            if (
                not existing.navigational_only
                and not nav_only
                and len(existing.source_spans) == 1
                and len(spans) == 1
            ):
                e_start, e_end = existing.source_spans[0]
                n_start, n_end = spans[0]
                if max(e_start, n_start) <= min(e_end, n_end) + 1 and lines is not None:
                    combined_spans = normalize_spans([existing.source_spans[0], spans[0]])
                    combined_plain, combined_numbered = _render_from_spans(lines, combined_spans)
                    if count_tokens(combined_plain) <= min(1200, max(1, budget // 2)):
                        combined_wrapped = _wrap_evidence(
                            existing.evidence_id,
                            existing.path,
                            existing.qualified_name,
                            combined_spans,
                            existing.source,
                            existing.resolution_method,
                            existing.navigational_only,
                            combined_numbered,
                        )
                        trial_blocks = [
                            *rendered_blocks[:idx],
                            combined_wrapped,
                            *rendered_blocks[idx + 1 :],
                        ]
                        if count_tokens("\n\n".join(trial_blocks)) <= budget:
                            updated = existing.model_copy(
                                update={
                                    "source_spans": combined_spans,
                                    "content": combined_plain,
                                    "rendered_text": combined_wrapped,
                                    "token_count": count_tokens(combined_wrapped),
                                }
                            )
                            items[idx] = updated
                            evidence_map[existing.evidence_id] = updated
                            rendered_blocks[idx] = combined_wrapped
                        # Whether merged or rolled back due to pack budget, keep existing intact.
                        absorbed = True
                        break
        if absorbed or len(items) >= chunk_limit:
            continue

        eid = f"E{len(items) + 1}"
        wrapped = _wrap_evidence(
            eid,
            raw.path,
            raw.qualified_name,
            spans,
            raw.source,
            raw.resolution_method,
            nav_only,
            numbered,
        )
        candidate_context = "\n\n".join([*rendered_blocks, wrapped])
        if count_tokens(candidate_context) > budget:
            continue
        item_tokens = count_tokens(wrapped)
        item = ContextEvidenceItem(
            evidence_id=eid,
            chunk_id=raw.chunk_id,
            path=raw.path,
            symbol_id=raw.symbol_id,
            qualified_name=raw.qualified_name,
            chunk_type=raw.chunk_type,
            source_spans=spans,
            content=plain,
            rendered_text=wrapped,
            token_count=item_tokens,
            source=raw.source,
            resolution_method=raw.resolution_method,
            heuristic_weight=raw.heuristic_weight,
            navigational_only=nav_only,
            byte_range=byte_range,
            partial_line=partial_line,
        )
        items.append(item)
        evidence_map[eid] = item
        rendered_blocks.append(wrapped)

    rendered_context = "\n\n".join(rendered_blocks)
    total_tokens = count_tokens(rendered_context) if rendered_context else 0
    assert total_tokens <= budget
    assert len(items) <= chunk_limit
    return ContextPack(
        build_id=build_id,
        commit_sha=commit_sha,
        token_count=total_tokens,
        token_budget=budget,
        max_chunks=chunk_limit,
        items=items,
        evidence_map=evidence_map,
        rendered_context=rendered_context,
    )
