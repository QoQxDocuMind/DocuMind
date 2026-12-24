"""Step 2 (`trace`): Single bounded Mini-Agent (Fast Model + 4 ParadeDB tools, `max_steps=5`)."""

from __future__ import annotations

import json
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

from backend.auditing.config import AuditingConfig
from backend.auditing.prompts import TRACE_SYSTEM_PROMPT
from backend.auditing.schemas import CandidateConflict
from backend.auditing.tools import create_trace_tools
from backend.indexing.config import IndexingConfig
from backend.indexing.embedder import Embedder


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
            user_prompt = (
                f"Investigate this AuditTopic and submit all plausible conflict candidates:\n"
                f"{json.dumps(topic, ensure_ascii=False)}"
            )
        else:
            return {"candidates": []}

        collected: list[CandidateConflict] = []
        tools = create_trace_tools(index_config, embedder, set_id, topic_id, collected)
        tool_map = {t.name: t for t in tools}
        llm_with_tools = fast_llm.bind_tools(tools)

        messages: list[Any] = [
            SystemMessage(content=TRACE_SYSTEM_PROMPT),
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
