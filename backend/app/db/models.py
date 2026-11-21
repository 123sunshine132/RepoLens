"""Persistent contracts for source snapshots, builds and evidence."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def now() -> datetime:
    return datetime.now(UTC)


class Identity:
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)


class Created:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Repository(Identity, Created, Base):
    __tablename__ = "repositories"
    remote_url: Mapped[str] = mapped_column(unique=True)
    owner: Mapped[str]
    name: Mapped[str]
    default_branch: Mapped[str]
    status: Mapped[str] = mapped_column(default="ACTIVE")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class RepositoryVersion(Identity, Created, Base):
    __tablename__ = "repository_versions"
    __table_args__ = (UniqueConstraint("repository_id", "commit_sha"),)
    repository_id: Mapped[UUID] = mapped_column(ForeignKey("repositories.id", ondelete="CASCADE"))
    commit_sha: Mapped[str]
    ref_name: Mapped[str]
    snapshot_path: Mapped[str]
    snapshot_status: Mapped[str] = mapped_column(default="PENDING")
    active_build_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("index_builds.id", ondelete="SET NULL", use_alter=True, name="fk_active_build")
    )


class IndexBuild(Identity, Created, Base):
    __tablename__ = "index_builds"
    __table_args__ = (
        UniqueConstraint("version_id", "build_no"),
        CheckConstraint("purpose IN ('SERVING', 'EVALUATION')"),
        CheckConstraint(
            "status IN ('PENDING','BUILDING','PARSED','READY','FAILED','CANCELLED','ARCHIVED')"
        ),
    )
    version_id: Mapped[UUID] = mapped_column(
        ForeignKey("repository_versions.id", ondelete="CASCADE")
    )
    build_no: Mapped[int]
    purpose: Mapped[str] = mapped_column(default="SERVING")
    status: Mapped[str] = mapped_column(default="PENDING")
    parser_version: Mapped[str] = mapped_column(default="v1.3-phase1")
    chunk_strategy: Mapped[str] = mapped_column(default="ast")
    qdrant_collection: Mapped[str] = mapped_column(unique=True)
    embedding_model: Mapped[str]
    embedding_dim: Mapped[int]
    sparse_config: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    error_message: Mapped[str | None]
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class IndexJob(Identity, Created, Base):
    __tablename__ = "index_jobs"
    __table_args__ = (
        Index(
            "uq_active_index_job_per_build",
            "build_id",
            unique=True,
            postgresql_where=text("status IN ('QUEUED', 'RUNNING')"),
        ),
        Index("ix_job_dispatch", "status", "enqueued_at", "last_dispatch_at", "created_at"),
        Index("ix_job_heartbeat", "status", "heartbeat_at"),
        CheckConstraint("progress BETWEEN 0 AND 100"),
        CheckConstraint("kind IN ('PARSE_ONLY', 'FULL', 'VECTOR_ONLY')", name="ck_index_job_kind"),
    )
    build_id: Mapped[UUID] = mapped_column(ForeignKey("index_builds.id", ondelete="CASCADE"))
    celery_task_id: Mapped[str | None]
    worker_id: Mapped[str | None]
    status: Mapped[str] = mapped_column(default="QUEUED")
    stage: Mapped[str] = mapped_column(default="CLONING")
    kind: Mapped[str] = mapped_column(default="PARSE_ONLY", server_default="PARSE_ONLY")
    progress: Mapped[int] = mapped_column(default=0)
    total_files: Mapped[int] = mapped_column(default=0)
    processed_files: Mapped[int] = mapped_column(default=0)
    dispatch_attempts: Mapped[int] = mapped_column(default=0)
    enqueued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_dispatch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_message: Mapped[str | None]
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class File(Identity, Base):
    __tablename__ = "files"
    __table_args__ = (UniqueConstraint("build_id", "path"),)
    build_id: Mapped[UUID] = mapped_column(ForeignKey("index_builds.id", ondelete="CASCADE"))
    path: Mapped[str]
    content_hash: Mapped[str]
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    line_count: Mapped[int]
    language: Mapped[str]
    is_test: Mapped[bool]
    parse_status: Mapped[str]
    parse_error: Mapped[str | None]


class Symbol(Identity, Base):
    __tablename__ = "symbols"
    __table_args__ = (
        UniqueConstraint("file_id", "qualified_name", "start_byte"),
        Index("ix_symbol_name", "build_id", "name"),
        Index("ix_symbol_qualified", "build_id", "qualified_name"),
        Index("ix_symbol_line", "file_id", "start_line"),
    )
    build_id: Mapped[UUID] = mapped_column(ForeignKey("index_builds.id", ondelete="CASCADE"))
    file_id: Mapped[UUID] = mapped_column(ForeignKey("files.id", ondelete="CASCADE"))
    parent_symbol_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("symbols.id", ondelete="CASCADE")
    )
    kind: Mapped[str]
    name: Mapped[str]
    qualified_name: Mapped[str]
    signature: Mapped[str]
    docstring: Mapped[str | None]
    start_line: Mapped[int]
    end_line: Mapped[int]
    start_byte: Mapped[int] = mapped_column(BigInteger)
    end_byte: Mapped[int] = mapped_column(BigInteger)
    is_exported: Mapped[bool]
    code_hash: Mapped[str]


class CodeChunk(Identity, Created, Base):
    __tablename__ = "code_chunks"
    __table_args__ = (Index("ix_chunk_file", "build_id", "file_id"),)
    build_id: Mapped[UUID] = mapped_column(ForeignKey("index_builds.id", ondelete="CASCADE"))
    file_id: Mapped[UUID] = mapped_column(ForeignKey("files.id", ondelete="CASCADE"))
    symbol_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("symbols.id", ondelete="SET NULL"), index=True
    )
    parent_chunk_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("code_chunks.id", ondelete="SET NULL")
    )
    chunk_type: Mapped[str]
    content: Mapped[str]
    search_text: Mapped[str]
    content_hash: Mapped[str]
    token_count: Mapped[int]
    start_line: Mapped[int]
    end_line: Mapped[int]
    source_spans: Mapped[list[list[int]]] = mapped_column(JSONB)
    chunk_metadata: Mapped[dict[str, Any]] = mapped_column("metadata", JSONB, default=dict)


class SymbolEdge(Identity, Base):
    __tablename__ = "symbol_edges"
    __table_args__ = (
        Index("ix_edge_source", "build_id", "source_symbol_id", "relation_type"),
        Index("ix_edge_target", "build_id", "target_symbol_id", "relation_type"),
    )
    build_id: Mapped[UUID] = mapped_column(ForeignKey("index_builds.id", ondelete="CASCADE"))
    source_symbol_id: Mapped[UUID] = mapped_column(ForeignKey("symbols.id", ondelete="CASCADE"))
    target_symbol_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("symbols.id", ondelete="SET NULL")
    )
    relation_type: Mapped[str]
    target_name: Mapped[str]
    resolution_status: Mapped[str]
    resolution_method: Mapped[str]
    heuristic_weight: Mapped[float]
    evidence_file_id: Mapped[UUID] = mapped_column(ForeignKey("files.id", ondelete="CASCADE"))
    start_line: Mapped[int]


class FileImport(Identity, Base):
    __tablename__ = "file_imports"
    __table_args__ = (
        Index("ix_import_source", "build_id", "source_file_id"),
        Index("ix_import_target", "build_id", "target_file_id"),
    )
    build_id: Mapped[UUID] = mapped_column(ForeignKey("index_builds.id", ondelete="CASCADE"))
    source_file_id: Mapped[UUID] = mapped_column(ForeignKey("files.id", ondelete="CASCADE"))
    target_file_id: Mapped[UUID | None] = mapped_column(ForeignKey("files.id", ondelete="SET NULL"))
    imported_module: Mapped[str]
    imported_name: Mapped[str | None]
    alias: Mapped[str | None]
    resolution_status: Mapped[str]
    line: Mapped[int]


class ChatSession(Identity, Created, Base):
    __tablename__ = "chat_sessions"
    repository_id: Mapped[UUID] = mapped_column(ForeignKey("repositories.id", ondelete="CASCADE"))
    version_id: Mapped[UUID] = mapped_column(
        ForeignKey("repository_versions.id", ondelete="CASCADE")
    )
    build_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("index_builds.id", ondelete="SET NULL")
    )
    status: Mapped[str] = mapped_column(default="ACTIVE")
    title: Mapped[str]
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class ChatMessage(Identity, Created, Base):
    __tablename__ = "chat_messages"
    __table_args__ = (
        UniqueConstraint("session_id", "client_request_id", "role"),
        Index("ix_message_history", "session_id", "status", "created_at"),
    )
    session_id: Mapped[UUID] = mapped_column(ForeignKey("chat_sessions.id", ondelete="CASCADE"))
    client_request_id: Mapped[UUID]
    run_id: Mapped[UUID]
    role: Mapped[str]
    status: Mapped[str]
    content: Mapped[str]
    citations: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    tool_summary: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
