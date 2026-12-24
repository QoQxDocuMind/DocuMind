"""ParadeDB persistence layer (SHA256 cache check, atomic document upsert, delete)."""

from __future__ import annotations

import json

from backend.indexing.config import IndexingConfig
from backend.indexing.db import get_connection
from backend.indexing.schemas import DocumentRecord, IndexUnit, TableRowRecord, UnitEdge


def _vec_literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{x:.8f}" for x in vec) + "]"


def get_indexed_sha256(config: IndexingConfig, document_set_id: str, doc_id: str) -> str | None:
    """Return stored `source_sha256` for `(document_set_id, doc_id)` if already indexed."""
    with get_connection(config.database_url) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT source_sha256
                FROM documents
                WHERE document_set_id = %s AND doc_id = %s
                """,
                (document_set_id, doc_id),
            )
            row = cur.fetchone()
            return str(row[0]) if row else None


def save_document_index(
    config: IndexingConfig,
    doc_record: DocumentRecord,
    units: list[IndexUnit],
    edges: list[UnitEdge],
    table_rows: list[TableRowRecord],
) -> None:
    """Atomically replace a document's indexed units, edges, and large-table rows in ParadeDB."""
    with get_connection(config.database_url, autocommit=False) as conn:
        with conn.cursor() as cur:
            # Cascade-delete any previous version of this document in the set
            cur.execute(
                "DELETE FROM documents WHERE document_set_id = %s AND doc_id = %s",
                (doc_record.document_set_id, doc_record.doc_id),
            )

            cur.execute(
                """
                INSERT INTO documents (
                    document_set_id, doc_id, source_file, source_format,
                    source_sha256, num_pages, doc_global_notes, outline, metadata
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb)
                """,
                (
                    doc_record.document_set_id,
                    doc_record.doc_id,
                    doc_record.source_file,
                    doc_record.source_format,
                    doc_record.source_sha256,
                    doc_record.num_pages,
                    doc_record.doc_global_notes,
                    json.dumps(doc_record.outline, ensure_ascii=False),
                    json.dumps(doc_record.metadata, ensure_ascii=False),
                ),
            )

            if units:
                unit_params = []
                for u in units:
                    if u.embedding is None:
                        raise ValueError(f"Unit {u.unit_id} is missing an embedding vector")
                    unit_params.append(
                        (
                            u.unit_id,
                            u.document_set_id,
                            u.doc_id,
                            u.unit_order,
                            u.unit_type,
                            json.dumps(u.heading_path, ensure_ascii=False),
                            u.raw_content,
                            u.embed_text,
                            u.heading_tokens,
                            u.content_tokens,
                            json.dumps(u.source_block_ids, ensure_ascii=False),
                            u.table_block_id,
                            u.image_path,
                            json.dumps(u.location, ensure_ascii=False),
                            u.is_deprecated,
                            _vec_literal(u.embedding),
                        )
                    )
                cur.executemany(
                    """
                    INSERT INTO units (
                        unit_id, document_set_id, doc_id, unit_order, unit_type,
                        heading_path, raw_content, embed_text, heading_tokens, content_tokens,
                        source_block_ids, table_block_id, image_path, location, is_deprecated,
                        embedding
                    ) VALUES (
                        %s, %s, %s, %s, %s,
                        %s::jsonb, %s, %s, %s, %s,
                        %s::jsonb, %s, %s, %s::jsonb, %s,
                        %s::vector
                    )
                    """,
                    unit_params,
                )

            if edges:
                edge_params = [
                    (e.document_set_id, e.src_unit_id, e.dst_unit_id, e.edge_type)
                    for e in edges
                ]
                cur.executemany(
                    """
                    INSERT INTO edges (document_set_id, src_unit_id, dst_unit_id, edge_type)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT DO NOTHING
                    """,
                    edge_params,
                )

            if table_rows:
                row_params = [
                    (
                        r.document_set_id,
                        r.doc_id,
                        r.table_block_id,
                        r.row_index,
                        json.dumps(r.headers, ensure_ascii=False),
                        json.dumps(r.row_data, ensure_ascii=False),
                        json.dumps(r.location, ensure_ascii=False),
                    )
                    for r in table_rows
                ]
                cur.executemany(
                    """
                    INSERT INTO table_rows (
                        document_set_id, doc_id, table_block_id, row_index,
                        headers, row_data, location
                    ) VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb)
                    """,
                    row_params,
                )

        conn.commit()


def delete_document(config: IndexingConfig, document_set_id: str, doc_id: str) -> None:
    """Delete a single document (and cascade its units, edges, and table_rows)."""
    with get_connection(config.database_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM documents WHERE document_set_id = %s AND doc_id = %s",
                (document_set_id, doc_id),
            )


def delete_document_set(config: IndexingConfig, document_set_id: str) -> None:
    """Delete all documents in a `DocumentSet`."""
    with get_connection(config.database_url, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM documents WHERE document_set_id = %s",
                (document_set_id,),
            )
