"""Step 1 (`plan`): Build scale-ready `DocumentMap` -> Fast-Thinking Batched Plan -> Lossless Guardrail & Consolidate."""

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
from backend.auditing.schemas import AuditState, AuditTopic, PlanOutput
from backend.indexing.config import IndexingConfig
from backend.indexing.search import build_document_map

_PRIORITY_RANK = {"high": 3, "medium": 2, "low": 1}
_WORD_RE = re.compile(r"[a-z0-9\u00c0-\u024f\u1e00-\u1eff\u3040-\u30ff\u4e00-\u9fff]+")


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
    if toks_a and toks_b and len(toks_a) >= 2 and len(toks_b) >= 2:
        jaccard = len(toks_a & toks_b) / len(toks_a | toks_b)
        if jaccard >= 0.72 and (not uids_a or not uids_b or bool(uids_a & uids_b)):
            return True
    return False


def _synthesize_fallback_topic(cluster: dict[str, Any]) -> dict[str, Any]:
    """Synthesize a deterministic `AuditTopic` for a valid cluster omitted by the LLM (0% accidental cluster drop)."""
    members = cluster.get("members") or []
    uids = _dedupe_preserve([str(m.get("unit_id") or "") for m in members])
    headings: list[str] = []
    for m in members:
        for h in m.get("heading_path") or []:
            hs = str(h).strip()
            if hs and hs not in headings:
                headings.append(hs)
    title_base = headings[0] if headings else f"Cross-doc cluster {', '.join((cluster.get('doc_ids') or [])[:3])}"
    max_sim = float(cluster.get("max_similarity") or 0.0)
    prio = "high" if max_sim >= 0.78 else ("medium" if max_sim >= 0.65 else "low")
    seed_qs = _dedupe_preserve(headings[:3] + [str(m.get("snippet") or "")[:80] for m in members[:2]])
    return AuditTopic(
        topic_id=str(cluster.get("cluster_id") or "T-fallback"),
        title=title_base[:140],
        check_type="cross_doc",
        priority=prio,  # type: ignore[arg-type]
        cluster_id=str(cluster.get("cluster_id") or ""),
        description=f"Auto-preserved cross-document cluster across {', '.join(cluster.get('doc_ids') or [])}.",
        seed_queries=seed_qs[:4],
        seed_unit_ids=uids,
    ).model_dump()


