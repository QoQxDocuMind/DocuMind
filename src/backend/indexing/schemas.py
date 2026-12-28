"""Shared Pydantic models for `backend.indexing` and downstream `backend.auditing`."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

UnitType = Literal[
    "text",
    "table",
    "table_summary",
    "figure",
    "formula",
    "code",
    "comment",
    "note",
    "footnote",
]

EdgeType = Literal[
    "next_chunk",
    "comment",
    "caption",
    "source_table",
    "table_ref",
    "footnote_ref",
    "parent_table",
]


class DocumentRecord(BaseModel):
    document_set_id: str
    doc_id: str
    source_file: str
    source_format: str = ""
    source_sha256: str = ""
    num_pages: int | None = None
    doc_global_notes: str = ""
    outline: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class IndexUnit(BaseModel):
    unit_id: str
    document_set_id: str
    doc_id: str
    unit_order: int
    unit_type: UnitType
    heading_path: list[str] = Field(default_factory=list)
    raw_content: str
    embed_text: str
    heading_tokens: str = ""
    content_tokens: str = ""
    source_block_ids: list[str] = Field(default_factory=list)
    table_block_id: str | None = None
    image_path: str | None = None
    location: dict[str, Any] = Field(default_factory=dict)
    is_deprecated: bool = False
    embedding: list[float] | None = None


class UnitEdge(BaseModel):
    document_set_id: str
    src_unit_id: str
    dst_unit_id: str
    edge_type: EdgeType


class TableRowRecord(BaseModel):
    document_set_id: str
    doc_id: str
    table_block_id: str
    row_index: int
    headers: list[str] = Field(default_factory=list)
    row_data: dict[str, str] = Field(default_factory=dict)
    location: dict[str, Any] = Field(default_factory=dict)


class SearchHit(BaseModel):
    unit_id: str
    doc_id: str
    source_file: str
    unit_type: str
    heading_path: list[str] = Field(default_factory=list)
    raw_content: str
    source_block_ids: list[str] = Field(default_factory=list)
    table_block_id: str | None = None
    image_path: str | None = None
    location: dict[str, Any] = Field(default_factory=dict)
    is_deprecated: bool = False
    bm25_score: float = 0.0
    vec_sim: float = 0.0
    rrf_score: float = 0.0


class UnitContext(BaseModel):
    unit: SearchHit
    doc_global_notes: str = ""
    neighbors: list[dict[str, Any]] = Field(default_factory=list)


class SimilarChunkPair(BaseModel):
    unit_a_id: str
    doc_a: str
    heading_a: list[str] = Field(default_factory=list)
    snippet_a: str
    is_deprecated_a: bool = False
    unit_b_id: str
    doc_b: str
    heading_b: list[str] = Field(default_factory=list)
    snippet_b: str
    is_deprecated_b: bool = False
    similarity: float


class ClusterMember(BaseModel):
    unit_id: str
    doc_id: str
    heading_path: list[str] = Field(default_factory=list)
    snippet: str
    is_deprecated: bool = False


class TopicCluster(BaseModel):
    cluster_id: str
    doc_ids: list[str] = Field(default_factory=list)
    members: list[ClusterMember] = Field(default_factory=list)
    max_similarity: float
    avg_similarity: float


class DocumentMap(BaseModel):
    document_set_id: str
    target_doc_ids: list[str] | None = None
    table_of_contents: list[dict[str, Any]] = Field(default_factory=list)
    cross_doc_keywords: list[dict[str, Any]] = Field(default_factory=list)
    similar_chunks: list[SimilarChunkPair] = Field(default_factory=list)
    clusters: list[TopicCluster] = Field(default_factory=list)
    large_tables: list[dict[str, Any]] = Field(default_factory=list)


class IndexResult(BaseModel):
    document_set_id: str
    doc_id: str
    source_sha256: str
    skipped: bool = False
    num_units: int = 0
    num_edges: int = 0
    num_table_rows: int = 0
