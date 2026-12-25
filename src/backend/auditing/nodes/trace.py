"""Step 2 (`trace`): Single bounded Mini-Agent (Fast Model + 4 ParadeDB tools, `max_steps=5`)."""

from __future__ import annotations

import json
from typing import Any

from langchain_core.messages import HumanMessage, ToolMessage

from backend.auditing.config import AuditingConfig
from backend.auditing.llm import build_cached_system_message
from backend.auditing.prompts import TRACE_SYSTEM_PROMPT
from backend.auditing.schemas import CandidateConflict
from backend.auditing.tools import create_trace_tools
from backend.indexing.config import IndexingConfig
from backend.indexing.db import get_connection
from backend.indexing.embedder import Embedder


def _prefetch_seed_units(
    index_config: IndexingConfig,
    document_set_id: str,
    seed_unit_ids: list[str],
    *,
    max_units: int = 12,
    max_chars_per_unit: int = 1200,
) -> list[dict[str, Any]]:
    """Pre-load raw content of `seed_unit_ids` in a single SQL query (0 tool calls)."""
    cleaned = [str(u).strip() for u in (seed_unit_ids or []) if str(u).strip()][:max_units]
    if not cleaned:
        return []
    try:
        with get_connection(index_config.database_url) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT unit_id, doc_id, unit_type, heading_path, raw_content, table_block_id, is_deprecated
                    FROM units
                    WHERE document_set_id = %s
                      AND unit_id = ANY(%s)
                    ORDER BY doc_id ASC, unit_order ASC
                    """,
                    (document_set_id, cleaned),
                )
                rows = cur.fetchall()
        return [
            {
                "unit_id": r[0],
                "doc_id": r[1],
                "unit_type": r[2],
                "heading_path": list(r[3] or []),
                "raw_content": str(r[4] or "")[:max_chars_per_unit],
                "table_block_id": r[5],
                "is_deprecated": bool(r[6]),
            }
            for r in rows
        ]
    except Exception:
        return []


def make_trace_node(
    audit_config: AuditingConfig,
    index_config: IndexingConfig,
    embedder: Embedder,
    fast_llm: Any,
):
    """Create the LangGraph `trace` worker node invoked in parallel via `Send`."""

    def trace_node(state: dict[str, Any]) -> dict[str, Any]:
        set_id = str(state["document_set_id"])
        topic = state.get("topic")
        retry_task = state.get("retry_task")

        if isinstance(retry_task, dict):
            cand = retry_task.get("candidate") or {}
            topic_id = str(cand.get("topic_id") or "retry")
            excluded = retry_task.get("exclude_unit_ids") or []
            focus_docs = retry_task.get("focus_doc_ids") or []
            user_prompt = (
                "FOLLOW-UP CONTEXT RETRIEVAL (`NEEDS_MORE_CONTEXT`):\n"
                f"Previous candidate: {json.dumps(cand, ensure_ascii=False)}\n"
                f"Judge's follow-up question: {retry_task.get('follow_up_question', '')}\n"
                f"Already-read unit_ids (DO NOT re-fetch): {json.dumps(excluded, ensure_ascii=False)}\n"
                f"Focus doc_ids: {json.dumps(focus_docs, ensure_ascii=False)}\n\n"
                "Use `search_hybrid(..., doc_ids=focus_docs)`, `expand_context`, or `query_table` to find the missing "
                "scope/condition or better matching unit_id, then call `submit_candidates` with the refined pair."
            )
        elif isinstance(topic, dict):
            topic_id = str(topic.get("topic_id") or "topic")
            preloaded = _prefetch_seed_units(
                index_config,
                set_id,
                list(topic.get("seed_unit_ids") or []),
            )
            user_prompt = (
                f"Investigate this AuditTopic and submit all plausible conflict candidates:\n"
                f"{json.dumps(topic, ensure_ascii=False)}"
            )
            if preloaded:
                user_prompt += (
                    "\n\nPre-loaded Seed Units (already fetched from DB — inspect ALL of them carefully first; "
                    "use `search_hybrid` only to find additional missing docs/codes, `expand_context` only if you need "
                    "surrounding notes/comments/neighbors, and `query_table` for large tables):\n"
                    f"{json.dumps(preloaded, ensure_ascii=False)}"
                )
        else:
            return {"candidates": []}

        collected: list[CandidateConflict] = []
        tools = create_trace_tools(index_config, embedder, set_id, topic_id, collected)
        tool_map = {t.name: t for t in tools}
        llm_with_tools = fast_llm.bind_tools(tools)

        messages: list[Any] = [
            build_cached_system_message(TRACE_SYSTEM_PROMPT),
            HumanMessage(content=user_prompt),
        ]

        submitted = False
        for step in range(audit_config.trace_max_steps):
            # On the final allowed step, remind the model to submit its candidates now
            if step == audit_config.trace_max_steps - 1 and not submitted:
                messages.append(
                    HumanMessage(
                        content="Final step reached: call `submit_candidates` now with all plausible candidates found (or an empty list if none)."
                    )
                )
            ai_msg = llm_with_tools.invoke(messages)
            messages.append(ai_msg)

            tool_calls = getattr(ai_msg, "tool_calls", None) or []
            if not tool_calls:
                break

            for tc in tool_calls:
                name = str(tc.get("name") or "")
                args = tc.get("args") or {}
                call_id = str(tc.get("id") or f"call_{step}_{name}")
                tool_fn = tool_map.get(name)
                if tool_fn is None:
                    result_str = json.dumps({"error": f"Unknown tool '{name}'"})
                else:
                    try:
                        result_str = str(tool_fn.invoke(args))
                    except Exception as exc:
                        result_str = json.dumps({"error": f"{type(exc).__name__}: {exc}"})
                    if name == "submit_candidates":
                        submitted = True
                messages.append(ToolMessage(content=result_str, tool_call_id=call_id))

            if submitted:
                break

        return {"candidates": [c.model_dump() for c in collected]}

    return trace_node
