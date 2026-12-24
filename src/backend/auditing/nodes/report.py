"""Step 4 (`report`): Deduplicate findings, attach locations, pivot Comparison Matrix, write `audit_report.json`."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from backend.auditing.config import AuditingConfig
from backend.auditing.schemas import (
    AuditEvidence,
    AuditFinding,
    AuditReport,
    AuditState,
    AuditTopic,
    MatrixCell,
    MatrixRow,
    RelatedLink,
)

_SEVERITY_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1}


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


def make_report_node(audit_config: AuditingConfig):
    """Create the LangGraph `report` node (100% deterministic Python)."""

    def report_node(state: AuditState) -> dict[str, Any]:
        run_id = state["run_id"]
        set_id = state["document_set_id"]
        target_doc_ids = state.get("target_doc_ids")
        topics = [AuditTopic.model_validate(t) for t in (state.get("topics") or [])]
        raw_verdicts = state.get("verdicts") or []

        # Deduplicate CONFLICT / OUTDATED findings by (min(unit_a, unit_b), max(unit_a, unit_b), category)
        best_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
        consistent_items: list[dict[str, Any]] = []
        unrelated_count = 0
        for item in raw_verdicts:
            v = item.get("verdict") or {}
            vtype = v.get("verdict")
            if vtype == "CONSISTENT":
                consistent_items.append(item)
                continue
            if vtype not in ("CONFLICT", "OUTDATED"):
                unrelated_count += 1
                continue
            cand = item.get("candidate") or {}
            ua, ub = str(cand.get("unit_a_id") or ""), str(cand.get("unit_b_id") or "")
            cat = str(v.get("category") or "other")
            key = (min(ua, ub), max(ua, ub), cat)
            prev = best_by_key.get(key)
            if prev is None or float(v.get("confidence") or 0.0) > float((prev.get("verdict") or {}).get("confidence") or 0.0):
                best_by_key[key] = item

        # Sort findings by severity desc, then confidence desc
        ranked = sorted(
            best_by_key.values(),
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

            # Pivot into Comparison Matrix row (subject x doc_id)
            cells: dict[str, MatrixCell] = {}
            for ev in (ev_a, ev_b):
                if ev.doc_id:
                    cells[ev.doc_id] = MatrixCell(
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

        # Build cross-document `related_links[]` from verified `CONSISTENT` pairs + DocumentMap `similar_chunks`
        conflicting_pairs = {
            (min(f.evidences[0].unit_id, f.evidences[1].unit_id), max(f.evidences[0].unit_id, f.evidences[1].unit_id))
            for f in findings
            if len(f.evidences) >= 2
        }
        seen_rel_pairs: set[tuple[str, str]] = set()
        related_links: list[RelatedLink] = []
        for item in consistent_items:
            ev_a = item.get("evidence_a") or {}
            ev_b = item.get("evidence_b") or {}
            ua, ub = str(ev_a.get("unit_id") or ""), str(ev_b.get("unit_id") or "")
            if not ua or not ub:
                continue
            pkey = (min(ua, ub), max(ua, ub))
            if pkey in seen_rel_pairs:
                continue
            seen_rel_pairs.add(pkey)
            related_links.append(
                RelatedLink(
                    unit_a_id=ua,
                    doc_a=str(ev_a.get("doc_id") or ""),
                    heading_a=list(ev_a.get("heading_path") or []),
                    snippet_a=str(ev_a.get("raw_content") or "")[:240],
                    unit_b_id=ub,
                    doc_b=str(ev_b.get("doc_id") or ""),
                    heading_b=list(ev_b.get("heading_path") or []),
                    snippet_b=str(ev_b.get("raw_content") or "")[:240],
                    similarity=1.0,
                    relation="consistent",
                )
            )
        dmap = state.get("document_map") or {}
        for pair in dmap.get("similar_chunks") or []:
            ua = str(pair.get("unit_a_id") or "")
            ub = str(pair.get("unit_b_id") or "")
            if not ua or not ub:
                continue
            pkey = (min(ua, ub), max(ua, ub))
            if pkey in seen_rel_pairs:
                continue
            seen_rel_pairs.add(pkey)
            related_links.append(
                RelatedLink(
                    unit_a_id=ua,
                    doc_a=str(pair.get("doc_a") or ""),
                    heading_a=list(pair.get("heading_a") or []),
                    snippet_a=str(pair.get("snippet_a") or ""),
                    unit_b_id=ub,
                    doc_b=str(pair.get("doc_b") or ""),
                    heading_b=list(pair.get("heading_b") or []),
                    snippet_b=str(pair.get("snippet_b") or ""),
                    similarity=float(pair.get("similarity") or 0.0),
                    relation="conflicting" if pkey in conflicting_pairs else "related",
                )
            )

        # Record transparent run limitations (per Problem 3 evidence/limitations rubric)
        limitations: list[str] = []
        toc_docs = dmap.get("table_of_contents") or []
        if len(toc_docs) < 2:
            limitations.append(
                f"DocumentSet contains {len(toc_docs)} indexed document(s); cross-document comparison requires >= 2 documents."
            )
        exhausted_retries = sum(
            1
            for item in raw_verdicts
            if "max retries" in str((item.get("verdict") or {}).get("explanation") or "").lower()
        )
        if exhausted_retries:
            limitations.append(
                f"{exhausted_retries} candidate pair(s) lacked sufficient context after {audit_config.verify_max_retries} retry round(s) and were excluded."
            )

        by_severity = {s: sum(1 for f in findings if f.severity == s) for s in ("critical", "high", "medium", "low")}
        by_verdict = {
            "CONFLICT": sum(1 for f in findings if f.verdict == "CONFLICT"),
            "OUTDATED": sum(1 for f in findings if f.verdict == "OUTDATED"),
            "CONSISTENT": len(consistent_items),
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
                "total_related_links": len(related_links),
                "by_severity": by_severity,
                "by_verdict": by_verdict,
            },
            topics=topics,
            findings=findings,
            related_links=related_links,
            matrix=matrix_rows,
            limitations=limitations,
        )

        out_dir = audit_config.outputs_root / run_id
        out_dir.mkdir(parents=True, exist_ok=True)
        report_path = out_dir / "audit_report.json"
        report_dict = report.model_dump()
        report_path.write_text(json.dumps(report_dict, ensure_ascii=False, indent=2), encoding="utf-8")

        return {"report": report_dict, "report_path": str(report_path)}

    return report_node
