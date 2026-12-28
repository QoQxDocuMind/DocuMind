"""Step 2 (`trace`): Bounded Mini-Agent (Step-1 Fast Submit + `relation_hint` + Cyclic Retry Context Enrichment)."""

from __future__ import annotations

import json
import re
from typing import Any

from langchain_core.messages import HumanMessage, ToolMessage

from backend.auditing.config import AuditingConfig
from backend.auditing.llm import build_cached_system_message
from backend.auditing.prompts import TRACE_SYSTEM_PROMPT
from backend.auditing.schemas import CandidateConflict
from backend.auditing.tools import create_trace_tools
from backend.indexing.config import IndexingConfig
from backend.indexing.embedder import Embedder
from backend.indexing.search import expand_context_batch, profile_table

_NUM_TOKEN_RE = re.compile(r"\d+(?:[.,]\d+)?")


def _doc_from_uid(unit_id: str) -> str:
    return unit_id.split("::")[0] if "::" in unit_id else ""


def _has_divergent_numbers(text_a: str, text_b: str) -> bool:
    """Return True if both texts state numbers/dates and their numeric sets are not identical."""
    nums_a = {n.replace(",", "") for n in _NUM_TOKEN_RE.findall(text_a or "")}
    nums_b = {n.replace(",", "") for n in _NUM_TOKEN_RE.findall(text_b or "")}
    return bool(nums_a and nums_b and nums_a != nums_b)


