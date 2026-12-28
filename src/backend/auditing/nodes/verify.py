"""Step 3 (`verify`): Batched DB Re-hydration + Cached Table Rows + SI Unit Fast-Path + Cyclic Final Adjudication."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from backend.auditing.config import AuditingConfig
from backend.auditing.llm import (
    build_cached_system_message,
    build_multimodal_human_message,
    resolve_image_file,
)
from backend.auditing.prompts import VERIFY_SYSTEM_PROMPT
from backend.auditing.schemas import (
    AuditState,
    CandidateConflict,
    FinalVerificationVerdict,
    RetryTask,
    VerificationVerdict,
    VerifiedCandidate,
)
from backend.indexing.config import IndexingConfig
from backend.indexing.search import expand_context_batch, match_table_rows, profile_table

_NUM_UNIT_RE = re.compile(r"^\s*([+-]?\d+(?:[.,]\d+)?)\s*([a-zA-ZµμΩ%°℃]+)\s*$")
_UNIT_SCALES: dict[str, tuple[str, float]] = {
    # Frequency
    "hz": ("freq", 1.0),
    "khz": ("freq", 1e3),
    "mhz": ("freq", 1e6),
    "ghz": ("freq", 1e9),
    # Voltage
    "uv": ("volt", 1e-6),
    "µv": ("volt", 1e-6),
    "μv": ("volt", 1e-6),
    "mv": ("volt", 1e-3),
    "v": ("volt", 1.0),
    "kv": ("volt", 1e3),
    # Current
    "na": ("curr", 1e-9),
    "ua": ("curr", 1e-6),
    "µa": ("curr", 1e-6),
    "μa": ("curr", 1e-6),
    "ma": ("curr", 1e-3),
    "a": ("curr", 1.0),
    "ka": ("curr", 1e3),
    # Power
    "uw": ("pow", 1e-6),
    "µw": ("pow", 1e-6),
    "μw": ("pow", 1e-6),
    "mw": ("pow", 1e-3),
    "w": ("pow", 1.0),
    "kw": ("pow", 1e3),
    # Time
    "ns": ("time", 1e-9),
    "us": ("time", 1e-6),
    "µs": ("time", 1e-6),
    "μs": ("time", 1e-6),
    "ms": ("time", 1e-3),
    "s": ("time", 1.0),
    "sec": ("time", 1.0),
    "min": ("time", 60.0),
    "h": ("time", 3600.0),
    "hr": ("time", 3600.0),
    # Length
    "um": ("len", 1e-6),
    "µm": ("len", 1e-6),
    "μm": ("len", 1e-6),
    "mm": ("len", 1e-3),
    "cm": ("len", 1e-2),
    "m": ("len", 1.0),
    "km": ("len", 1e3),
    # Mass
    "ug": ("mass", 1e-6),
    "µg": ("mass", 1e-6),
    "μg": ("mass", 1e-6),
    "mg": ("mass", 1e-3),
    "g": ("mass", 1.0),
    "kg": ("mass", 1e3),
    # Resistance & Capacitance
    "ohm": ("res", 1.0),
    "ω": ("res", 1.0),
    "kohm": ("res", 1e3),
    "kω": ("res", 1e3),
    "mohm": ("res", 1e6),
    "mω": ("res", 1e6),
    "pf": ("cap", 1e-12),
    "nf": ("cap", 1e-9),
    "uf": ("cap", 1e-6),
    "µf": ("cap", 1e-6),
    "μf": ("cap", 1e-6),
    "mf": ("cap", 1e-3),
    # Data size (decimal SI)
    "b": ("bytes", 1.0),
    "kb": ("bytes", 1e3),
    "mb": ("bytes", 1e6),
    "gb": ("bytes", 1e9),
    "tb": ("bytes", 1e12),
    # Temperature (Celsius aliases)
    "c": ("temp_c", 1.0),
    "°c": ("temp_c", 1.0),
    "℃": ("temp_c", 1.0),
}


def _normalize_text(text: str) -> str:
    """Normalize whitespace and case for deterministic exact-match short-circuit."""
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _doc_from_uid(unit_id: str) -> str:
    return unit_id.split("::")[0] if "::" in unit_id else ""


def _are_equivalent_quantities(val_a: str, val_b: str) -> bool:
    """Deterministic Python check for mathematically identical quantities (e.g. `0.5 ms == 500 µs`)."""
    ma = _NUM_UNIT_RE.match(val_a or "")
    mb = _NUM_UNIT_RE.match(val_b or "")
    if not ma or not mb:
        return False
    u_a = _UNIT_SCALES.get(ma.group(2).lower())
    u_b = _UNIT_SCALES.get(mb.group(2).lower())
    if not u_a or not u_b or u_a[0] != u_b[0]:
        return False
    num_a = float(ma.group(1).replace(",", "")) * u_a[1]
    num_b = float(mb.group(1).replace(",", "")) * u_b[1]
    return abs(num_a - num_b) <= 1e-6 * max(1.0, abs(num_a), abs(num_b))


def _extract_rare_row_indices(prof: dict[str, Any], max_indices: int = 6) -> list[int]:
    """Collect `sample_row_index` of the rarest outlier values from a `profile_table` summary."""
    indices: list[tuple[int, int]] = []
    total = int(prof.get("total_rows") or 0)
    for col_info in (prof.get("columns") or {}).values():
        if not isinstance(col_info, dict):
            continue
        entries = col_info.get("rarest_samples") or col_info.get("values") or []
        for ent in entries[:2]:
            cnt = int(ent.get("count") or 0)
            ridx = ent.get("sample_row_index")
            if ridx is not None and 0 < cnt <= max(5, total // 10):
                indices.append((cnt, int(ridx)))
    indices.sort(key=lambda x: x[0])
    seen: list[int] = []
    for _, idx in indices:
        if idx not in seen:
            seen.append(idx)
        if len(seen) >= max_indices:
            break
    return seen


def _pack_evidence(ctx: Any) -> dict[str, Any]:
    u = ctx.unit
    linked_comments = [
        {
            "edge_type": n["edge_type"],
            "unit_id": n["unit_id"],
            "raw_content": str(n["raw_content"])[:600],
        }
        for n in ctx.neighbors
        if n.get("edge_type") in ("comment", "footnote_ref", "source_table", "parent_table")
    ]
    return {
        "unit_id": u.unit_id,
        "doc_id": u.doc_id,
        "source_file": u.source_file,
        "unit_type": u.unit_type,
        "heading_path": u.heading_path,
        "raw_content": u.raw_content,
        "source_block_ids": u.source_block_ids,
        "table_block_id": u.table_block_id,
        "image_path": u.image_path,
        "location": u.location,
        "is_deprecated": u.is_deprecated,
        "doc_global_notes": ctx.doc_global_notes,
        "linked_context": linked_comments,
    }


def make_verify_node(
    audit_config: AuditingConfig,
    index_config: IndexingConfig,
    strong_llm: Any,
):
    """Create the LangGraph `verify` node (Batched DB Re-hydration + Parallel Multimodal Judge + Final 4-Class Adjudication)."""
    high_llm = (
        strong_llm.bind(extra_body={"reasoning": {"effort": "high"}})
        if hasattr(strong_llm, "bind")
        else strong_llm
    )
    structured_judge = strong_llm.with_structured_output(VerificationVerdict)
    structured_judge_high = high_llm.with_structured_output(VerificationVerdict)
    structured_final_judge_high = high_llm.with_structured_output(FinalVerificationVerdict)
    cached_system_msg = build_cached_system_message(VERIFY_SYSTEM_PROMPT)

    def verify_node(state: AuditState) -> dict[str, Any]:
        set_id = state["document_set_id"]
        target_doc_ids = state.get("target_doc_ids")
        target_set = set(target_doc_ids) if target_doc_ids else None
        retry_count = int(state.get("retry_count") or 0)
        raw_candidates = state.get("candidates") or []
        existing_verdicts = state.get("verdicts") or []

        # 1. Pre-Verify Deduplication: skip already-finalized pairs & keep highest `retry_round` per pair
        already_finalized: set[tuple[str, str]] = set()
        for v in existing_verdicts:
            cand = v.get("candidate") or {}
            verdict_str = (v.get("verdict") or {}).get("verdict")
            if verdict_str and verdict_str != "NEEDS_MORE_CONTEXT":
                ua, ub = str(cand.get("unit_a_id") or ""), str(cand.get("unit_b_id") or "")
                if ua and ub:
                    already_finalized.add((min(ua, ub), max(ua, ub)))

        best_by_pair: dict[tuple[str, str], CandidateConflict] = {}
        pair_order: list[tuple[str, str]] = []
        for raw_c in raw_candidates:
            cand = CandidateConflict.model_validate(raw_c)
            if not cand.unit_a_id or not cand.unit_b_id or cand.unit_a_id == cand.unit_b_id:
                continue
            da, db = _doc_from_uid(cand.unit_a_id), _doc_from_uid(cand.unit_b_id)
            if target_set is not None and da and db and da not in target_set and db not in target_set:
                continue
            pair_key = (min(cand.unit_a_id, cand.unit_b_id), max(cand.unit_a_id, cand.unit_b_id))
            if pair_key in already_finalized:
                continue
            prev = best_by_pair.get(pair_key)
            if prev is None:
                best_by_pair[pair_key] = cand
                pair_order.append(pair_key)
            elif int(cand.retry_round or 0) > int(prev.retry_round or 0):
                best_by_pair[pair_key] = cand

        deduped_candidates = [best_by_pair[pk] for pk in pair_order]
        if not deduped_candidates:
            return {"verdicts": [], "pending_retries": [], "retry_count": retry_count}

        # 2. Batched DB Re-hydration: load all unique units + notes + 1-hop edges in 1 single DB batch call
        unique_uids = list({u for c in deduped_candidates for u in (c.unit_a_id, c.unit_b_id)})
        ctx_map = expand_context_batch(index_config, set_id, unique_uids)
        table_profile_cache: dict[tuple[str, str], dict[str, Any]] = {}

        new_verdicts: list[dict[str, Any]] = []
        pending_retries: list[dict[str, Any]] = []
        llm_queue: list[tuple[CandidateConflict, dict[str, Any], dict[str, Any], list[tuple[str, Path]]]] = []

        for cand in deduped_candidates:
            ctx_a = ctx_map.get(cand.unit_a_id)
            ctx_b = ctx_map.get(cand.unit_b_id)
            if ctx_a is None or ctx_b is None:
                verdict = VerificationVerdict(
                    verdict="UNRELATED",
                    subject=cand.subject,
                    summary="Referenced unit_id not found in ParadeDB.",
                    explanation="Excluded by DB Re-hydration guardrail.",
                    confidence=1.0,
                )
                new_verdicts.append(VerifiedCandidate(candidate=cand, verdict=verdict).model_dump())
                continue

            if target_set is not None and ctx_a.unit.doc_id not in target_set and ctx_b.unit.doc_id not in target_set:
                continue

            ev_a = _pack_evidence(ctx_a)
            ev_b = _pack_evidence(ctx_b)

            # 2b. Cached `table_profile` + concrete `matched_table_rows` for >200-row SQL tables
            for ev, val_own, val_other in ((ev_a, cand.value_a, cand.value_b), (ev_b, cand.value_b, cand.value_a)):
                if ev.get("unit_type") == "table_summary" and ev.get("table_block_id"):
                    ckey = (ev["doc_id"], str(ev["table_block_id"]))
                    if ckey not in table_profile_cache:
                        table_profile_cache[ckey] = profile_table(index_config, set_id, ckey[0], ckey[1])
                    prof = table_profile_cache[ckey]
                    ev["table_profile"] = prof
                    rare_idxs = _extract_rare_row_indices(prof)
                    ev["matched_table_rows"] = match_table_rows(
                        index_config,
                        set_id,
                        ckey[0],
                        ckey[1],
                        keywords=[val_own, val_other, cand.subject],
                        row_indices=rare_idxs,
                        limit=10,
                    )

            # 3. Attach original figure/chart PNGs for Multimodal Verify if present
            image_entries: list[tuple[str, Path]] = []
            for label, ev in (("Evidence A", ev_a), ("Evidence B", ev_b)):
                img_file = resolve_image_file(audit_config.runs_root, ev["doc_id"], ev.get("image_path"))
                if img_file is not None:
                    image_entries.append((label, img_file))

            # 4a. Exact Normalized Text Match short-circuit (0% LLM)
            norm_a = _normalize_text(ev_a.get("raw_content", ""))
            norm_b = _normalize_text(ev_b.get("raw_content", ""))
            if (
                not image_entries
                and norm_a
                and norm_a == norm_b
                and ev_a.get("is_deprecated") == ev_b.get("is_deprecated")
            ):
                verdict = VerificationVerdict(
                    verdict="CONSISTENT",
                    subject=cand.subject,
                    summary="Identical content across both sources (exact text match).",
                    explanation="Short-circuited deterministically without LLM call.",
                    value_a=cand.value_a,
                    value_b=cand.value_b,
                    confidence=1.0,
                )
                new_verdicts.append(
                    VerifiedCandidate(candidate=cand, verdict=verdict, evidence_a=ev_a, evidence_b=ev_b).model_dump()
                )
                continue

            # 4b. Deterministic Python SI unit-equivalence fast-consistent (0% LLM)
            if cand.value_a and cand.value_b and _are_equivalent_quantities(cand.value_a, cand.value_b):
                verdict = VerificationVerdict(
                    verdict="CONSISTENT",
                    subject=cand.subject,
                    summary=f"Equivalent values after unit conversion ({cand.value_a} == {cand.value_b}).",
                    explanation="Mathematically identical after SI unit normalization.",
                    value_a=cand.value_a,
                    value_b=cand.value_b,
                    confidence=1.0,
                )
                new_verdicts.append(
                    VerifiedCandidate(candidate=cand, verdict=verdict, evidence_a=ev_a, evidence_b=ev_b).model_dump()
                )
                continue

            llm_queue.append((cand, ev_a, ev_b, image_entries))

        def _invoke_final_4class(human_msg: Any) -> VerificationVerdict:
            final_v: FinalVerificationVerdict = structured_final_judge_high.invoke([cached_system_msg, human_msg])
            return VerificationVerdict(**final_v.model_dump(), follow_up_question="")

        def _judge_one(
            item: tuple[CandidateConflict, dict[str, Any], dict[str, Any], list[tuple[str, Path]]]
        ) -> tuple[CandidateConflict, dict[str, Any], dict[str, Any], VerificationVerdict]:
            cand, ev_a, ev_b, image_entries = item
            is_final_pass = int(cand.retry_round or 0) >= 1 or retry_count >= audit_config.verify_max_retries
            prompt_payload: dict[str, Any] = {
                "suspected_subject": cand.subject,
                "suspected_reason": cand.reason,
                "evidence_a": ev_a,
                "evidence_b": ev_b,
            }
            if cand.supplemental_context:
                prompt_payload["supplemental_context"] = cand.supplemental_context

            if is_final_pass and cand.supplemental_context:
                header = (
                    "FINAL ADJUDICATION (all available document context has been retrieved in `supplemental_context`; "
                    "make your definitive ruling among `CONFLICT`, `OUTDATED`, `CONSISTENT`, or `UNRELATED` strictly "
                    "from the literal texts without inventing unstated excuses).\n"
                )
            else:
                header = "Evaluate whether Evidence A and Evidence B represent a real conflict.\n"

            text_prompt = f"{header}Authoritative DB Evidence JSON:\n{json.dumps(prompt_payload, ensure_ascii=False)}"
            human_msg = build_multimodal_human_message(text_prompt, image_entries)

            # After retry round (or if max retries == 0 and retry already exhausted), use 4-class FinalVerificationVerdict
            if int(cand.retry_round or 0) >= 1:
                return cand, ev_a, ev_b, _invoke_final_4class(human_msg)

            judge = structured_judge_high if image_entries else structured_judge
            verdict: VerificationVerdict = judge.invoke([cached_system_msg, human_msg])

            # If model requested NEEDS_MORE_CONTEXT when retry budget is already 0/exhausted, adjudicate with 4-class high thinking
            if verdict.verdict == "NEEDS_MORE_CONTEXT" and retry_count >= audit_config.verify_max_retries:
                return cand, ev_a, ev_b, _invoke_final_4class(human_msg)

            # Confidence-Gated Escalation across all 3 primary verdicts when confidence < 0.85
            if (
                not image_entries
                and judge is not structured_judge_high
                and verdict.verdict in ("CONFLICT", "CONSISTENT", "UNRELATED")
                and float(verdict.confidence or 0.0) < 0.85
            ):
                verdict = structured_judge_high.invoke([cached_system_msg, human_msg])
                if verdict.verdict == "NEEDS_MORE_CONTEXT" and retry_count >= audit_config.verify_max_retries:
                    verdict = _invoke_final_4class(human_msg)
            return cand, ev_a, ev_b, verdict

        if llm_queue:
            workers = min(max(1, audit_config.max_concurrency), len(llm_queue))
            if workers == 1:
                results = [_judge_one(item) for item in llm_queue]
            else:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    results = list(pool.map(_judge_one, llm_queue))

            for cand, ev_a, ev_b, verdict in results:
                if verdict.verdict == "NEEDS_MORE_CONTEXT" and retry_count < audit_config.verify_max_retries:
                    q = verdict.follow_up_question.strip() or f"Clarify scope and context for {cand.subject}"
                    pending_retries.append(
                        RetryTask(
                            candidate=cand,
                            follow_up_question=q,
                            exclude_unit_ids=[cand.unit_a_id, cand.unit_b_id],
                            focus_doc_ids=sorted({ev_a["doc_id"], ev_b["doc_id"]}),
                        ).model_dump()
                    )
                    continue

                new_verdicts.append(
                    VerifiedCandidate(
                        candidate=cand,
                        verdict=verdict,
                        evidence_a=ev_a,
                        evidence_b=ev_b,
                    ).model_dump()
                )

        return {
            "verdicts": new_verdicts,
            "pending_retries": pending_retries,
            "retry_count": retry_count + (1 if pending_retries else 0),
        }

    return verify_node