def _apply_lossless_cluster_guardrail(
    clusters: list[dict[str, Any]],
    raw_topics: list[dict[str, Any]],
    dropped_cluster_ids: set[str],
) -> list[dict[str, Any]]:
    """Restore any non-dropped `TopicCluster` whose units were accidentally omitted by `Plan` LLM."""
    if not clusters:
        return raw_topics

    covered_cluster_ids: set[str] = set()
    covered_unit_pairs: set[tuple[str, str]] = set()
    for t in raw_topics:
        cid = str(t.get("cluster_id") or "").strip()
        if cid:
            covered_cluster_ids.add(cid)
        uids = sorted(set(str(u) for u in (t.get("seed_unit_ids") or []) if u))
        for i in range(len(uids)):
            for j in range(i + 1, len(uids)):
                covered_unit_pairs.add((uids[i], uids[j]))

    out = list(raw_topics)
    for cl in clusters:
        cid = str(cl.get("cluster_id") or "").strip()
        if cid in dropped_cluster_ids or cid in covered_cluster_ids:
            continue
        c_uids = sorted({str(m.get("unit_id") or "") for m in (cl.get("members") or []) if m.get("unit_id")})
        if len(c_uids) < 2:
            continue
        has_pair_overlap = any(
            (c_uids[i], c_uids[j]) in covered_unit_pairs
            for i in range(len(c_uids))
            for j in range(i + 1, len(c_uids))
        )
        if not has_pair_overlap:
            out.append(_synthesize_fallback_topic(cl))
    return out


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
    """Create the LangGraph `plan` node (Scale-ready Hybrid Graph -> Low-Thinking Batched Plan -> Lossless Guardrail)."""
    planner_llm = (
        strong_llm.bind(extra_body={"reasoning": {"effort": "low"}})
        if hasattr(strong_llm, "bind")
        else strong_llm
    )
    structured_planner = planner_llm.with_structured_output(PlanOutput)
    cached_plan_sys = build_cached_system_message(PLAN_SYSTEM_PROMPT)

    def _run_batch(
        batch_idx: int, total_batches: int, payload: dict[str, Any], batch_cap: int
    ) -> tuple[list[dict[str, Any]], list[str]]:
        user_prompt = (
            f"Batch {batch_idx + 1}/{total_batches}. Cover every genuine cross-document cluster in this batch "
            f"(up to {batch_cap} `AuditTopic`s), and list any pure boilerplate cluster IDs in `dropped_cluster_ids`.\n"
            f"Detected clusters in batch: {len(payload.get('clusters') or [])}.\n"
            f"DocumentMap Slice JSON:\n{json.dumps(payload, ensure_ascii=False)}"
        )
        plan_out: PlanOutput = structured_planner.invoke([cached_plan_sys, HumanMessage(content=user_prompt)])
        topics = [t.model_dump() for t in (plan_out.topics or [])[:batch_cap]]
        dropped = [str(cid).strip() for cid in (plan_out.dropped_cluster_ids or []) if str(cid).strip()]
        return topics, dropped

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

        if not dmap.table_of_contents:
            return {"document_map": dmap_dict, "topics": [], "retry_count": 0, "pending_retries": []}

        clusters = dmap_dict.get("clusters") or []
        all_toc = dmap_dict.get("table_of_contents") or []
        toc_by_doc = {str(item.get("doc_id") or ""): item for item in all_toc}
        all_large_tables = dmap_dict.get("large_tables") or []
        batch_size = max(5, audit_config.plan_batch_size)
        max_toc_docs = max(5, audit_config.plan_max_toc_docs)

        raw_topics: list[dict[str, Any]] = []
        dropped_ids: set[str] = set()

        if not clusters:
            payload = {
                "document_set_id": dmap_dict["document_set_id"],
                "target_doc_ids": dmap_dict["target_doc_ids"],
                "clusters": [],
                "cross_doc_keywords": dmap_dict["cross_doc_keywords"],
                "table_of_contents": all_toc[:max_toc_docs],
                "large_tables": all_large_tables[:20],
                "similar_chunks": dmap_dict["similar_chunks"][:80],
            }
            t_list, d_list = _run_batch(0, 1, payload, audit_config.max_topics_cap)
            raw_topics.extend(t_list)
            dropped_ids.update(d_list)
        else:
            clustered_docs = {d for cl in clusters for d in (cl.get("doc_ids") or [])}
            unclustered_target_docs = [
                str(item.get("doc_id"))
                for item in all_toc
                if item.get("is_target") and str(item.get("doc_id")) not in clustered_docs
            ]

            cluster_batches = [clusters[i : i + batch_size] for i in range(0, len(clusters), batch_size)]
            total_batches = len(cluster_batches)
            payloads: list[tuple[int, dict[str, Any], int]] = []

            for idx, c_slice in enumerate(cluster_batches):
                batch_docs: list[str] = []
                for cl in c_slice:
                    for did in cl.get("doc_ids") or []:
                        if did not in batch_docs:
                            batch_docs.append(str(did))
                if idx == 0:
                    for did in unclustered_target_docs:
                        if did not in batch_docs:
                            batch_docs.append(did)
                scoped_toc = [toc_by_doc[d] for d in batch_docs[:max_toc_docs] if d in toc_by_doc]
                batch_doc_set = set(batch_docs)
                scoped_tables = [lt for lt in all_large_tables if str(lt.get("doc_id")) in batch_doc_set]

                p: dict[str, Any] = {
                    "document_set_id": dmap_dict["document_set_id"],
                    "target_doc_ids": dmap_dict["target_doc_ids"],
                    "clusters": c_slice,
                    "table_of_contents": scoped_toc,
                }
                if idx == 0:
                    p["cross_doc_keywords"] = dmap_dict["cross_doc_keywords"]
                if scoped_tables:
                    p["large_tables"] = scoped_tables[:15]
                batch_cap = min(len(c_slice) + (6 if idx == 0 else 3), audit_config.max_topics_cap)
                payloads.append((idx, p, batch_cap))

            if total_batches == 1:
                idx, p, bcap = payloads[0]
                t_list, d_list = _run_batch(idx, 1, p, bcap)
                raw_topics.extend(t_list)
                dropped_ids.update(d_list)
            else:
                workers = min(max(1, audit_config.max_concurrency), total_batches)
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futs = [pool.submit(_run_batch, idx, total_batches, p, bcap) for idx, p, bcap in payloads]
                    for fut in futs:
                        t_list, d_list = fut.result()
                        raw_topics.extend(t_list)
                        dropped_ids.update(d_list)

            # Lossless Cluster Guardrail: restore valid clusters accidentally omitted by LLM
            raw_topics = _apply_lossless_cluster_guardrail(clusters, raw_topics, dropped_ids)

        # Ensure every `large_tables` unit has at least one covering topic
        covered_uids = {str(u) for t in raw_topics for u in (t.get("seed_unit_ids") or [])}
        for lt in all_large_tables:
            lt_uid = str(lt.get("unit_id") or "")
            if lt_uid and lt_uid not in covered_uids:
                h_str = " > ".join(lt.get("heading_path") or []) or f"Large table in {lt.get('doc_id')}"
                raw_topics.append(
                    AuditTopic(
                        topic_id="T-table",
                        title=f"Large table audit: {h_str}"[:140],
                        check_type="cross_doc",
                        priority="high",
                        description="Profile and cross-check large SQL table columns/outlier rows against specifications.",
                        seed_queries=[h_str],
                        seed_unit_ids=[lt_uid],
                    ).model_dump()
                )

        topics = _consolidate_topics(raw_topics, audit_config.max_topics_cap)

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