def _prefetch_seed_units(
    index_config: IndexingConfig,
    document_set_id: str,
    seed_unit_ids: list[str],
    table_profile_cache: dict[tuple[str, str], dict[str, Any]],
    *,
    max_units: int = 15,
    max_chars_per_unit: int = 2000,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Batch-preload `seed_unit_ids` + `doc_global_notes` + 1-hop linked comments/footnotes/tables in 1 DB call."""
    cleaned = [str(u).strip() for u in (seed_unit_ids or []) if str(u).strip()][:max_units]
    if not cleaned:
        return [], {}
    try:
        ctx_map = expand_context_batch(index_config, document_set_id, cleaned)
        out: list[dict[str, Any]] = []
        raw_by_uid: dict[str, str] = {}
        for uid in cleaned:
            ctx = ctx_map.get(uid)
            if ctx is None:
                continue
            u = ctx.unit
            full_raw = str(u.raw_content or "")
            raw_by_uid[u.unit_id] = full_raw
            linked = [
                {
                    "edge_type": n["edge_type"],
                    "unit_id": n["unit_id"],
                    "raw_content": str(n["raw_content"] or "")[:500],
                }
                for n in ctx.neighbors
                if n.get("edge_type") in ("comment", "footnote_ref", "source_table", "parent_table")
            ][:5]
            entry: dict[str, Any] = {
                "unit_id": u.unit_id,
                "doc_id": u.doc_id,
                "unit_type": u.unit_type,
                "heading_path": u.heading_path,
                "raw_content": full_raw[:max_chars_per_unit],
                "is_truncated": len(full_raw) > max_chars_per_unit,
                "table_block_id": u.table_block_id,
                "is_deprecated": u.is_deprecated,
            }
            if ctx.doc_global_notes:
                entry["doc_global_notes"] = ctx.doc_global_notes
            if linked:
                entry["linked_context"] = linked
            if u.unit_type == "table_summary" and u.table_block_id:
                ckey = (u.doc_id, str(u.table_block_id))
                if ckey not in table_profile_cache:
                    table_profile_cache[ckey] = profile_table(
                        index_config, document_set_id, u.doc_id, str(u.table_block_id)
                    )
                entry["table_profile"] = table_profile_cache[ckey]
            out.append(entry)
        return out, raw_by_uid
    except Exception:
        return [], {}


def make_trace_node(
    audit_config: AuditingConfig,
    index_config: IndexingConfig,
    embedder: Embedder,
    fast_llm: Any,
):
    """Create the LangGraph `trace` worker node invoked in parallel via `Send`."""
    cached_trace_sys = build_cached_system_message(TRACE_SYSTEM_PROMPT)

    def trace_node(state: dict[str, Any]) -> dict[str, Any]:
        set_id = str(state["document_set_id"])
        target_doc_ids = state.get("target_doc_ids")
        target_set = set(target_doc_ids) if target_doc_ids else None
        topic = state.get("topic")
        retry_task = state.get("retry_task")

        table_profile_cache: dict[tuple[str, str], dict[str, Any]] = {}
        raw_by_uid: dict[str, str] = {}
        is_retry = isinstance(retry_task, dict)
        fetched_context_log: list[dict[str, Any]] | None = [] if is_retry else None

        if is_retry:
            cand_raw = retry_task.get("candidate") or {}
            orig_cand = CandidateConflict.model_validate(cand_raw)
            topic_id = str(orig_cand.topic_id or "retry")
            excluded = retry_task.get("exclude_unit_ids") or [orig_cand.unit_a_id, orig_cand.unit_b_id]
            focus_docs = retry_task.get("focus_doc_ids") or []
            user_prompt = (
                "FOLLOW-UP CONTEXT RETRIEVAL (`NEEDS_MORE_CONTEXT`):\n"
                f"Original candidate pair: {json.dumps(cand_raw, ensure_ascii=False)}\n"
                f"Judge's follow-up question: {retry_task.get('follow_up_question', '')}\n"
                f"Already-loaded primary unit_ids (skip re-reading unless expanding neighbors): {json.dumps(excluded, ensure_ascii=False)}\n"
                f"Focus doc_ids: {json.dumps(focus_docs, ensure_ascii=False)}\n\n"
                "Use `search_hybrid(..., doc_ids=focus_docs)` or `expand_context` / `query_table` to look for any "
                "surrounding section/scope/date clarification in those documents, then call `submit_candidates` "
                "(summarize what you found or confirmed in `reason`)."
            )
        elif isinstance(topic, dict):
            topic_id = str(topic.get("topic_id") or "topic")
            preloaded, raw_by_uid = _prefetch_seed_units(
                index_config,
                set_id,
                list(topic.get("seed_unit_ids") or []),
                table_profile_cache,
            )
            user_prompt = (
                f"Investigate this AuditTopic and submit evaluated pairs (`suspected_conflict` or `consistent`):\n"
                f"{json.dumps(topic, ensure_ascii=False)}"
            )
            if target_doc_ids:
                user_prompt += (
                    f"\nDelta Audit active (`target_doc_ids`={json.dumps(target_doc_ids)}): "
                    "every submitted cross-document pair MUST include at least one unit from `target_doc_ids`."
                )
            if preloaded:
                user_prompt += (
                    "\n\nPre-loaded Seed Units (already fetched with `doc_global_notes` and `linked_context` — "
                    "if self-contained and `is_truncated` is false, call `submit_candidates` immediately on Step 1):\n"
                    f"{json.dumps(preloaded, ensure_ascii=False)}"
                )
        else:
            return {"candidates": [], "consistent_pairs": [], "inspected_topic_ids": []}

        collected: list[CandidateConflict] = []
        tools = create_trace_tools(
            index_config,
            embedder,
            set_id,
            topic_id,
            collected,
            fetched_context_log=fetched_context_log,
            table_profile_cache=table_profile_cache,
        )
        tool_map = {t.name: t for t in tools}
        llm_with_tools = fast_llm.bind_tools(tools)

        messages: list[Any] = [cached_trace_sys, HumanMessage(content=user_prompt)]
        max_steps = min(3, audit_config.trace_max_steps) if is_retry else audit_config.trace_max_steps

        submitted = False
        for step in range(max_steps):
            if step == max_steps - 1 and not submitted:
                messages.append(
                    HumanMessage(
                        content="Final step reached: call `submit_candidates` now with all evaluated pairs (or `[]` if unrelated noise)."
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

        # --- Cyclic Retry Mode: ALWAYS return the original pair enriched with `supplemental_context` & `retry_round + 1` ---
        if is_retry:
            orig_cand = CandidateConflict.model_validate(retry_task["candidate"])
            excluded_set = {orig_cand.unit_a_id, orig_cand.unit_b_id}
            dedup_supp: list[dict[str, Any]] = []
            seen_supp_uids: set[str] = set()
            for entry in fetched_context_log or []:
                uid = str(entry.get("unit_id") or "")
                if uid and uid in excluded_set and entry.get("source") == "search_hybrid":
                    continue
                if uid and uid in seen_supp_uids:
                    continue
                if uid:
                    seen_supp_uids.add(uid)
                dedup_supp.append(entry)
                if len(dedup_supp) >= 6:
                    break
            if collected:
                dedup_supp.append(
                    {"source": "trace_followup_summary", "notes": [c.reason for c in collected[:3] if c.reason]}
                )
            if not dedup_supp:
                dedup_supp.append(
                    {
                        "source": "trace_followup_summary",
                        "notes": "No additional clarifying paragraphs or scope qualifiers exist in either document.",
                    }
                )
            enriched_orig = orig_cand.model_copy(
                update={
                    "retry_round": int(orig_cand.retry_round or 0) + 1,
                    "relation_hint": "suspected_conflict",
                    "supplemental_context": list(orig_cand.supplemental_context or []) + dedup_supp,
                }
            )
            out_retry = [enriched_orig.model_dump()]
            # Also allow any genuinely new replacement pair submitted by Trace during retry
            orig_pk = (min(orig_cand.unit_a_id, orig_cand.unit_b_id), max(orig_cand.unit_a_id, orig_cand.unit_b_id))
            for c in collected:
                cpk = (min(c.unit_a_id, c.unit_b_id), max(c.unit_a_id, c.unit_b_id))
                if cpk != orig_pk:
                    da, db = _doc_from_uid(c.unit_a_id), _doc_from_uid(c.unit_b_id)
                    if target_set is not None and da not in target_set and db not in target_set:
                        continue
                    out_retry.append(
                        c.model_copy(update={"retry_round": int(orig_cand.retry_round or 0) + 1}).model_dump()
                    )
            return {"candidates": out_retry}

        # --- Normal Topic Mode: split into `candidates` (for Verify) vs `consistent_pairs` (for Report) ---
        conflict_cands: list[dict[str, Any]] = []
        consistent_out: list[dict[str, Any]] = []
        for c in collected:
            da, db = _doc_from_uid(c.unit_a_id), _doc_from_uid(c.unit_b_id)
            if target_set is not None and da and db and da not in target_set and db not in target_set:
                continue
            hint = c.relation_hint
            # Safety guardrail: if both units contain divergent numbers/dates, promote `consistent` -> `suspected_conflict`
            if hint == "consistent":
                ta = raw_by_uid.get(c.unit_a_id, "")
                tb = raw_by_uid.get(c.unit_b_id, "")
                if _has_divergent_numbers(ta, tb) or (c.value_a and c.value_b and c.value_a.strip() != c.value_b.strip()):
                    hint = "suspected_conflict"
            if hint == "consistent":
                consistent_out.append(c.model_copy(update={"relation_hint": "consistent"}).model_dump())
            else:
                conflict_cands.append(c.model_copy(update={"relation_hint": "suspected_conflict"}).model_dump())

        return {
            "candidates": conflict_cands,
            "consistent_pairs": consistent_out,
            "inspected_topic_ids": [topic_id],
        }

    return trace_node
