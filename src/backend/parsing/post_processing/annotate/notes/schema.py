"""Shared dataclasses, text normalizers, and Unified Schema block builders for comments & notes."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from backend.parsing.post_processing.annotate.xlsx.location import make_sheet_location

_WS_RE = re.compile(r"\s+")
_PUNCT_STRIP_RE = re.compile(r"[\s/|:：\-—–·•.,;!?()（）\[\]【】「」『』<>\"'`~]+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def compact_text(text: str) -> str:
    """Normalize text for resilient matching across OOXML, Docling, PyMuPDF, and PaddleOCR."""
    norm = unicodedata.normalize("NFKC", text or "").lower()
    return _PUNCT_STRIP_RE.sub("", norm)


def clean_ws(text: str) -> str:
    return _WS_RE.sub(" ", unicodedata.normalize("NFKC", text or "")).strip()


def searchable_block_text(blk: dict[str, Any]) -> str:
    """Return plain searchable text of a Unified Schema block (including table HTML & list items)."""
    parts: list[str] = []
    txt = blk.get("text")
    if isinstance(txt, str) and txt.strip():
        parts.append(txt)
    payload = blk.get("payload") or {}
    for k in ("markdown", "latex", "caption"):
        v = payload.get(k)
        if isinstance(v, str) and v.strip():
            parts.append(v)
    raw_html = payload.get("html")
    if isinstance(raw_html, str) and raw_html.strip():
        parts.append(_HTML_TAG_RE.sub(" ", raw_html))
    if blk.get("type") == "list":
        for it in payload.get("items") or []:
            if isinstance(it, dict) and it.get("text"):
                parts.append(str(it["text"]))
            elif isinstance(it, str) and it.strip():
                parts.append(it)
    return " ".join(parts)


@dataclass
class CommentReply:
    author: str
    date: str
    text: str


@dataclass
class CommentItem:
    """Format-agnostic review comment or cell/sticky note ready for linking into Unified Schema."""

    comment_id: str
    author: str
    date: str
    text: str
    resolved: bool = False
    kind: str = "comment"  # "comment" | "cell_note" | "sticky_note"
    anchor_text: str = ""
    host_text: str = ""
    prev_text: str = ""
    next_text: str = ""
    page_no: int | None = None
    # Normalized [x0, y0, x1, y1] in [0..1] slide space (PPTX shape/pos)
    norm_box: tuple[float, float, float, float] | None = None
    # Exact PDF-point coordinates from Word COM or PyMuPDF
    pdf_point: tuple[float, float] | None = None
    pdf_rect: tuple[float, float, float, float] | None = None
    # Excel cell metadata
    sheet_name: str = ""
    cell_ref: str = ""
    row_idx: int | None = None
    replies: list[CommentReply] = field(default_factory=list)
    image_paths: list[str] = field(default_factory=list)
    source_backend: str = ""
    source_label: str = "comment"
    source_id: str = ""


@dataclass
class SpeakerNoteItem:
    """Presentation speaker note tied 1-to-1 to a visible slide (`page_no`)."""

    page_no: int
    text: str
    source_id: str = ""


def build_comment_block(
    item: CommentItem,
    *,
    block_id: str,
    target_block_id: str | None,
    page_no: int | None,
    bbox: list[float] | None,
    heading_path: list[str],
) -> dict[str, Any]:
    """Create a Unified Schema v1.0.0 `comment` block."""
    payload: dict[str, Any] = {
        "comment_id": item.comment_id,
        "kind": item.kind,
        "author": item.author,
        "date": item.date,
        "resolved": item.resolved,
        "anchor_text": item.anchor_text[:140] if item.anchor_text else "",
        "target_block_id": target_block_id,
        "replies": [
            {"author": r.author, "date": r.date, "text": r.text}
            for r in item.replies
        ],
    }
    if item.sheet_name:
        payload["sheet_name"] = item.sheet_name
    if item.cell_ref:
        payload["cell_ref"] = item.cell_ref

    provenance: dict[str, Any] = {
        "page_no": page_no,
        "page_end": None,
        "bbox": list(bbox) if bbox else None,
        "source_backend": item.source_backend,
        "source_label": item.source_label,
        "source_id": item.source_id or f"cm_{item.comment_id}",
    }
    if item.sheet_name and item.cell_ref:
        provenance["location"] = make_sheet_location(item.sheet_name, item.cell_ref)

    return {
        "id": block_id,
        "order": 0,
        "type": "comment",
        "heading_path": list(heading_path),
        "text": item.text,
        "payload": payload,
        "enrichment": None,
        "provenance": provenance,
        "include_in_markdown": True,
    }


def build_comment_figure_block(
    image_path: str,
    *,
    block_id: str,
    parent_comment_id: str,
    page_no: int | None,
    bbox: list[float] | None,
    heading_path: list[str],
    source_id: str,
) -> dict[str, Any]:
    """Build a Unified Schema `figure` block for an image embedded inside a comment (auto-flows to enrich)."""
    return {
        "id": block_id,
        "order": 0,
        "type": "figure",
        "heading_path": list(heading_path),
        "text": "",
        "payload": {
            "image_path": image_path,
            "parent_comment_id": parent_comment_id,
        },
        "enrichment": None,
        "provenance": {
            "page_no": page_no,
            "page_end": None,
            "bbox": bbox,
            "source_backend": "xml_docx_comments",
            "source_label": "docx_comment_image",
            "source_id": source_id,
        },
        "include_in_markdown": True,
        "markdown": {"preview": "", "index": ""},
    }


def build_note_block(
    item: SpeakerNoteItem,
    *,
    block_id: str,
    heading_path: list[str],
) -> dict[str, Any]:
    """Create a Unified Schema v1.0.0 `note` block (e.g. PPTX Speaker Notes)."""
    return {
        "id": block_id,
        "order": 0,
        "type": "note",
        "heading_path": list(heading_path),
        "text": item.text,
        "payload": {"kind": "speaker_note"},
        "enrichment": None,
        "provenance": {
            "page_no": item.page_no,
            "page_end": None,
            "bbox": None,
            "source_backend": "xml_pptx_notes",
            "source_label": "speaker_note",
            "source_id": item.source_id or f"slide_{item.page_no}_notes",
        },
        "include_in_markdown": True,
    }
