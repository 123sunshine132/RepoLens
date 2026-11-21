"""Build immutable source evidence and, unless requested otherwise, its vector index."""

import asyncio
from contextlib import suppress
from uuid import UUID, uuid4

from sqlalchemy import insert

from app.core.config import get_settings
from app.core.exceptions import AppError
from app.db.models import CodeChunk, File, FileImport, Symbol, SymbolEdge, now
from app.indexing.chunker import chunk_source, fixed_chunks
from app.indexing.lifecycle import (
    Fenced,
    assert_active,
    claim,
    cleanup_terminal_vectors,
    fail,
    finish,
    heartbeat,
    locked_job,
)
from app.indexing.vectors import index_vectors
from app.ingestion.github_loader import checkout, selected_files
from app.parser.python_parser import digest, parse
from app.parser.relation_extractor import (
    IndexedSymbolInput,
    ParsedFileInput,
    extract_repository_relations,
)


async def run(job_id: UUID, wid: str) -> None:
    async def pulse() -> None:
        while True:
            await asyncio.sleep(10)
            await heartbeat(job_id, wid)

    pulse_task = None
    try:
        if not await claim(job_id, wid):
            return
        pulse_task = asyncio.create_task(pulse())
        async with locked_job(job_id) as (_, repo, version, build, job):
            assert_active(repo, build, job, wid)
            url, sha, repo_id = repo.remote_url, version.commit_sha, repo.id
            kind, strategy = job.kind, build.chunk_strategy

        if kind != "VECTOR_ONLY":
            await parse_snapshot(job_id, wid, url, sha, repo_id, strategy)
        if kind != "PARSE_ONLY":
            await index_vectors(job_id, wid)
        await finish(job_id, wid, parsed=kind == "PARSE_ONLY")
    except Fenced:
        await cleanup_terminal_vectors(job_id)
    except Exception as exc:
        import structlog

        code = exc.code if isinstance(exc, AppError) else type(exc).__name__
        structlog.get_logger(__name__).error("indexing_failed", job_id=str(job_id), code=code)
        with suppress(Fenced):
            await fail(job_id, wid, code)
        await cleanup_terminal_vectors(job_id)
    finally:
        if pulse_task is not None:
            pulse_task.cancel()
            with suppress(asyncio.CancelledError, Fenced):
                await pulse_task


