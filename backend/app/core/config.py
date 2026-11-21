from functools import lru_cache
from pathlib import Path
from typing import Annotated

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Application
    app_env: str = "development"
    app_debug: bool = True
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    app_version: str = "0.1.0"

    # Snapshot Storage & Ingestion Limits
    repo_storage_dir: Path = Field(default=Path("/data/repos"))
    git_clone_timeout: int = 120
    max_repo_size_mb: int = 200
    max_files_per_repo: int = 2000
    max_file_size_bytes: int = 524288
    max_job_dispatch_attempts: int = 3
    job_redispatch_interval_seconds: int = 300
    job_max_queue_wait_seconds: int = 3600
    job_stale_timeout_seconds: int = 600

    code_chunk_max_tokens: int = 1200
    header_reserved_tokens: int = 200
    code_chunk_overlap_tokens: int = 100
    embedding_model: str = "Qwen/Qwen3-Embedding-0.6B"
    embedding_dim: Annotated[int, Field(gt=0)] = 1024
    embedding_base_url: str = ""
    embedding_api_key: str = ""
    embedding_batch_size: Annotated[int, Field(gt=0)] = 32
    embedding_timeout: Annotated[float, Field(gt=0)] = 60

    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_timeout: Annotated[float, Field(gt=0)] = 60
    reranker_enabled: bool = True
    reranker_base_url: str = ""
    reranker_api_key: str = ""
    reranker_model: str = "Qwen/Qwen3-Reranker-0.6B"
    reranker_timeout: Annotated[float, Field(gt=0)] = 60

    dense_top_k: Annotated[int, Field(gt=0)] = 30
    bm25_top_k: Annotated[int, Field(gt=0)] = 30
    fusion_top_k: Annotated[int, Field(gt=0)] = 20
    reranker_top_n: Annotated[int, Field(gt=0)] = 10

    # Code Graph & RepoMap & Context Budgets
    graph_max_depth: Annotated[int, Field(gt=0)] = 1
    graph_max_neighbors: Annotated[int, Field(gt=0)] = 10
    graph_max_seeds: Annotated[int, Field(gt=0)] = 3
    relation_page_limit: Annotated[int, Field(gt=0)] = 20
    repo_map_token_budget: Annotated[int, Field(gt=0)] = 1500
    context_token_budget: Annotated[int, Field(gt=0)] = 8000
    context_max_chunks: Annotated[int, Field(gt=0)] = 12

    # PostgreSQL
    database_url: str = "postgresql+asyncpg://repolens:repolens@localhost:5432/repolens"

    # Qdrant
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: str | None = None
    qdrant_collection_prefix: str = "repolens_build_"

    # Redis & Celery
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"
    session_lock_ttl_seconds: int = 120

    # Frontend CORS
    frontend_origin: str = "http://localhost:3000"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
