"""Bounded search text, AST/line/UTF-8 fallbacks and exact displayed source spans."""

from bisect import bisect_right
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import accumulate
from typing import Any

import tiktoken

from app.ingestion.github_loader import source_lines
from app.parser.python_parser import ParsedSymbol, digest


@lru_cache(maxsize=1)
def encoding() -> tiktoken.Encoding:
    return tiktoken.get_encoding("cl100k_base")


def count_tokens(value: str) -> int:
    return len(encoding().encode(value, disallowed_special=()))


def prefix(value: str, budget: int) -> str:
    lo, hi = 0, len(value)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if count_tokens(value[:mid]) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return value[:lo]


@dataclass
class Chunk:
    chunk_type: str
    content: str
    search_text: str
    token_count: int
    source_spans: list[list[int]]
    symbol_index: int | None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def content_hash(self) -> str:
        return digest(self.content.encode())


def spans(rows: list[int]) -> list[list[int]]:
    result: list[list[int]] = []
    for row in sorted(set(rows)):
        if result and result[-1][1] + 1 == row:
            result[-1][1] = row
        else:
            result.append([row, row])
    return result


def fixed_chunks(source: bytes, maximum: int, overlap: int) -> list[Chunk]:
    """Split by a fixed token stride, retaining UTF-8 and source line boundaries."""
    if not 0 <= overlap < maximum:
        raise ValueError("Invalid fixed window budget")
    text = source.decode("utf-8")
    codec = encoding()
    tokens = codec.encode(text, disallowed_special=())
    offsets = [0, *accumulate(len(codec.decode_single_token_bytes(token)) for token in tokens)]
    line_offsets = [0, *accumulate(len(line.encode()) for line in source_lines(text))]
    result = []
    for start in range(0, len(tokens), maximum - overlap):
        stop = min(start + maximum, len(tokens))
        left, right = offsets[start], offsets[stop]
        # Move inward if a token boundary slices through a multibyte character.
        while left < right and source[left] & 0xC0 == 0x80:
            left += 1
        while right < len(source) and right > left and source[right] & 0xC0 == 0x80:
            right -= 1
        content = source[left:right].decode("utf-8")
        if content.strip():
            result.append(
                Chunk(
                    "fixed_window",
                    content,
                    content,
                    count_tokens(content),
                    [[bisect_right(line_offsets, left), bisect_right(line_offsets, right - 1)]],
                    None,
                    {"token_counter": "cl100k_base_v1", "start_byte": left, "end_byte": right},
                )
            )
        if stop == len(tokens):
            break
    return result


