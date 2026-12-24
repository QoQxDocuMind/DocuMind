"""Configuration for `backend.indexing` (ParadeDB, embeddings, chunking, search defaults)."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class IndexingConfig:
    database_url: str = "postgresql://documind:documind@localhost:5432/documind"
    embedding_provider: str = "openrouter"  # openrouter | openai | local
    embedding_model: str = "baai/bge-m3"
    embedding_dim: int = 1024
    embedding_base_url: str = "https://openrouter.ai/api/v1"
    embedding_api_key: str = ""
    embedding_batch_size: int = 32
    embedding_timeout_sec: float = 60.0
    embedding_max_retries: int = 3

    chunk_target_tokens: int = 400
    chunk_max_tokens: int = 600
    chunk_overlap_tokens: int = 60
    small_table_rows: int = 20
    table_group_rows: int = 15
    large_table_rows: int = 200
    large_table_sample_rows: int = 5

    rrf_k: int = 60
    per_doc_cap: int = 2
    similar_chunk_threshold: float = 0.78

    @classmethod
    def from_env(cls) -> IndexingConfig:
        provider = (os.getenv("EMBEDDING_PROVIDER") or "openrouter").strip().lower()
        default_base = (
            "https://api.openai.com/v1" if provider == "openai" else "https://openrouter.ai/api/v1"
        )
        api_key = (
            os.getenv("EMBEDDING_API_KEY")
            or os.getenv("OPENROUTER_API_KEY")
            or os.getenv("OPENAI_API_KEY")
            or ""
        ).strip()
        return cls(
            database_url=(
                os.getenv("DATABASE_URL") or "postgresql://documind:documind@localhost:5432/documind"
            ).strip(),
            embedding_provider=provider,
            embedding_model=(os.getenv("EMBEDDING_MODEL") or "baai/bge-m3").strip(),
            embedding_dim=max(1, _env_int("EMBEDDING_DIM", 1024)),
            embedding_base_url=(os.getenv("EMBEDDING_BASE_URL") or default_base).strip().rstrip("/"),
            embedding_api_key=api_key,
            embedding_batch_size=max(1, _env_int("EMBEDDING_BATCH_SIZE", 32)),
            chunk_target_tokens=max(50, _env_int("INDEX_CHUNK_TARGET_TOKENS", 400)),
            chunk_max_tokens=max(100, _env_int("INDEX_CHUNK_MAX_TOKENS", 600)),
            chunk_overlap_tokens=max(0, _env_int("INDEX_CHUNK_OVERLAP_TOKENS", 60)),
            large_table_rows=max(20, _env_int("INDEX_LARGE_TABLE_ROWS", 200)),
        )
