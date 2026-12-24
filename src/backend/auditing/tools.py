"""4 LangChain tools wrapping `backend.indexing.search` (strictly scoped to `document_set_id`)."""

from __future__ import annotations

import json
from typing import Any

from langchain_core.tools import BaseTool, tool

from backend.auditing.schemas import CandidateConflict
from backend.indexing.config import IndexingConfig
from backend.indexing.embedder import Embedder
from backend.indexing.search import expand_context, query_table, search_hybrid


def create_trace_tools(
    index_config: IndexingConfig,
    embedder: Embedder,
    document_set_id: str,
    topic_id: str,
    collected_candidates: list[CandidateConflict],
) -> list[BaseTool]:
    """Create the 4 ParadeDB-backed tools for one `Trace` Mini-Agent invocation."""

    @tool("search_hybrid")
    def _search_hybrid(
        query: str,
        doc_ids: list[str] | None = None,
        include_deprecated: bool = False,
        top_k: int = 8,
    ) -> str:
        """Search the DocumentSet using BM25 + multilingual vector + RRF hybrid search."""
        hits = search_hybrid(
            index_config,
            embedder,
            document_set_id,
            query,
            top_k=max(1, min(top_k, 15)),
            doc_ids=doc_ids,
            include_deprecated=include_deprecated,
        )
        compact = [
            {
                "unit_id": h.unit_id,
                "doc_id": h.doc_id,
                "source_file": h.source_file,
                "unit_type": h.unit_type,
                "heading_path": h.heading_path,
                "table_block_id": h.table_block_id,
                "image_path": h.image_path,
                "is_deprecated": h.is_deprecated,
                "raw_content": h.raw_content[:1200],
            }
            for h in hits
        ]
        return json.dumps(compact, ensure_ascii=False)

    @tool("expand_context")
    def _expand_context(unit_id: str) -> str:
        """Read a unit's full raw content, document global notes, and 1-hop linked neighbors (comments, source tables, adjacent chunks)."""
        ctx = expand_context(index_config, document_set_id, unit_id)
        if ctx is None:
            return json.dumps({"error": f"unit_id '{unit_id}' not found"})
        payload: dict[str, Any] = {
            "unit": {
                "unit_id": ctx.unit.unit_id,
                "doc_id": ctx.unit.doc_id,
                "source_file": ctx.unit.source_file,
                "unit_type": ctx.unit.unit_type,
                "heading_path": ctx.unit.heading_path,
                "is_deprecated": ctx.unit.is_deprecated,
                "raw_content": ctx.unit.raw_content[:2000],
            },
            "doc_global_notes": ctx.doc_global_notes,
            "neighbors": [
                {
                    "edge_type": n["edge_type"],
                    "direction": n["direction"],
                    "unit_id": n["unit_id"],
                    "doc_id": n["doc_id"],
                    "unit_type": n["unit_type"],
                    "is_deprecated": n["is_deprecated"],
                    "raw_content": str(n["raw_content"])[:800],
                }
                for n in ctx.neighbors[:8]
            ],
        }
        return json.dumps(payload, ensure_ascii=False)

    @tool("query_table")
    def _query_table(
        doc_id: str,
        table_block_id: str,
        keyword: str = "",
        start_row: int = 0,
        limit: int = 25,
    ) -> str:
        """Query specific rows of a large table (>200 rows) stored in SQL `table_rows`."""
        rows = query_table(
            index_config,
            document_set_id,
            doc_id,
            table_block_id,
            keyword=keyword or None,
            start_row=max(0, start_row),
            limit=max(1, min(limit, 50)),
        )
        return json.dumps(rows, ensure_ascii=False)

    @tool("submit_candidates")
    def _submit_candidates(candidates: list[dict[str, str]]) -> str:
        """Submit candidate conflict pairs for independent verification.

        Each item must contain: `subject`, `unit_a_id`, `unit_b_id`, `reason`, and optional `value_a`, `value_b`.
        """
        added = 0
        for item in candidates or []:
            ua = str(item.get("unit_a_id") or "").strip()
            ub = str(item.get("unit_b_id") or "").strip()
            if not ua or not ub or ua == ub:
                continue
            collected_candidates.append(
                CandidateConflict(
                    topic_id=topic_id,
                    subject=str(item.get("subject") or "Unknown subject").strip(),
                    unit_a_id=ua,
                    unit_b_id=ub,
                    reason=str(item.get("reason") or "").strip(),
                    value_a=str(item.get("value_a") or "").strip(),
                    value_b=str(item.get("value_b") or "").strip(),
                )
            )
            added += 1
        return json.dumps({"submitted": added})

    return [_search_hybrid, _expand_context, _query_table, _submit_candidates]
