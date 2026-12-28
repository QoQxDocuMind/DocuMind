"""4 LangChain tools wrapping `backend.indexing.search` (strictly scoped to `document_set_id`)."""

from __future__ import annotations

import json
from typing import Any

from langchain_core.tools import BaseTool, tool

from backend.auditing.schemas import CandidateConflict
from backend.indexing.config import IndexingConfig
from backend.indexing.embedder import Embedder
from backend.indexing.search import expand_context, profile_table, query_table, search_hybrid


def create_trace_tools(
    index_config: IndexingConfig,
    embedder: Embedder,
    document_set_id: str,
    topic_id: str,
    collected_candidates: list[CandidateConflict],
    *,
    fetched_context_log: list[dict[str, Any]] | None = None,
    table_profile_cache: dict[tuple[str, str], dict[str, Any]] | None = None,
) -> list[BaseTool]:
    """Create the 4 ParadeDB-backed tools for one `Trace` Mini-Agent invocation."""

    @tool("search_hybrid")
    def _search_hybrid(
        query: str,
        doc_ids: list[str] | None = None,
        include_deprecated: bool = True,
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
                "raw_content": h.raw_content[:1400],
            }
            for h in hits
        ]
        if fetched_context_log is not None:
            for item in compact[:5]:
                fetched_context_log.append(
                    {
                        "source": "search_hybrid",
                        "query": query,
                        "unit_id": item["unit_id"],
                        "doc_id": item["doc_id"],
                        "heading_path": item["heading_path"],
                        "raw_content": item["raw_content"][:900],
                    }
                )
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
                "raw_content": ctx.unit.raw_content[:2400],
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
        if fetched_context_log is not None:
            fetched_context_log.append(
                {
                    "source": "expand_context",
                    "unit_id": ctx.unit.unit_id,
                    "doc_id": ctx.unit.doc_id,
                    "doc_global_notes": ctx.doc_global_notes,
                    "raw_content": ctx.unit.raw_content[:1000],
                    "neighbors": payload["neighbors"][:4],
                }
            )
        return json.dumps(payload, ensure_ascii=False)

    @tool("query_table")
    def _query_table(
        doc_id: str,
        table_block_id: str,
        mode: str = "rows",
        keyword: str = "",
        start_row: int = 0,
        limit: int = 25,
    ) -> str:
        """Inspect a large table (>200 rows) stored in SQL `table_rows`.

        - `mode="profile"`: returns SQL column value distributions (distinct counts + rarest outlier values with `sample_row_index`) across ALL rows in 1 call.
        - `mode="rows"`: returns specific rows filtered by `keyword` or paginated via `start_row` and `limit`.
        """
        if str(mode or "").strip().lower() == "profile":
            ckey = (doc_id, table_block_id)
            if table_profile_cache is not None and ckey in table_profile_cache:
                prof = table_profile_cache[ckey]
            else:
                prof = profile_table(index_config, document_set_id, doc_id, table_block_id)
                if table_profile_cache is not None:
                    table_profile_cache[ckey] = prof
            return json.dumps(prof, ensure_ascii=False)
        rows = query_table(
            index_config,
            document_set_id,
            doc_id,
            table_block_id,
            keyword=keyword or None,
            start_row=max(0, start_row),
            limit=max(1, min(limit, 50)),
        )
        if fetched_context_log is not None and rows:
            fetched_context_log.append(
                {
                    "source": "query_table",
                    "doc_id": doc_id,
                    "table_block_id": table_block_id,
                    "keyword": keyword,
                    "rows": rows[:8],
                }
            )
        return json.dumps(rows, ensure_ascii=False)

    @tool("submit_candidates")
    def _submit_candidates(candidates: list[dict[str, Any]]) -> str:
        """Submit evaluated cross-document/intra-document unit pairs.

        Each item must contain: `subject`, `unit_a_id`, `unit_b_id`, `reason`, optional `value_a`, `value_b`,
        and `relation_hint` (`"suspected_conflict"` [default] or `"consistent"`).
        """
        added = 0
        for item in candidates or []:
            ua = str(item.get("unit_a_id") or "").strip()
            ub = str(item.get("unit_b_id") or "").strip()
            if not ua or not ub or ua == ub:
                continue
            raw_hint = str(item.get("relation_hint") or "suspected_conflict").strip().lower()
            hint = "consistent" if raw_hint == "consistent" else "suspected_conflict"
            collected_candidates.append(
                CandidateConflict(
                    topic_id=topic_id,
                    subject=str(item.get("subject") or "Unknown subject").strip(),
                    unit_a_id=ua,
                    unit_b_id=ub,
                    reason=str(item.get("reason") or "").strip(),
                    value_a=str(item.get("value_a") or "").strip(),
                    value_b=str(item.get("value_b") or "").strip(),
                    relation_hint=hint,  # type: ignore[arg-type]
                )
            )
            added += 1
        return json.dumps({"submitted": added})

    return [_search_hybrid, _expand_context, _query_table, _submit_candidates]
