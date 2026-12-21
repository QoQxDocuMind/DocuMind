"""PPTX format handler (clean Docling or dirty Off-slide + Office COM + PaddleOCR-VL)."""

from __future__ import annotations

import time
from pathlib import Path

from backend.parsing.parser.formats.base import (
    CoreParseResult,
    ProgressCallback,
    ms_since,
    parse_via_docling,
    parse_via_paddle,
)
from backend.parsing.parser.unify.utils import attach_pptx_slide_locations
from backend.parsing.pre_processing.inspect.pptx_layout import convert_pptx_with_offslide_expansion
from backend.parsing.pre_processing.inspect.run import InspectionResult
from backend.parsing.pre_processing.office_com import convert_with_office_com


def parse_pptx(
    insp: InspectionResult,
    *,
    do_annotate: bool = True,
    on_progress: ProgressCallback | None = None,
) -> CoreParseResult:
    if insp.target_format == "pdf":
        res = parse_via_paddle(insp, use_doc_orientation_classify=False, on_progress=on_progress)
    else:
        res = parse_via_docling(insp, do_annotate=do_annotate, on_progress=on_progress)
    t0 = time.perf_counter()
    attach_pptx_slide_locations(res.unified, insp.source_path)
    res.unify_ms += ms_since(t0)
    return res


def ensure_pptx_preview_pdf(insp: InspectionResult, preview_pdf_path: Path) -> None:
    if not preview_pdf_path.exists():
        convert_pptx_with_offslide_expansion(
            insp.source_path,
            preview_pdf_path,
            lambda s, d: convert_with_office_com(s, d, "pdf"),
        )
