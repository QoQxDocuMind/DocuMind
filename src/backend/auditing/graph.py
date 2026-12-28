"""LangGraph `StateGraph`: `plan -> Send(trace) -> verify <--> trace (max 1) -> report`."""

from __future__ import annotations

from typing import Any

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from backend.auditing.config import AuditingConfig
from backend.auditing.nodes.plan import make_plan_node
from backend.auditing.nodes.report import make_report_node
from backend.auditing.nodes.trace import make_trace_node
from backend.auditing.nodes.verify import make_verify_node
from backend.auditing.schemas import AuditState
from backend.indexing.config import IndexingConfig
from backend.indexing.embedder import Embedder


def build_audit_graph(
    *,
    audit_config: AuditingConfig,
    index_config: IndexingConfig,
    embedder: Embedder,
    strong_llm: Any,
    fast_llm: Any,
    checkpointer: Any | None = None,
):
    """Compile the 4-node cyclic LangGraph auditing workflow."""
    graph = StateGraph(AuditState)

    graph.add_node("plan", make_plan_node(audit_config, index_config, strong_llm))
    graph.add_node("trace", make_trace_node(audit_config, index_config, embedder, fast_llm))
    graph.add_node("verify", make_verify_node(audit_config, index_config, strong_llm))
    graph.add_node("report", make_report_node(audit_config))

    def _route_after_plan(state: AuditState) -> list[Send] | str:
        topics = state.get("topics") or []
        if not topics:
            return "report"
        set_id = state["document_set_id"]
        target_doc_ids = state.get("target_doc_ids")
        return [
            Send(
                "trace",
                {
                    "document_set_id": set_id,
                    "target_doc_ids": target_doc_ids,
                    "topic": t,
                },
            )
            for t in topics
        ]

    def _route_after_verify(state: AuditState) -> list[Send] | str:
        pending = state.get("pending_retries") or []
        if pending:
            set_id = state["document_set_id"]
            target_doc_ids = state.get("target_doc_ids")
            return [
                Send(
                    "trace",
                    {
                        "document_set_id": set_id,
                        "target_doc_ids": target_doc_ids,
                        "retry_task": rt,
                    },
                )
                for rt in pending
            ]
        return "report"

    graph.add_edge(START, "plan")
    graph.add_conditional_edges("plan", _route_after_plan, ["trace", "report"])
    graph.add_edge("trace", "verify")
    graph.add_conditional_edges("verify", _route_after_verify, ["trace", "report"])
    graph.add_edge("report", END)

    return graph.compile(checkpointer=checkpointer or MemorySaver())
