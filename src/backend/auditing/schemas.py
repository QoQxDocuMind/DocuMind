"""Pydantic contracts and LangGraph `AuditState` for `backend.auditing`."""

from __future__ import annotations

import operator
from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, Field

CheckType = Literal["cross_doc", "intra_doc", "visual_vs_text", "coverage"]
VerdictType = Literal["CONFLICT", "OUTDATED", "CONSISTENT", "UNRELATED", "NEEDS_MORE_CONTEXT"]
FinalVerdictType = Literal["CONFLICT", "OUTDATED", "CONSISTENT", "UNRELATED"]
RelationHintType = Literal["suspected_conflict", "consistent"]
SeverityType = Literal["critical", "high", "medium", "low"]
ConflictCategory = Literal[
    "numeric_mismatch",
    "logic_contradiction",
    "version_drift",
    "visual_mismatch",
    "omission",
    "other",
]


class AuditTopic(BaseModel):
    topic_id: str
    title: str
    check_type: CheckType = "cross_doc"
    priority: Literal["high", "medium", "low"] = "medium"
    cluster_id: str = ""
    description: str = ""
    seed_queries: list[str] = Field(default_factory=list)
    seed_unit_ids: list[str] = Field(default_factory=list)


class PlanOutput(BaseModel):
    topics: list[AuditTopic] = Field(default_factory=list)
    dropped_cluster_ids: list[str] = Field(default_factory=list)


class CandidateConflict(BaseModel):
    topic_id: str = ""
    subject: str
    unit_a_id: str
    unit_b_id: str
    reason: str
    value_a: str = ""
    value_b: str = ""
    relation_hint: RelationHintType = "suspected_conflict"
    retry_round: int = 0
    supplemental_context: list[dict[str, Any]] = Field(default_factory=list)


class VerificationVerdict(BaseModel):
    verdict: VerdictType
    severity: SeverityType = "medium"
    category: ConflictCategory = "other"
    subject: str = ""
    summary: str = ""
    explanation: str = ""
    value_a: str = ""
    value_b: str = ""
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    follow_up_question: str = ""


class FinalVerificationVerdict(BaseModel):
    """Definitive 4-class verdict schema after follow-up context retrieval (`NEEDS_MORE_CONTEXT` disallowed)."""

    verdict: FinalVerdictType
    severity: SeverityType = "medium"
    category: ConflictCategory = "other"
    subject: str = ""
    summary: str = ""
    explanation: str = ""
    value_a: str = ""
    value_b: str = ""
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)


class VerifiedCandidate(BaseModel):
    candidate: CandidateConflict
    verdict: VerificationVerdict
    evidence_a: dict[str, Any] = Field(default_factory=dict)
    evidence_b: dict[str, Any] = Field(default_factory=dict)


class AuditEvidence(BaseModel):
    unit_id: str
    doc_id: str
    source_file: str
    unit_type: str = "text"
    heading_path: list[str] = Field(default_factory=list)
    quote: str
    value: str = ""
    source_block_ids: list[str] = Field(default_factory=list)
    image_path: str | None = None
    location: dict[str, Any] = Field(default_factory=dict)
    is_deprecated: bool = False


class AuditFinding(BaseModel):
    finding_id: str
    verdict: Literal["CONFLICT", "OUTDATED"]
    severity: SeverityType
    category: ConflictCategory
    subject: str
    summary: str
    explanation: str
    confidence: float
    evidences: list[AuditEvidence] = Field(default_factory=list)
    review_status: Literal["open", "confirmed", "false_positive", "resolved"] = "open"


class MatrixCell(BaseModel):
    value: str
    unit_id: str
    location: dict[str, Any] = Field(default_factory=dict)
    is_deprecated: bool = False


class MatrixRow(BaseModel):
    subject: str
    status: Literal["CONFLICT", "OUTDATED"]
    severity: SeverityType
    finding_id: str
    cells: dict[str, MatrixCell] = Field(default_factory=dict)


class RelatedLink(BaseModel):
    unit_a_id: str
    doc_a: str
    heading_a: list[str] = Field(default_factory=list)
    snippet_a: str = ""
    unit_b_id: str
    doc_b: str
    heading_b: list[str] = Field(default_factory=list)
    snippet_b: str = ""
    similarity: float = 0.0
    relation: Literal["consistent", "related", "conflicting"] = "related"


class IssueGroup(BaseModel):
    group_id: str
    verdict: Literal["CONFLICT", "OUTDATED"]
    severity: SeverityType
    category: ConflictCategory
    root_unit_id: str
    root_doc_id: str
    subject: str
    summary: str
    finding_ids: list[str] = Field(default_factory=list)
    affected_doc_ids: list[str] = Field(default_factory=list)
    finding_count: int = 1


class AuditReport(BaseModel):
    run_id: str
    document_set_id: str
    target_doc_ids: list[str] | None = None
    created_at: str
    summary: dict[str, Any] = Field(default_factory=dict)
    topics: list[AuditTopic] = Field(default_factory=list)
    findings: list[AuditFinding] = Field(default_factory=list)
    issue_groups: list[IssueGroup] = Field(default_factory=list)
    related_links: list[RelatedLink] = Field(default_factory=list)
    matrix: list[MatrixRow] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class RetryTask(BaseModel):
    candidate: CandidateConflict
    follow_up_question: str
    exclude_unit_ids: list[str] = Field(default_factory=list)
    focus_doc_ids: list[str] = Field(default_factory=list)


class AuditState(TypedDict, total=False):
    run_id: str
    document_set_id: str
    target_doc_ids: list[str] | None
    document_map: dict[str, Any]
    topics: list[dict[str, Any]]
    candidates: Annotated[list[dict[str, Any]], operator.add]
    consistent_pairs: Annotated[list[dict[str, Any]], operator.add]
    inspected_topic_ids: Annotated[list[str], operator.add]
    verdicts: Annotated[list[dict[str, Any]], operator.add]
    pending_retries: list[dict[str, Any]]
    retry_count: int
    report: dict[str, Any]
    report_path: str
