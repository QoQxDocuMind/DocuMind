"""Step 3 (`verify`): DB Re-hydration + Unit Normalization + Independent Multimodal Strong LLM Judge."""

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
    RetryTask,
    VerificationVerdict,
    VerifiedCandidate,
)
from backend.indexing.config import IndexingConfig
from backend.indexing.search import expand_context

_NUM_UNIT_RE = re.compile(r"^\s*([+-]?\d+(?:[.,]\d+)?)\s*([a-zA-ZµμΩ%°℃]+)\s*$")
_UNIT_SCALES: dict[str, tuple[str, float]] = {
    "hz": ("freq", 1.0),
    "khz": ("freq", 1e3),
    "mhz": ("freq", 1e6),
    "ghz": ("freq", 1e9),
    "mv": ("volt", 1e-3),
    "v": ("volt", 1.0),
    "kv": ("volt", 1e3),
    "ua": ("curr", 1e-6),
    "µa": ("curr", 1e-6),
    "μa": ("curr", 1e-6),
    "ma": ("curr", 1e-3),
    "a": ("curr", 1.0),
    "ka": ("curr", 1e3),
    "mw": ("pow", 1e-3),
    "w": ("pow", 1.0),
    "kw": ("pow", 1e3),
    "ms": ("time", 1e-3),
    "s": ("time", 1.0),
    "mm": ("len", 1e-3),
    "cm": ("len", 1e-2),
    "m": ("len", 1.0),
    "km": ("len", 1e3),
    "mg": ("mass", 1e-3),
    "g": ("mass", 1.0),
    "kg": ("mass", 1e3),
}


def _normalize_text(text: str) -> str:
    """Normalize whitespace and case for deterministic exact-match short-circuit."""
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _are_equivalent_quantities(val_a: str, val_b: str) -> bool:
    """Deterministic Python check for mathematically identical quantities (e.g. `2200 kHz == 2.2 MHz`)."""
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


def _pack_evidence(ctx: Any) -> dict[str, Any]:
    u = ctx.unit
    linked_comments = [
        {
            "edge_type": n["edge_type"],
            "unit_id": n["unit_id"],
            "raw_content": str(n["raw_content"])[:600],
        }
        for n in ctx.neighbors
        if n.get("edge_type") in ("comment", "footnote_ref", "source_table")
    ]
    return {
        "unit_id": u.unit_id,
        "doc_id": u.doc_id,
        "source_file": u.source_file,
        "unit_type": u.unit_type,
        "heading_path": u.heading_path,
        "raw_content": u.raw_content,
        "source_block_ids": u.source_block_ids,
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
    """Create the LangGraph `verify` node (Pre-Dedupe + Exact/Unit Fast-Consistent + Parallel Multimodal Judge)."""
    structured_judge = strong_llm.with_structured_output(VerificationVerdict)
    structured_judge_high = (
        strong_llm.bind(extra_body={"reasoning": {"effort": "high"}}).with_structured_output(VerificationVerdict)
        if hasattr(strong_llm, "bind")
        else structured_judge
    )
    cached_system_msg = build_cached_system_message(VERIFY_SYSTEM_PROMPT)

    def verify_node(state: AuditState) -> dict[str, Any]:
        set_id = state["document_set_id"]
        retry_count = int(state.get("retry_count") or 0)
        raw_candidates = state.get("candidates") or []
        existing_verdicts = state.get("verdicts") or []

        # 1. Pre-Verify Deduplication: track finalized pairs & deduplicate current batch by (min_id, max_id)
        already_finalized: set[tuple[str, str]] = set()
        for v in existing_verdicts:
            cand = v.get("candidate") or {}
            verdict_str = (v.get("verdict") or {}).get("verdict")
            if verdict_str != "NEEDS_MORE_CONTEXT":
                ua, ub = str(cand.get("unit_a_id") or ""), str(cand.get("unit_b_id") or "")
                if ua and ub:
                    already_finalized.add((min(ua, ub), max(ua, ub)))

        deduped_candidates: list[CandidateConflict] = []
        seen_batch: set[tuple[str, str]] = set()
        for raw_c in raw_candidates:
            cand = CandidateConflict.model_validate(raw_c)
            pair_key = (min(cand.unit_a_id, cand.unit_b_id), max(cand.unit_a_id, cand.unit_b_id))
            if cand.unit_a_id == cand.unit_b_id or pair_key in already_finalized or pair_key in seen_batch:
                continue
            seen_batch.add(pair_key)
            deduped_candidates.append(cand)

        new_verdicts: list[dict[str, Any]] = []
        pending_retries: list[dict[str, Any]] = []
        llm_queue: list[tuple[CandidateConflict, dict[str, Any], dict[str, Any], list[tuple[str, Path]]]] = []

        for cand in deduped_candidates:
            # 2. DB Re-hydration: load authoritative raw evidence directly from ParadeDB
            ctx_a = expand_context(index_config, set_id, cand.unit_a_id)
            ctx_b = expand_context(index_config, set_id, cand.unit_b_id)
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

            ev_a = _pack_evidence(ctx_a)
            ev_b = _pack_evidence(ctx_b)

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

            # 4b. Deterministic Python unit-equivalence fast-consistent (0% LLM)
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

        def _judge_one(
            item: tuple[CandidateConflict, dict[str, Any], dict[str, Any], list[tuple[str, Path]]]
        ) -> tuple[CandidateConflict, dict[str, Any], dict[str, Any], VerificationVerdict]:
            cand, ev_a, ev_b, image_entries = item
            prompt_payload = {
                "suspected_subject": cand.subject,
                "suspected_reason": cand.reason,
                "evidence_a": ev_a,
                "evidence_b": ev_b,
            }
            text_prompt = (
                "Evaluate whether Evidence A and Evidence B represent a real conflict.\n"
                f"Authoritative DB Evidence JSON:\n{json.dumps(prompt_payload, ensure_ascii=False)}"
            )
            human_msg = build_multimodal_human_message(text_prompt, image_entries)
            # Adaptive thinking: use default (medium) for text pairs, elevate to high for multimodal image/chart pairs
            judge = structured_judge_high if image_entries else structured_judge
            verdict: VerificationVerdict = judge.invoke([cached_system_msg, human_msg])
            return cand, ev_a, ev_b, verdict

        if llm_queue:
            workers = min(max(1, audit_config.max_concurrency), len(llm_queue))
            if workers == 1:
                results = [_judge_one(item) for item in llm_queue]
            else:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    results = list(pool.map(_judge_one, llm_queue))

            for cand, ev_a, ev_b, verdict in results:
                # Loop 2 guardrail: allow NEEDS_MORE_CONTEXT retry at most `verify_max_retries` times
                if verdict.verdict == "NEEDS_MORE_CONTEXT":
                    if retry_count < audit_config.verify_max_retries and verdict.follow_up_question.strip():
                        pending_retries.append(
                            RetryTask(
                                candidate=cand,
                                follow_up_question=verdict.follow_up_question.strip(),
                                exclude_unit_ids=[cand.unit_a_id, cand.unit_b_id],
                                focus_doc_ids=sorted({ev_a["doc_id"], ev_b["doc_id"]}),
                            ).model_dump()
                        )
                        continue
                    # Exhausted retry budget -> finalize as UNRELATED rather than looping
                    verdict = verdict.model_copy(
                        update={
                            "verdict": "UNRELATED",
                            "explanation": (verdict.explanation or "") + " (Insufficient context after max retries.)",
                        }
                    )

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
