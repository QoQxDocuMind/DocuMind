"""Core parsing dispatcher (`backend.parsing.parser`).

Routes each inspected document to its dedicated format handler (`pdf`, `docx`, `pptx`, `xlsx`,
or Docling fallback for `.md`/`.html`) and manages format-specific preview PDF assembly.
"""

from __future__ import annotations

from pathlib import Path

from backend.parsing.parser.formats.base import CoreParseResult, ProgressCallback, parse_via_docling
from backend.parsing.parser.formats.docx import ensure_docx_preview_pdf, parse_docx
from backend.parsing.parser.formats.pdf import parse_pdf
from backend.parsing.parser.formats.pptx import ensure_pptx_preview_pdf, parse_pptx
from backend.parsing.parser.formats.xlsx import ensure_xlsx_preview_pdf, parse_xlsx
from backend.parsing.pre_processing.inspect.run import InspectionResult


def parse_core(
    insp: InspectionResult,
    *,
    do_annotate: bool = True,
    on_progress: ProgressCallback | None = None,
) -> CoreParseResult:
    """Dispatch core parsing + unification by source format."""
    ext = insp.source_path.suffix.lower()
    if ext == ".xlsx" or insp.sheet_order:
        return parse_xlsx(insp, do_annotate=do_annotate, on_progress=on_progress)
    if ext == ".pdf":
        return parse_pdf(insp, do_annotate=do_annotate, on_progress=on_progress)
    if ext == ".docx":
        return parse_docx(insp, do_annotate=do_annotate, on_progress=on_progress)
    if ext == ".pptx":
        return parse_pptx(insp, do_annotate=do_annotate, on_progress=on_progress)
    return parse_via_docling(insp, do_annotate=do_annotate, on_progress=on_progress)


def ensure_preview_pdf(
    insp: InspectionResult,
    unified_json_path: Path,
    core_res: CoreParseResult,
) -> None:
    """Ensure `<doc_dir>/<stem>.pdf` exists for Review UI & aligns XLSX pages when applicable."""
    doc_dir = insp.output_path.parent
    preview_pdf_path = doc_dir / f"{insp.source_path.stem}.pdf"
    if preview_pdf_path.exists():
        if core_res.cached_clean_pdf is not None:
            core_res.cached_clean_pdf.unlink(missing_ok=True)
        return

    ext = insp.source_path.suffix.lower()
    if ext == ".xlsx":
        ensure_xlsx_preview_pdf(insp, unified_json_path, preview_pdf_path, core_res)
    elif ext == ".pptx":
        ensure_pptx_preview_pdf(insp, preview_pdf_path)
    elif ext == ".docx":
        ensure_docx_preview_pdf(insp, preview_pdf_path)
