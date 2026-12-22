"""PDF format handler (PaddleOCR-VL with orientation classification enabled)."""

from __future__ import annotations

from backend.parsing.parser.formats.base import CoreParseResult, ProgressCallback, parse_via_paddle
from backend.parsing.pre_processing.inspect.run import InspectionResult


def parse_pdf(
    insp: InspectionResult,
    *,
    do_annotate: bool = True,
    on_progress: ProgressCallback | None = None,
) -> CoreParseResult:
    del do_annotate
    return parse_via_paddle(insp, use_doc_orientation_classify=True, on_progress=on_progress)
