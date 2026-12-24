"""Entry points for `backend.indexing` (`index_document` and `index_document_set`)."""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from backend.indexing.chunker import chunk_unified_document
from backend.indexing.config import IndexingConfig
from backend.indexing.db import init_db
from backend.indexing.embedder import Embedder, create_embedder
from backend.indexing.schemas import IndexResult
from backend.indexing.store import get_indexed_sha256, save_document_index


def _load_unified(source: dict[str, Any] | str | Path) -> dict[str, Any]:
    if isinstance(source, dict):
        return source
    path = Path(source).resolve()
    return json.loads(path.read_text(encoding="utf-8"))


def index_document(
    source: dict[str, Any] | str | Path,
    document_set_id: str,
    *,
    config: IndexingConfig | None = None,
    embedder: Embedder | None = None,
    force: bool = False,
    ensure_schema: bool = True,
) -> IndexResult:
    """Index one Unified JSON document into ParadeDB (skips if `source_sha256` matches cache)."""
    cfg = config or IndexingConfig.from_env()
    if ensure_schema:
        init_db(cfg)

    doc = _load_unified(source)
    doc_meta = doc.get("document") or {}
    doc_id = str(doc_meta.get("doc_id") or doc_meta.get("source_file") or "unknown")
    sha256 = str(doc_meta.get("source_sha256") or "")

    if not force and sha256:
        existing_sha = get_indexed_sha256(cfg, document_set_id, doc_id)
        if existing_sha == sha256:
            return IndexResult(
                document_set_id=document_set_id,
                doc_id=doc_id,
                source_sha256=sha256,
                skipped=True,
            )

    doc_record, units, edges, table_rows = chunk_unified_document(doc, document_set_id, cfg)

    if units:
        emb = embedder or create_embedder(cfg)
        # Guardrail: always embed contextual raw text (`embed_text`), NEVER `tokenize_for_bm25` output
        vectors = emb.embed_texts([u.embed_text for u in units])
        for u, vec in zip(units, vectors):
            u.embedding = vec

    save_document_index(cfg, doc_record, units, edges, table_rows)
    return IndexResult(
        document_set_id=document_set_id,
        doc_id=doc_record.doc_id,
        source_sha256=doc_record.source_sha256,
        skipped=False,
        num_units=len(units),
        num_edges=len(edges),
        num_table_rows=len(table_rows),
    )


def index_document_set(
    sources: Iterable[dict[str, Any] | str | Path],
    document_set_id: str,
    *,
    config: IndexingConfig | None = None,
    embedder: Embedder | None = None,
    force: bool = False,
) -> list[IndexResult]:
    """Index all Unified JSON documents in a `DocumentSet` into ParadeDB."""
    cfg = config or IndexingConfig.from_env()
    init_db(cfg)
    emb = embedder or create_embedder(cfg)
    return [
        index_document(
            src,
            document_set_id,
            config=cfg,
            embedder=emb,
            force=force,
            ensure_schema=False,
        )
        for src in sources
    ]
