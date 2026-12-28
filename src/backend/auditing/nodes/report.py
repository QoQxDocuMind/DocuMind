"""Step 4 (`report`): Smart deduplication, Delta scoping, clean `related_links`, Matrix pivot, `audit_report.json`."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

from backend.auditing.config import AuditingConfig
from backend.auditing.schemas import (
    AuditEvidence,
    AuditFinding,
    AuditReport,
    AuditState,
    AuditTopic,
    IssueGroup,
    MatrixCell,
    MatrixRow,
    RelatedLink,
)

_SEVERITY_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1}
_TOK_RE = re.compile(r"[a-z0-9\u00c0-\u024f\u1e00-\u1eff\u3040-\u30ff\u4e00-\u9fff]+")


def _doc_from_uid(unit_id: str) -> str:
    return unit_id.split("::")[0] if "::" in unit_id else ""


def _in_delta_scope(doc_a: str, doc_b: str, target_set: set[str] | None) -> bool:
    if target_set is None:
        return True
    return (doc_a in target_set) or (doc_b in target_set)


def _same_issue_on_pair(item_a: dict[str, Any], item_b: dict[str, Any]) -> bool:
    """Return True if two findings on the exact same `(unit_a, unit_b)` describe the same underlying issue."""
    va, vb = item_a.get("verdict") or {}, item_b.get("verdict") or {}
    sa = {t for t in _TOK_RE.findall(str(va.get("subject") or "").lower()) if len(t) >= 2}
    sb = {t for t in _TOK_RE.findall(str(vb.get("subject") or "").lower()) if len(t) >= 2}
    if not sa or not sb:
        return True
    jacc = len(sa & sb) / max(1, len(sa | sb))
    if jacc >= 0.35:
        return True
    val_a1 = str(va.get("value_a") or "").strip().lower()
    val_b1 = str(vb.get("value_a") or "").strip().lower()
    if val_a1 and val_b1 and (val_a1 == val_b1 or val_a1 in val_b1 or val_b1 in val_a1):
        return True
    return False


def _format_loc_suffix(loc: dict[str, Any], fallback_idx: int) -> str:
    if loc.get("page_no") is not None:
        return f"p.{loc['page_no']}"
    if loc.get("slide_no") is not None:
        return f"slide {loc['slide_no']}"
    if loc.get("sheet"):
        return str(loc["sheet"])
    return f"#{fallback_idx}"


def _to_evidence(ev_dict: dict[str, Any], value: str) -> AuditEvidence:
    return AuditEvidence(
        unit_id=str(ev_dict.get("unit_id") or ""),
        doc_id=str(ev_dict.get("doc_id") or ""),
        source_file=str(ev_dict.get("source_file") or ev_dict.get("doc_id") or ""),
        unit_type=str(ev_dict.get("unit_type") or "text"),
        heading_path=list(ev_dict.get("heading_path") or []),
        quote=str(ev_dict.get("raw_content") or "")[:1200],
        value=value,
        source_block_ids=list(ev_dict.get("source_block_ids") or []),
        image_path=ev_dict.get("image_path"),
        location=dict(ev_dict.get("location") or {}),
        is_deprecated=bool(ev_dict.get("is_deprecated", False)),
    )


def _group_root_causes(findings: list[AuditFinding]) -> list[IssueGroup]:
    """Group findings sharing a common root-cause `unit_id` (within the same verdict & category)."""
    if not findings:
        return []

    degree: dict[tuple[str, str, str], int] = {}
    for f in findings:
        for ev in f.evidences:
            if ev.unit_id:
                k = (ev.unit_id, f.verdict, f.category)
                degree[k] = degree.get(k, 0) + 1

    buckets: dict[tuple[str, str, str], list[AuditFinding]] = {}
    for f in findings:
        best_ev = None
        best_deg = -1
        for ev in f.evidences:
            if not ev.unit_id:
                continue
            d = degree.get((ev.unit_id, f.verdict, f.category), 0)
            if d > best_deg:
                best_deg = d
                best_ev = ev
        root_uid = best_ev.unit_id if best_ev else f.finding_id
        bkey = (root_uid, f.verdict, f.category)
        buckets.setdefault(bkey, []).append(f)

    groups: list[IssueGroup] = []
    for (root_uid, verdict, category), items in buckets.items():
        items_sorted = sorted(
            items,
            key=lambda x: (_SEVERITY_RANK.get(x.severity, 0), x.confidence),
            reverse=True,
        )
        lead = items_sorted[0]
        root_doc = ""
        affected_docs: set[str] = set()
        for it in items_sorted:
            for ev in it.evidences:
                if ev.doc_id:
                    affected_docs.add(ev.doc_id)
                if ev.unit_id == root_uid and ev.doc_id:
                    root_doc = ev.doc_id
        groups.append(
            IssueGroup(
                group_id="",
                verdict=lead.verdict,
                severity=lead.severity,
                category=lead.category,
                root_unit_id=root_uid,
                root_doc_id=root_doc or (lead.evidences[0].doc_id if lead.evidences else ""),
                subject=lead.subject,
                summary=lead.summary,
                finding_ids=[it.finding_id for it in items_sorted],
                affected_doc_ids=sorted(affected_docs),
                finding_count=len(items_sorted),
            )
        )

    groups.sort(
        key=lambda g: (_SEVERITY_RANK.get(g.severity, 0), g.finding_count),
        reverse=True,
    )
    for idx, g in enumerate(groups, start=1):
        g.group_id = f"G-{idx:04d}"
    return groups


def make_report_node(audit_config: AuditingConfig):
    """Create the LangGraph `report` node (100% deterministic Python)."""

    def report_node(state: AuditState) -> dict[str, Any]:
        run_id = state["run_id"]
        set_id = state["document_set_id"]
        target_doc_ids = state.get("target_doc_ids")
        target_set = set(target_doc_ids) if target_doc_ids else None
        topics = [AuditTopic.model_validate(t) for t in (state.get("topics") or [])]
        raw_verdicts = state.get("verdicts") or []
        trace_consistent_pairs = state.get("consistent_pairs") or []
        inspected_topic_ids = set(state.get("inspected_topic_ids") or [])
        dmap = state.get("document_map") or {}

        # Index unit metadata from `DocumentMap` clusters & similar_chunks for lightweight snippet lookup
        unit_meta_lookup: dict[str, dict[str, Any]] = {}
        for cl in dmap.get("clusters") or []:
            for m in cl.get("members") or []:
                uid = str(m.get("unit_id") or "")
                if uid and uid not in unit_meta_lookup:
                    unit_meta_lookup[uid] = {
                        "doc_id": str(m.get("doc_id") or _doc_from_uid(uid)),
                        "heading_path": list(m.get("heading_path") or []),
                        "snippet": str(m.get("snippet") or ""),
                    }
        for pair in dmap.get("similar_chunks") or []:
            ua, ub = str(pair.get("unit_a_id") or ""), str(pair.get("unit_b_id") or "")
            if ua and ua not in unit_meta_lookup:
                unit_meta_lookup[ua] = {
                    "doc_id": str(pair.get("doc_a") or _doc_from_uid(ua)),
                    "heading_path": list(pair.get("heading_a") or []),
                    "snippet": str(pair.get("snippet_a") or ""),
                }
            if ub and ub not in unit_meta_lookup:
                unit_meta_lookup[ub] = {
                    "doc_id": str(pair.get("doc_b") or _doc_from_uid(ub)),
                    "heading_path": list(pair.get("heading_b") or []),
                    "snippet": str(pair.get("snippet_b") or ""),
                }

        # 1. Partition verdicts & smart-deduplicate CONFLICT / OUTDATED findings (preserving distinct multi-param issues)
        by_unit_pair: dict[tuple[str, str], list[dict[str, Any]]] = {}
        consistent_items: list[dict[str, Any]] = []
        unrelated_unit_pairs: set[tuple[str, str]] = set()
        unrelated_count = 0

        for item in raw_verdicts:
            v = item.get("verdict") or {}
            vtype = v.get("verdict")
            cand = item.get("candidate") or {}
            ua, ub = str(cand.get("unit_a_id") or ""), str(cand.get("unit_b_id") or "")
            ev_a, ev_b = item.get("evidence_a") or {}, item.get("evidence_b") or {}
            da = str(ev_a.get("doc_id") or _doc_from_uid(ua))
            db = str(ev_b.get("doc_id") or _doc_from_uid(ub))
            if da and db and not _in_delta_scope(da, db, target_set):
                continue
            pkey = (min(ua, ub), max(ua, ub)) if (ua and ub) else ("", "")

            if vtype == "CONSISTENT":
                consistent_items.append(item)
                continue
            if vtype not in ("CONFLICT", "OUTDATED"):
                unrelated_count += 1
                if pkey[0] and pkey[1]:
                    unrelated_unit_pairs.add(pkey)
                continue

            bucket = by_unit_pair.setdefault(pkey, [])
            merged_existing = False
            item_rank = (
                _SEVERITY_RANK.get(str(v.get("severity") or "low"), 0),
                float(v.get("confidence") or 0.0),
            )
            for b_idx, existing in enumerate(bucket):
                if _same_issue_on_pair(existing, item):
                    ex_v = existing.get("verdict") or {}
                    ex_rank = (
                        _SEVERITY_RANK.get(str(ex_v.get("severity") or "low"), 0),
                        float(ex_v.get("confidence") or 0.0),
                    )
                    if item_rank > ex_rank:
                        bucket[b_idx] = item
                    merged_existing = True
                    break
            if not merged_existing:
                bucket.append(item)

        deduped_items = [it for bucket in by_unit_pair.values() for it in bucket]
        ranked = sorted(
            deduped_items,
            key=lambda it: (
                _SEVERITY_RANK.get(str((it.get("verdict") or {}).get("severity") or "low"), 0),
                float((it.get("verdict") or {}).get("confidence") or 0.0),
            ),
            reverse=True,
        )

        findings: list[AuditFinding] = []
        matrix_rows: list[MatrixRow] = []

        for idx, item in enumerate(ranked, start=1):
            fid = f"F-{idx:04d}"
            cand = item.get("candidate") or {}
            v = item.get("verdict") or {}
            ev_a = _to_evidence(item.get("evidence_a") or {}, str(v.get("value_a") or cand.get("value_a") or ""))
            ev_b = _to_evidence(item.get("evidence_b") or {}, str(v.get("value_b") or cand.get("value_b") or ""))
            subject = str(v.get("subject") or cand.get("subject") or "Unspecified")
            verdict_lit = "OUTDATED" if v.get("verdict") == "OUTDATED" else "CONFLICT"
            severity = v.get("severity") or "medium"

            finding = AuditFinding(
                finding_id=fid,
                verdict=verdict_lit,  # type: ignore[arg-type]
                severity=severity,  # type: ignore[arg-type]
                category=v.get("category") or "other",  # type: ignore[arg-type]
                subject=subject,
                summary=str(v.get("summary") or cand.get("reason") or ""),
                explanation=str(v.get("explanation") or ""),
                confidence=float(v.get("confidence") or 0.8),
                evidences=[ev_a, ev_b],
            )
            findings.append(finding)

            # Pivot into Comparison Matrix row (preventing intra-doc key overwrite when ev_a.doc_id == ev_b.doc_id)
            cells: dict[str, MatrixCell] = {}
            same_doc = bool(ev_a.doc_id and ev_a.doc_id == ev_b.doc_id)
            for ev_idx, ev in enumerate((ev_a, ev_b), start=1):
                if not ev.doc_id:
                    continue
                col_key = (
                    f"{ev.doc_id} ({_format_loc_suffix(ev.location, ev_idx)})"
                    if same_doc
                    else ev.doc_id
                )
                if col_key in cells:
                    col_key = f"{ev.doc_id} (#{ev_idx})"
                cells[col_key] = MatrixCell(
                    value=ev.value or ev.quote[:120],
                    unit_id=ev.unit_id,
                    location=ev.location,
                    is_deprecated=ev.is_deprecated,
                )
            matrix_rows.append(
                MatrixRow(
                    subject=subject,
                    status=verdict_lit,  # type: ignore[arg-type]
                    severity=severity,  # type: ignore[arg-type]
                    finding_id=fid,
                    cells=cells,
                )
            )

        # 2. Build clean, verified cross-document `related_links[]`
        seen_rel_pairs: set[tuple[str, str]] = set()
        related_links: list[RelatedLink] = []

        # 2A. All verified `CONFLICT` / `OUTDATED` findings -> `relation="conflicting"`
        for f in findings:
            if len(f.evidences) < 2:
                continue
            ea, eb = f.evidences[0], f.evidences[1]
            if not ea.unit_id or not eb.unit_id or ea.doc_id == eb.doc_id:
                continue
            if not _in_delta_scope(ea.doc_id, eb.doc_id, target_set):
                continue
            pkey = (min(ea.unit_id, eb.unit_id), max(ea.unit_id, eb.unit_id))
            if pkey in seen_rel_pairs:
                continue
            seen_rel_pairs.add(pkey)
            related_links.append(
                RelatedLink(
                    unit_a_id=ea.unit_id,
                    doc_a=ea.doc_id,
                    heading_a=ea.heading_path,
                    snippet_a=ea.quote[:240],
                    unit_b_id=eb.unit_id,
                    doc_b=eb.doc_id,
                    heading_b=eb.heading_path,
                    snippet_b=eb.quote[:240],
                    similarity=1.0,
                    relation="conflicting",
                )
            )

        # 2B. All `Verify`-confirmed `CONSISTENT` verdicts -> `relation="consistent"`
        for item in consistent_items:
            ev_a = item.get("evidence_a") or {}
            ev_b = item.get("evidence_b") or {}
            ua, ub = str(ev_a.get("unit_id") or ""), str(ev_b.get("unit_id") or "")
            da, db = str(ev_a.get("doc_id") or _doc_from_uid(ua)), str(ev_b.get("doc_id") or _doc_from_uid(ub))
            if not ua or not ub or da == db or not _in_delta_scope(da, db, target_set):
                continue
            pkey = (min(ua, ub), max(ua, ub))
            if pkey in seen_rel_pairs or pkey in unrelated_unit_pairs:
                continue
            seen_rel_pairs.add(pkey)
            related_links.append(
                RelatedLink(
                    unit_a_id=ua,
                    doc_a=da,
                    heading_a=list(ev_a.get("heading_path") or []),
                    snippet_a=str(ev_a.get("raw_content") or "")[:240],
                    unit_b_id=ub,
                    doc_b=db,
                    heading_b=list(ev_b.get("heading_path") or []),
                    snippet_b=str(ev_b.get("raw_content") or "")[:240],
                    similarity=1.0,
                    relation="consistent",
                )
            )

        # 2C. All `Trace`-confirmed complementary `consistent_pairs` -> `relation="consistent"`
        submitted_topic_ids: set[str] = set()
        for c in state.get("candidates") or []:
            if c.get("topic_id"):
                submitted_topic_ids.add(str(c["topic_id"]))
        for cp in trace_consistent_pairs:
            if cp.get("topic_id"):
                submitted_topic_ids.add(str(cp["topic_id"]))
            ua, ub = str(cp.get("unit_a_id") or ""), str(cp.get("unit_b_id") or "")
            ma, mb = unit_meta_lookup.get(ua, {}), unit_meta_lookup.get(ub, {})
            da = str(ma.get("doc_id") or _doc_from_uid(ua))
            db = str(mb.get("doc_id") or _doc_from_uid(ub))
            if not ua or not ub or da == db or not _in_delta_scope(da, db, target_set):
                continue
            pkey = (min(ua, ub), max(ua, ub))
            if pkey in seen_rel_pairs or pkey in unrelated_unit_pairs:
                continue
            seen_rel_pairs.add(pkey)
            related_links.append(
                RelatedLink(
                    unit_a_id=ua,
                    doc_a=da,
                    heading_a=list(ma.get("heading_path") or []),
                    snippet_a=str(ma.get("snippet") or "")[:240],
                    unit_b_id=ub,
                    doc_b=db,
                    heading_b=list(mb.get("heading_path") or []),
                    snippet_b=str(mb.get("snippet") or "")[:240],
                    similarity=0.95,
                    relation="consistent",
                )
            )

        # Identify seed pairs belonging to topics that `Trace` inspected and explicitly rejected (`[]` noise)
        rejected_noise_pairs: set[tuple[str, str]] = set()
        empty_noise_topics = inspected_topic_ids - submitted_topic_ids
        for t in topics:
            if t.topic_id in empty_noise_topics:
                uids = sorted({u for u in t.seed_unit_ids if u})
                for i in range(len(uids)):
                    for j in range(i + 1, len(uids)):
                        rejected_noise_pairs.add((uids[i], uids[j]))

        # 2D. Fallback high-confidence direct `DocumentMap` edges ONLY if not rejected by `Trace` or `Verify`
        for pair in dmap.get("similar_chunks") or []:
            ua = str(pair.get("unit_a_id") or "")
            ub = str(pair.get("unit_b_id") or "")
            da = str(pair.get("doc_a") or _doc_from_uid(ua))
            db = str(pair.get("doc_b") or _doc_from_uid(ub))
            sim = float(pair.get("similarity") or 0.0)
            if not ua or not ub or da == db or sim < 0.72 or not _in_delta_scope(da, db, target_set):
                continue
            pkey = (min(ua, ub), max(ua, ub))
            if pkey in seen_rel_pairs or pkey in unrelated_unit_pairs or pkey in rejected_noise_pairs:
                continue
            seen_rel_pairs.add(pkey)
            related_links.append(
                RelatedLink(
                    unit_a_id=ua,
                    doc_a=da,
                    heading_a=list(pair.get("heading_a") or []),
                    snippet_a=str(pair.get("snippet_a") or ""),
                    unit_b_id=ub,
                    doc_b=db,
                    heading_b=list(pair.get("heading_b") or []),
                    snippet_b=str(pair.get("snippet_b") or ""),
                    similarity=sim,
                    relation="related",
                )
            )

        # 3. Transparent run limitations
        limitations: list[str] = []
        toc_docs = dmap.get("table_of_contents") or []
        if len(toc_docs) < 2:
            limitations.append(
                f"DocumentSet contains {len(toc_docs)} indexed document(s); cross-document comparison requires >= 2 documents."
            )

        issue_groups = _group_root_causes(findings)
        by_severity = {s: sum(1 for f in findings if f.severity == s) for s in ("critical", "high", "medium", "low")}
        total_consistent = len(consistent_items) + len(trace_consistent_pairs)
        by_verdict = {
            "CONFLICT": sum(1 for f in findings if f.verdict == "CONFLICT"),
            "OUTDATED": sum(1 for f in findings if f.verdict == "OUTDATED"),
            "CONSISTENT": total_consistent,
            "UNRELATED": unrelated_count,
        }
        report = AuditReport(
            run_id=run_id,
            document_set_id=set_id,
            target_doc_ids=target_doc_ids,
            created_at=datetime.now(timezone.utc).isoformat(),
            summary={
                "total_topics": len(topics),
                "total_findings": len(findings),
                "total_issue_groups": len(issue_groups),
                "total_related_links": len(related_links),
                "by_severity": by_severity,
                "by_verdict": by_verdict,
            },
            topics=topics,
            findings=findings,
            issue_groups=issue_groups,
            related_links=related_links,
            matrix=matrix_rows,
            limitations=limitations,
        )

        out_dir = audit_config.outputs_root / run_id
        out_dir.mkdir(parents=True, exist_ok=True)
        report_path = out_dir / "audit_report.json"
        report_dict = report.model_dump()
        report_path.write_text(json.dumps(report_dict, ensure_ascii=False, indent=2), encoding="utf-8")

        trace_debug = {
            "run_id": run_id,
            "document_set_id": set_id,
            "num_topics": len(topics),
            "num_raw_candidates": len(state.get("candidates") or []),
            "num_consistent_pairs": len(trace_consistent_pairs),
            "num_raw_verdicts": len(raw_verdicts),
            "candidates": state.get("candidates") or [],
            "consistent_pairs": trace_consistent_pairs,
            "verdicts": raw_verdicts,
        }
        (out_dir / "audit_trace.json").write_text(
            json.dumps(trace_debug, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        return {"report": report_dict, "report_path": str(report_path)}

    return report_node
