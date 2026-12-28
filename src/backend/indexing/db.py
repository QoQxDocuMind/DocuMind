"""ParadeDB (PostgreSQL + pg_search + pgvector) connection and schema management."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import psycopg

from backend.indexing.config import IndexingConfig


@contextmanager
def get_connection(dsn: str, *, autocommit: bool = False) -> Iterator[psycopg.Connection]:
    """Open a psycopg connection to ParadeDB (with benign JoinScan planner warnings silenced)."""
    with psycopg.connect(dsn, autocommit=autocommit) as conn:
        with conn.cursor() as cur:
            cur.execute("SET paradedb.planner_warnings = 'off';")
        if not autocommit:
            conn.commit()
        yield conn


def init_db(config: IndexingConfig) -> None:
    """Create ParadeDB extensions, 4 core indexing tables, and BM25 + HNSW indexes (idempotent)."""
    dim = int(config.embedding_dim)
    if dim <= 0 or dim > 2000:
        raise ValueError(f"embedding_dim must be in 1..2000 for pgvector HNSW `vector`, got {dim}")

    with get_connection(config.database_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("CREATE EXTENSION IF NOT EXISTS pg_search;")
            cur.execute("CREATE EXTENSION IF NOT EXISTS vector;")

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS documents (
                    document_set_id TEXT NOT NULL,
                    doc_id TEXT NOT NULL,
                    source_file TEXT NOT NULL,
                    source_format TEXT NOT NULL DEFAULT '',
                    source_sha256 TEXT NOT NULL DEFAULT '',
                    num_pages INTEGER,
                    doc_global_notes TEXT NOT NULL DEFAULT '',
                    outline JSONB NOT NULL DEFAULT '[]'::jsonb,
                    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
                    indexed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (document_set_id, doc_id)
                );
                """
            )

            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS units (
                    id BIGSERIAL PRIMARY KEY,
                    unit_id TEXT NOT NULL,
                    document_set_id TEXT NOT NULL,
                    doc_id TEXT NOT NULL,
                    unit_order INTEGER NOT NULL,
                    unit_type TEXT NOT NULL,
                    heading_path JSONB NOT NULL DEFAULT '[]'::jsonb,
                    raw_content TEXT NOT NULL,
                    embed_text TEXT NOT NULL,
                    heading_tokens TEXT NOT NULL DEFAULT '',
                    content_tokens TEXT NOT NULL DEFAULT '',
                    source_block_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
                    table_block_id TEXT,
                    image_path TEXT,
                    location JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                    is_deprecated BOOLEAN NOT NULL DEFAULT FALSE,
                    embedding vector({dim}) NOT NULL,
                    UNIQUE (document_set_id, unit_id),
                    FOREIGN KEY (document_set_id, doc_id)
                        REFERENCES documents (document_set_id, doc_id)
                        ON DELETE CASCADE
                );
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS edges (
                    id BIGSERIAL PRIMARY KEY,
                    document_set_id TEXT NOT NULL,
                    src_unit_id TEXT NOT NULL,
                    dst_unit_id TEXT NOT NULL,
                    edge_type TEXT NOT NULL,
                    UNIQUE (document_set_id, src_unit_id, dst_unit_id, edge_type),
                    FOREIGN KEY (document_set_id, src_unit_id)
                        REFERENCES units (document_set_id, unit_id)
                        ON DELETE CASCADE,
                    FOREIGN KEY (document_set_id, dst_unit_id)
                        REFERENCES units (document_set_id, unit_id)
                        ON DELETE CASCADE
                );
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS table_rows (
                    id BIGSERIAL PRIMARY KEY,
                    document_set_id TEXT NOT NULL,
                    doc_id TEXT NOT NULL,
                    table_block_id TEXT NOT NULL,
                    row_index INTEGER NOT NULL,
                    headers JSONB NOT NULL DEFAULT '[]'::jsonb,
                    row_data JSONB NOT NULL DEFAULT '{}'::jsonb,
                    location JSONB NOT NULL DEFAULT '{}'::jsonb,
                    FOREIGN KEY (document_set_id, doc_id)
                        REFERENCES documents (document_set_id, doc_id)
                        ON DELETE CASCADE
                );
                """
            )

            # Standard B-tree indexes for document scoping and edge traversal
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_units_set_doc ON units (document_set_id, doc_id, unit_order);"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_units_set_table ON units (document_set_id, doc_id, table_block_id);"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_edges_src ON edges (document_set_id, src_unit_id);"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges (document_set_id, dst_unit_id);"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_table_rows_lookup ON table_rows (document_set_id, doc_id, table_block_id, row_index);"
            )

            # ParadeDB V2 BM25 index using pdb.whitespace to preserve tokenize_for_bm25 output
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS units_bm25_idx ON units USING paradedb (
                    id,
                    document_set_id,
                    doc_id,
                    is_deprecated,
                    (heading_tokens::pdb.whitespace),
                    (content_tokens::pdb.whitespace)
                );
                """
            )

            # pgvector HNSW index for multilingual cosine similarity search
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS units_vec_idx ON units
                USING hnsw (embedding vector_cosine_ops);
                """
            )
