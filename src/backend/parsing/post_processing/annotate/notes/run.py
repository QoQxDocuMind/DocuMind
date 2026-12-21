"""Unified entry point for `post_processing/annotate/notes` (DOCX, PPTX, XLSX, PDF comments & speaker notes)."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from backend.parsing.post_processing.annotate.notes.docx import link_docx_comments
from backend.parsing.post_processing.annotate.notes.linker import insert_linked_notes
from backend.parsing.post_processing.annotate.notes.pdf import link_pdf_comments
from backend.parsing.post_processing.annotate.notes.pptx import link_pptx_notes_and_comments
from backend.parsing.post_processing.annotate.notes.xlsx import link_xlsx_comments

logger = logging.getLogger(__name__)


def run_notes(
    unified_json_path: str | Path,
    *,
    source_path: str | Path | None = None,
    pdf_path: str | Path | None = None,
    sheet_page_grids: tuple[Any, ...] = (),
    on_progress: Callable[[str, str, str], None] | None = None,
) -> dict[str, int]:
    """Extract comments & speaker notes from `source_path` and 2-way link them into `unified_json_path`."""
    uj_path = Path(unified_json_path).resolve()
    doc: dict[str, Any] = json.loads(uj_path.read_text(encoding="utf-8"))

    src = Path(source_path).resolve() if source_path else None
    if src is None or not src.exists():
        return {"comments": 0, "notes": 0}

    ext = src.suffix.lower()
    pdf_p = Path(pdf_path).resolve() if pdf_path else None

    linked_comments = []
    speaker_notes = []

    try:
        if ext == ".docx":
            linked_comments = link_docx_comments(doc, src, pdf_path=pdf_p, output_dir=uj_path.parent)
        elif ext == ".pptx":
            linked_comments, speaker_notes = link_pptx_notes_and_comments(doc, src, pdf_path=pdf_p)
        elif ext == ".xlsx":
            linked_comments = link_xlsx_comments(
                doc,
                src,
                pdf_path=pdf_p,
                sheet_page_grids=sheet_page_grids,
            )
        elif ext == ".pdf":
            linked_comments = link_pdf_comments(doc, src)
    except Exception as exc:
        logger.warning("Notes annotation failed for %s: %s", src.name, exc, exc_info=True)
        if on_progress is not None:
            on_progress("post", "annotate", f"Warning: notes annotation skipped ({exc})")
        return {"comments": 0, "notes": 0}

    comments_added, notes_added = insert_linked_notes(doc, linked_comments, speaker_notes)
    if comments_added or notes_added:
        uj_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        if on_progress is not None:
            parts: list[str] = []
            if comments_added:
                parts.append(f"{comments_added} comment(s)")
            if notes_added:
                parts.append(f"{notes_added} speaker note(s)")
            on_progress("post", "annotate", f"Attached {' and '.join(parts)} from {src.name}")

    return {"comments": comments_added, "notes": notes_added}