def chunk_source(
    source: bytes,
    path: str,
    symbols: list[ParsedSymbol],
    maximum: int = 1200,
    reserved: int = 200,
    overlap: int = 100,
) -> list[Chunk]:
    if maximum <= reserved or reserved < 8 or not 0 <= overlap < maximum - reserved:
        raise ValueError("Invalid chunk budget")
    text = source.decode("utf-8")
    lines = source_lines(text)
    result: list[Chunk] = []

    def emit(
        content: str,
        rows: list[int],
        kind: str,
        index: int | None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if not content.strip() or not rows:
            return
        name = symbols[index].qualified_name if index is not None else path
        details = ""
        if index is not None:
            symbol = symbols[index]
            details = f"signature: {symbol.signature}\ndoc: {symbol.docstring or ''}\n"
            if symbol.kind == "method" and symbol.parent is not None:
                details += f"class: {symbols[symbol.parent].signature}\n"
        header = prefix(f"path: {path}\nsymbol: {name}\n{details}", reserved - 4) + "\n"
        search = header + content
        assert count_tokens(search) <= maximum
        result.append(
            Chunk(
                kind,
                content,
                search,
                count_tokens(search),
                spans(rows),
                index,
                {"token_counter": "cl100k_base_v1", **(metadata or {})},
            )
        )

    def split_rows(rows: list[int], kind: str, index: int | None) -> None:
        body_budget = maximum - reserved
        start = 0
        while start < len(rows):
            end = start
            content = ""
            while end < len(rows) and count_tokens(content + lines[rows[end] - 1]) <= body_budget:
                content += lines[rows[end] - 1]
                end += 1
            if end == start:
                line = lines[rows[start] - 1]
                offset = 0
                pieces = 0
                # Restrict truncation to obvious literal-only physical lines.
                literal = line.lstrip().startswith(('"', "'", "b'", 'b"'))
                while offset < len(line):
                    part = prefix(line[offset:], body_budget)
                    if not part:
                        raise ValueError("Body budget cannot fit a UTF-8 character")
                    pieces += 1
                    truncated = literal and pieces == 4 and offset + len(part) < len(line)
                    emit(
                        part,
                        [rows[start]],
                        "line_span_part",
                        index,
                        {
                            "start_byte": len(line[:offset].encode()),
                            "end_byte": len(line[: offset + len(part)].encode()),
                            "is_truncated_literal": truncated,
                        },
                    )
                    offset += len(part)
                    if truncated:
                        break
                start += 1
                continue
            emit(content, rows[start:end], kind, index)
            if end == len(rows):
                break
            back = end
            while (
                back > start + 1
                and count_tokens("".join(lines[r - 1] for r in rows[back - 1 : end])) <= overlap
            ):
                back -= 1
            start = max(start + 1, back)

    if not symbols:
        split_rows(list(range(1, len(lines) + 1)), "markdown", None)
        return result
    for index, symbol in enumerate(symbols):
        node = symbol.node
        end_line = node.end_point.row + (1 if node.end_point.column else 0)
        rows = list(range(node.start_point.row + 1, end_line + 1))
        if symbol.kind in {"module", "class"}:
            # Summaries contain only original declaration/header rows, never hidden method bodies.
            selected: set[int] = set()
            if symbol.kind == "class":
                body = symbol.declaration.child_by_field_name("body")
                if body:
                    selected.update(range(node.start_point.row + 1, body.start_point.row + 1))
            for child in symbols:
                if child.parent == index:
                    body = child.declaration.child_by_field_name("body")
                    if body:
                        selected.update(
                            range(child.node.start_point.row + 1, body.start_point.row + 1)
                        )
            container = (
                symbol.declaration.child_by_field_name("body") if symbol.kind == "class" else node
            )
            if container:
                for child in container.named_children:
                    if child.type in {
                        "import_statement",
                        "import_from_statement",
                        "expression_statement",
                    }:
                        selected.update(
                            range(
                                child.start_point.row + 1,
                                child.end_point.row + (1 if child.end_point.column else 0) + 1,
                            )
                        )
            if not selected and symbol.kind == "module":
                selected.update(rows)
            split_rows(sorted(selected), f"{symbol.kind}_summary", index)
            continue
        content = "".join(lines[r - 1] for r in rows)
        if count_tokens(content) <= maximum - reserved:
            emit(content, rows, symbol.kind, index)
            continue
        body = symbol.declaration.child_by_field_name("body")
        boundaries = (
            sorted({rows[0], *(child.start_point.row + 1 for child in body.named_children)})
            if body
            else [rows[0]]
        )
        boundaries.append(rows[-1] + 1)
        current: list[int] = []
        for begin, end in zip(boundaries, boundaries[1:], strict=False):
            block = list(range(begin, end))
            block_text = "".join(lines[r - 1] for r in block)
            if count_tokens(block_text) > maximum - reserved:
                if current:
                    split_rows(current, "function_part", index)
                    current = []
                split_rows(block, "statement_part", index)
            else:
                if (
                    current
                    and count_tokens("".join(lines[r - 1] for r in current + block))
                    > maximum - reserved
                ):
                    split_rows(current, "function_part", index)
                    current = []
                current.extend(block)
        if current:
            split_rows(current, "function_part", index)
    return result
