"""Step 1 (`plan`): Build `DocumentMap` -> Strong LLM generates `list[AuditTopic]` (+ optional HITL)."""

from __future__ import annotations

import json
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.types import interrupt

from backend.auditing.config import AuditingConfig
from backend.auditing.prompts import PLAN_SYSTEM_PROMPT
from backend.auditing.schemas import AuditState, PlanOutput
from backend.indexing.config import IndexingConfig
from backend.indexing.search import build_document_map


def make_plan_node(
    audit_config: AuditingConfig,
    index_config: IndexingConfig,
    strong_llm: Any,
):
    """Create the LangGraph `plan` node."""
    structured_planner = strong_llm.with_structured_output(PlanOutput)

    def plan_node(state: AuditState) -> dict[str, Any]:
        set_id = state["document_set_id"]
        target_doc_ids = state.get("target_doc_ids")

        dmap = build_document_map(
            index_config,
            set_id,
            target_doc_ids=target_doc_ids,
            top_keywords=audit_config.top_keywords,
            top_pairs=audit_config.top_similar_pairs,
        )
        dmap_dict = dmap.model_dump()

        # Short-circuit if DocumentSet has no indexed documents
        if not dmap.table_of_contents:
            return {"document_map": dmap_dict, "topics": [], "retry_count": 0}

        user_prompt = (
            f"Generate up to {audit_config.max_topics} focused `AuditTopic`s for this DocumentSet.\n"
            f"DocumentMap JSON:\n{json.dumps(dmap_dict, ensure_ascii=False)}"
        )
        plan_out: PlanOutput = structured_planner.invoke(
            [SystemMessage(content=PLAN_SYSTEM_PROMPT), HumanMessage(content=user_prompt)]
        )
        topics = [t.model_dump() for t in (plan_out.topics or [])[: audit_config.max_topics]]

        # Optional HITL 1: pause for human approval/editing of the audit plan
        if audit_config.require_plan_approval:
            approved = interrupt(
                {
                    "kind": "plan_approval",
                    "document_set_id": set_id,
                    "topics": topics,
                }
            )
            if isinstance(approved, list):
                topics = approved

        return {
            "document_map": dmap_dict,
            "topics": topics,
            "retry_count": 0,
            "pending_retries": [],
        }

    return plan_node