async def parse_snapshot(
    job_id: UUID, wid: str, url: str, sha: str, repo_id: UUID, strategy: str
) -> None:
    async def publish(temp, target):
        async with locked_job(job_id) as (_, repo, _, build, job):
            assert_active(repo, build, job, wid)
            if not target.is_dir():
                temp.rename(target)

    root = await checkout(url, sha, repo_id, job_id, publish=publish)
    async with locked_job(job_id) as (_, repo, version, build, job):
        assert_active(repo, build, job, wid)
        version.snapshot_status = "READY"
    await heartbeat(job_id, wid, "SCANNING")
    paths = await asyncio.to_thread(selected_files, root)
    await heartbeat(job_id, wid, "PARSING", total=len(paths))
    parsed_python_files: list[ParsedFileInput] = []
    for number, path in enumerate(paths, 1):
        await heartbeat(job_id, wid, "PARSING")
        source = path.read_bytes()
        relative = path.relative_to(root).as_posix()
        symbols = []
        status, error = "SUCCESS", None
        try:
            source.decode("utf-8")
            if path.suffix == ".py":
                symbols, status, error = await asyncio.to_thread(parse, source, relative)
            settings = get_settings()
            if strategy == "fixed":
                chunks = await asyncio.to_thread(
                    fixed_chunks,
                    source,
                    settings.code_chunk_max_tokens,
                    settings.code_chunk_overlap_tokens,
                )
            else:
                chunks = await asyncio.to_thread(
                    chunk_source,
                    source,
                    relative,
                    symbols,
                    settings.code_chunk_max_tokens,
                    settings.header_reserved_tokens,
                    settings.code_chunk_overlap_tokens,
                )
        except UnicodeDecodeError:
            status, error, chunks = "FAILED", "Source is not valid UTF-8", []
        async with locked_job(job_id) as (db, repo, _, build, job):
            assert_active(repo, build, job, wid)
            file_id = uuid4()
            is_test_file = path.name.startswith("test_") or "tests" in path.parts
            file = File(
                id=file_id,
                build_id=build.id,
                path=relative,
                content_hash=digest(source),
                size_bytes=len(source),
                line_count=source.count(b"\n") + int(bool(source) and not source.endswith(b"\n")),
                language="python" if path.suffix == ".py" else "markdown",
                is_test=is_test_file,
                parse_status=status,
                parse_error=error,
            )
            db.add(file)
            await db.flush()
            symbol_ids = [uuid4() for _ in symbols]
            symbol_rows = []
            indexed_inputs: list[IndexedSymbolInput] = []
            for i, sym in enumerate(symbols):
                node = sym.node
                s_line = node.start_point.row + 1
                e_line = max(
                    node.start_point.row + 1,
                    node.end_point.row + (1 if node.end_point.column else 0),
                )
                parent_uid = symbol_ids[sym.parent] if sym.parent is not None else None
                symbol_rows.append(
                    dict(
                        id=symbol_ids[i],
                        build_id=build.id,
                        file_id=file_id,
                        parent_symbol_id=parent_uid,
                        kind=sym.kind,
                        name=sym.name,
                        qualified_name=sym.qualified_name,
                        signature=sym.signature,
                        docstring=sym.docstring,
                        start_line=s_line,
                        end_line=e_line,
                        start_byte=node.start_byte,
                        end_byte=node.end_byte,
                        is_exported=not sym.name.startswith("_"),
                        code_hash=digest(source[node.start_byte : node.end_byte]),
                    )
                )
                if strategy != "fixed":
                    indexed_inputs.append(
                        IndexedSymbolInput(
                            id=symbol_ids[i],
                            file_id=file_id,
                            parent_id=parent_uid,
                            kind=sym.kind,
                            name=sym.name,
                            qualified_name=sym.qualified_name,
                            start_line=s_line,
                            end_line=e_line,
                            is_exported=not sym.name.startswith("_"),
                            is_test=is_test_file or sym.name.startswith("test_"),
                            node=node,
                            declaration=sym.declaration,
                        )
                    )
            if symbol_rows:
                # Preassigned UUIDs and parent-first extraction preserve self-FKs.
                await db.execute(insert(Symbol), symbol_rows)
            for chunk in chunks:
                db.add(
                    CodeChunk(
                        build_id=build.id,
                        file_id=file_id,
                        symbol_id=symbol_ids[chunk.symbol_index]
                        if chunk.symbol_index is not None
                        else None,
                        chunk_type=chunk.chunk_type,
                        content=chunk.content,
                        search_text=chunk.search_text,
                        content_hash=chunk.content_hash,
                        token_count=chunk.token_count,
                        start_line=chunk.source_spans[0][0],
                        end_line=chunk.source_spans[-1][1],
                        source_spans=chunk.source_spans,
                        chunk_metadata=chunk.metadata,
                    )
                )
            job.stage = "CHUNKING"
            job.processed_files = number
            parse_limit = 50 if job.kind == "FULL" else 100
            job.progress = min(99, number * parse_limit // max(1, job.total_files))
            job.heartbeat_at = now()
        if strategy != "fixed" and path.suffix == ".py" and status != "FAILED" and indexed_inputs:
            parsed_python_files.append(
                ParsedFileInput(
                    file_id=file_id,
                    path=relative,
                    is_test=is_test_file,
                    source=source,
                    root=indexed_inputs[0].node,
                    symbols=indexed_inputs,
                )
            )

    if strategy != "fixed" and parsed_python_files:
        await heartbeat(job_id, wid, "PARSING")
        file_imports, symbol_edges = await asyncio.to_thread(
            extract_repository_relations, parsed_python_files
        )
        async with locked_job(job_id) as (db, repo, _, build, job):
            assert_active(repo, build, job, wid)
            if file_imports:
                import_rows = [
                    dict(
                        id=uuid4(),
                        build_id=build.id,
                        source_file_id=imp.source_file_id,
                        target_file_id=imp.target_file_id,
                        imported_module=imp.imported_module,
                        imported_name=imp.imported_name,
                        alias=imp.alias,
                        resolution_status=imp.resolution_status,
                        line=imp.line,
                    )
                    for imp in file_imports
                ]
                for offset in range(0, len(import_rows), 1000):
                    await db.execute(insert(FileImport), import_rows[offset : offset + 1000])
            if symbol_edges:
                edge_rows = [
                    dict(
                        id=uuid4(),
                        build_id=build.id,
                        source_symbol_id=edge.source_symbol_id,
                        target_symbol_id=edge.target_symbol_id,
                        relation_type=edge.relation_type,
                        target_name=edge.target_name,
                        resolution_status=edge.resolution_status,
                        resolution_method=edge.resolution_method,
                        heuristic_weight=edge.heuristic_weight,
                        evidence_file_id=edge.evidence_file_id,
                        start_line=edge.start_line,
                    )
                    for edge in symbol_edges
                ]
                for offset in range(0, len(edge_rows), 1000):
                    await db.execute(insert(SymbolEdge), edge_rows[offset : offset + 1000])
            job.heartbeat_at = now()
