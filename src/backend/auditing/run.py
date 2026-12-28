"""Entry points for `backend.auditing` (`run_audit` and HITL `resume_audit`) with bounded checkpointer memory."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from backend.auditing.config import AuditingConfig
from backend.auditing.graph import build_audit_graph
from backend.auditing.llm import create_fast_llm, create_strong_llm
from backend.auditing.schemas import AuditReport
from backend.indexing.config import IndexingConfig
from backend.indexing.embedder import Embedder, create_embedder

# Shared in-memory checkpointer ONLY for HITL `require_plan_approval=True` runs awaiting resume
_HITL_CHECKPOINTER = MemorySaver()
_HITL_ACTIVE_THREADS: deque[str] = deque()
_MAX_HITL_THREADS = 32


def _evict_checkpointer_thread(cp: Any, thread_id: str) -> None:
    """Release stored checkpoints for a completed `thread_id` so long-running servers never leak RAM."""
    if hasattr(cp, "delete_thread"):
        try:
            cp.delete_thread(thread_id)
            return
        except Exception:
            pass
    storage = getattr(cp, "storage", None)
    if isinstance(storage, dict):
        storage.pop(thread_id, None)
    writes = getattr(cp, "writes", None)
    if isinstance(writes, dict):
        for k in [k for k in writes if isinstance(k, tuple) and k and k[0] == thread_id]:
            writes.pop(k, None)


def _make_run_id(document_set_id: str) -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    safe_set = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in document_set_id)[:32]
    return f"{safe_set}_{ts}_{uuid4().hex[:6]}"


def run_audit(
    document_set_id: str,
    *,
    target_doc_ids: list[str] | None = None,
    audit_config: AuditingConfig | None = None,
    index_config: IndexingConfig | None = None,
    embedder: Embedder | None = None,
    strong_llm: Any | None = None,
    fast_llm: Any | None = None,
    checkpointer: Any | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Run Full (`target_doc_ids=None`) or Delta (`target_doc_ids=[...]`) cross-document audit."""
    acfg = audit_config or AuditingConfig.from_env()
    icfg = index_config or IndexingConfig.from_env()
    emb = embedder or create_embedder(icfg)
    s_llm = strong_llm or create_strong_llm(acfg)
    f_llm = fast_llm or create_fast_llm(acfg)
    rid = run_id or _make_run_id(document_set_id)

    # Use ephemeral local MemorySaver for non-HITL runs so 100% of state memory is freed upon return
    if checkpointer is not None:
        cp = checkpointer
    elif acfg.require_plan_approval:
        cp = _HITL_CHECKPOINTER
        _HITL_ACTIVE_THREADS.append(rid)
        while len(_HITL_ACTIVE_THREADS) > _MAX_HITL_THREADS:
            old_tid = _HITL_ACTIVE_THREADS.popleft()
            if old_tid != rid:
                _evict_checkpointer_thread(_HITL_CHECKPOINTER, old_tid)
    else:
        cp = MemorySaver()

    app = build_audit_graph(
        audit_config=acfg,
        index_config=icfg,
        embedder=emb,
        strong_llm=s_llm,
        fast_llm=f_llm,
        checkpointer=cp,
    )
    invoke_cfg = {
        "configurable": {"thread_id": rid},
        "max_concurrency": acfg.max_concurrency,
    }
    initial_state = {
        "run_id": rid,
        "document_set_id": document_set_id,
        "target_doc_ids": target_doc_ids,
        "candidates": [],
        "consistent_pairs": [],
        "inspected_topic_ids": [],
        "verdicts": [],
        "pending_retries": [],
        "retry_count": 0,
    }

    result = app.invoke(initial_state, config=invoke_cfg)
    if "__interrupt__" in result:
        intr = result["__interrupt__"][0]
        val = getattr(intr, "value", intr)
        return {
            "status": "awaiting_plan_approval",
            "run_id": rid,
            "document_set_id": document_set_id,
            "topics": val.get("topics") if isinstance(val, dict) else [],
        }

    report_obj = AuditReport.model_validate(result["report"])
    if checkpointer is None:
        _evict_checkpointer_thread(cp, rid)
    return {
        "status": "done",
        "run_id": rid,
        "report_path": result.get("report_path", ""),
        "report": report_obj.model_dump(),
    }


def resume_audit(
    run_id: str,
    approved_topics: list[dict[str, Any]],
    *,
    audit_config: AuditingConfig | None = None,
    index_config: IndexingConfig | None = None,
    embedder: Embedder | None = None,
    strong_llm: Any | None = None,
    fast_llm: Any | None = None,
    checkpointer: Any | None = None,
) -> dict[str, Any]:
    """Resume an interrupted HITL audit run with human-approved `topics`."""
    acfg = audit_config or AuditingConfig.from_env()
    icfg = index_config or IndexingConfig.from_env()
    emb = embedder or create_embedder(icfg)
    s_llm = strong_llm or create_strong_llm(acfg)
    f_llm = fast_llm or create_fast_llm(acfg)
    cp = checkpointer or _HITL_CHECKPOINTER

    app = build_audit_graph(
        audit_config=acfg,
        index_config=icfg,
        embedder=emb,
        strong_llm=s_llm,
        fast_llm=f_llm,
        checkpointer=cp,
    )
    invoke_cfg = {
        "configurable": {"thread_id": run_id},
        "max_concurrency": acfg.max_concurrency,
    }
    result = app.invoke(Command(resume=approved_topics), config=invoke_cfg)
    report_obj = AuditReport.model_validate(result["report"])
    if checkpointer is None:
        _evict_checkpointer_thread(cp, run_id)
    return {
        "status": "done",
        "run_id": run_id,
        "report_path": result.get("report_path", ""),
        "report": report_obj.model_dump(),
    }
