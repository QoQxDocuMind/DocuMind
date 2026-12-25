"""Step 1 (`plan`): Build `DocumentMap` (HNSW + Clustering) -> Batched Strong LLM -> Consolidate Topics (+ optional HITL)."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from langchain_core.messages import HumanMessage
from langgraph.types import interrupt

from backend.auditing.config import AuditingConfig
from backend.auditing.llm import build_cached_system_message
from backend.auditing.prompts import PLAN_SYSTEM_PROMPT
from backend.auditing.schemas import AuditState, PlanOutput
from backend.indexing.config import IndexingConfig
from backend.indexing.search import build_document_map

_PRIORITY_RANK = {"high": 3, "medium": 2, "low": 1}
_WORD_RE = re.compile(r"[a-z0-9\u3040-\u30ff\u4e00-\u9fff]+")


def _title_tokens(title: str) -> set[str]:
    return {t for t in _WORD_RE.findall((title or "").lower()) if len(t) >= 2}


def _dedupe_preserve(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for x in items:
        s = str(x or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _topics_should_merge(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Return True if two `AuditTopic` dicts clearly represent the same topic across batches."""
    uids_a = set(a.get("seed_unit_ids") or [])
    uids_b = set(b.get("seed_unit_ids") or [])
    if uids_a and uids_b:
        overlap = len(uids_a & uids_b)
        min_len = min(len(uids_a), len(uids_b))
        if min_len > 0 and (overlap / min_len) >= 0.5:
            return True

    toks_a = _title_tokens(str(a.get("title") or ""))
    toks_b = _title_tokens(str(b.get("title") or ""))
    if toks_a and toks_b:
        jaccard = len(toks_a & toks_b) / len(toks_a | toks_b)
        if jaccard >= 0.65:
            return True
    return False


def _consolidate_topics(raw_topics: list[dict[str, Any]], max_cap: int) -> list[dict[str, Any]]:
    """Merge duplicate/overlapping topics from parallel plan batches, sort by priority, and re-ID."""
    merged: list[dict[str, Any]] = []
    for cand in raw_topics:
        target = None
        for existing in merged:
            if _topics_should_merge(existing, cand):
                target = existing
                break
        if target is None:
            merged.append(
                {
                    **cand,
                    "seed_queries": _dedupe_preserve(list(cand.get("seed_queries") or [])),
                    "seed_unit_ids": _dedupe_preserve(list(cand.get("seed_unit_ids") or [])),
                }
            )
        else:
            # Merge into existing topic
            target["seed_queries"] = _dedupe_preserve(
                list(target.get("seed_queries") or []) + list(cand.get("seed_queries") or [])
            )[:8]
            target["seed_unit_ids"] = _dedupe_preserve(
                list(target.get("seed_unit_ids") or []) + list(cand.get("seed_unit_ids") or [])
            )
            if _PRIORITY_RANK.get(str(cand.get("priority") or "medium"), 2) > _PRIORITY_RANK.get(
                str(target.get("priority") or "medium"), 2
            ):
                target["priority"] = cand.get("priority")
            if len(str(cand.get("description") or "")) > len(str(target.get("description") or "")):
                target["description"] = cand.get("description")

    merged.sort(
        key=lambda t: (
            _PRIORITY_RANK.get(str(t.get("priority") or "medium"), 2),
            len(t.get("seed_unit_ids") or []),
        ),
        reverse=True,
    )
    capped = merged[: max(1, max_cap)]
    for idx, t in enumerate(capped, start=1):
        t["topic_id"] = f"T-{idx:03d}"
    return capped


def make_plan_node(
    audit_config: AuditingConfig,
    index_config: IndexingConfig,
    strong_llm: Any,
):
    """Create the LangGraph `plan` node (Graph Clustering -> Batched Plan -> Consolidate)."""
    structured_planner = strong_llm.with_structured_output(PlanOutput)

    def _run_batch(batch_idx: int, total_batches: int, payload: dict[str, Any], batch_cap: int) -> list[dict[str, Any]]:
        user_prompt = (
            f"Batch {batch_idx + 1}/{total_batches}. Cover every genuine cross-document cluster in this batch "
            f"(up to {batch_cap} `AuditTopic`s).\n"
            f"Detected clusters in batch: {len(payload.get('clusters') or [])}.\n"
            f"DocumentMap JSON:\n{json.dumps(payload, ensure_ascii=False)}"
        )
        plan_out: PlanOutput = structured_planner.invoke(
            [build_cached_system_message(PLAN_SYSTEM_PROMPT), HumanMessage(content=user_prompt)]
        )
        return [t.model_dump() for t in (plan_out.topics or [])[:batch_cap]]

    def plan_node(state: AuditState) -> dict[str, Any]:
        set_id = state["document_set_id"]
        target_doc_ids = state.get("target_doc_ids")

        dmap = build_document_map(
            index_config,
            set_id,
            target_doc_ids=target_doc_ids,
            top_keywords=audit_config.top_keywords,
            top_pairs=audit_config.top_similar_pairs,
            sim_threshold=audit_config.cluster_sim_threshold,
            max_edges=audit_config.cluster_max_edges,
            cluster_max_size=audit_config.cluster_max_size,
            max_clusters=max(audit_config.max_topics_cap, 200),
        )
        dmap_dict = dmap.model_dump()

        # Short-circuit if DocumentSet has no indexed documents
        if not dmap.table_of_contents:
            return {"document_map": dmap_dict, "topics": [], "retry_count": 0}

        clusters = dmap_dict.get("clusters") or []
        batch_size = max(5, audit_config.plan_batch_size)

        if not clusters:
            # Fallback when no cross-doc vector clusters exist: single call with TOC + keywords + similar_chunks
            payload = {
                "document_set_id": dmap_dict["document_set_id"],
                "target_doc_ids": dmap_dict["target_doc_ids"],
                "clusters": [],
                "cross_doc_keywords": dmap_dict["cross_doc_keywords"],
                "table_of_contents": dmap_dict["table_of_contents"],
                "similar_chunks": dmap_dict["similar_chunks"],
            }
            raw_topics = _run_batch(0, 1, payload, audit_config.max_topics_cap)
        else:
            # Slice clusters into manageable batches so Plan LLM never overflows output tokens
            cluster_batches = [clusters[i : i + batch_size] for i in range(0, len(clusters), batch_size)]
            total_batches = len(cluster_batches)
            payloads: list[tuple[int, dict[str, Any], int]] = []
            for idx, c_slice in enumerate(cluster_batches):
                p: dict[str, Any] = {
                    "document_set_id": dmap_dict["document_set_id"],
                    "target_doc_ids": dmap_dict["target_doc_ids"],
                    "clusters": c_slice,
                }
                if idx == 0:
                    p["cross_doc_keywords"] = dmap_dict["cross_doc_keywords"]
                    p["table_of_contents"] = dmap_dict["table_of_contents"]
                batch_cap = min(len(c_slice) + (5 if idx == 0 else 2), audit_config.max_topics_cap)
                payloads.append((idx, p, batch_cap))

            raw_topics = []
            if total_batches == 1:
                idx, p, bcap = payloads[0]
                raw_topics = _run_batch(idx, 1, p, bcap)
            else:
                workers = min(max(1, audit_config.max_concurrency), total_batches)
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futs = [pool.submit(_run_batch, idx, total_batches, p, bcap) for idx, p, bcap in payloads]
                    for fut in futs:
                        raw_topics.extend(fut.result())

        # Consolidate (deduplicate & merge overlapping topics across batches)
        topics = _consolidate_topics(raw_topics, audit_config.max_topics_cap)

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
