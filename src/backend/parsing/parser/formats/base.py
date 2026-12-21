"""Shared types and helpers for per-format parsing handlers."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from backend.parsing.parser.engines.docling import parse_with_docling
from backend.parsing.parser.engines.paddle import parse_with_paddle
from backend.parsing.parser.unify.docling import from_docling
from backend.parsing.parser.unify.paddle import from_paddle
from backend.parsing.pre_processing.inspect.run import InspectionResult

ProgressCallback = Callable[[str, str, str], None]


@dataclass
class CoreParseResult:
    unified: dict[str, Any]
    parse_ms: int
    unify_ms: int
    cached_clean_pdf: Path | None = None
    cached_clean_ranges: list[tuple[str, int, int]] = field(default_factory=list)


def emit(cb: ProgressCallback | None, stage: str, action: str, message: str) -> None:
    if cb is not None:
        cb(stage, action, message)


def ms_since(start: float) -> int:
    return round((time.perf_counter() - start) * 1000)


def parse_via_paddle(
    insp: InspectionResult,
    *,
    use_doc_orientation_classify: bool,
    on_progress: ProgressCallback | None = None,
) -> CoreParseResult:
    """Run PaddleOCR-VL on `insp.output_path` and unify into Unified Schema v1.0.0."""
    emit(on_progress, "core", "parse", "Parsing PDF via PaddleOCR-VL...")
    t0 = time.perf_counter()
    pad_res = parse_with_paddle(
        insp.output_path,
        on_progress=(lambda msg: emit(on_progress, "core", "parse", msg)) if on_progress else None,
        use_doc_orientation_classify=use_doc_orientation_classify,
    )
    parse_ms = ms_since(t0)
    t0 = time.perf_counter()
    unified = from_paddle(
        pad_res.data,
        source_file=insp.source_path.name,
        source_format="pdf",
        red_flags=insp.red_flags,
        pdf_path=insp.output_path,
        output_dir=insp.output_path.parent,
    )
    unify_ms = ms_since(t0)
    emit(on_progress, "core", "unify", f"Unified {len(unified.get('blocks') or [])} blocks from PaddleOCR-VL")
    return CoreParseResult(unified=unified, parse_ms=parse_ms, unify_ms=unify_ms)


def parse_via_docling(
    insp: InspectionResult,
    *,
    do_annotate: bool = True,
    on_progress: ProgressCallback | None = None,
) -> CoreParseResult:
    """Run Docling on `insp.output_path` and unify into Unified Schema v1.0.0."""
    emit(on_progress, "core", "parse", f"Parsing {insp.target_format.upper()} via Docling...")
    t0 = time.perf_counter()
    doc_res = parse_with_docling(insp.output_path, do_annotate=do_annotate)
    parse_ms = ms_since(t0)
    t0 = time.perf_counter()
    unified = from_docling(
        doc_res.data,
        source_file=insp.source_path.name,
        source_format=insp.target_format,
        red_flags=insp.red_flags,
        output_dir=insp.output_path.parent,
    )
    unify_ms = ms_since(t0)
    emit(on_progress, "core", "unify", f"Unified {len(unified.get('blocks') or [])} blocks from Docling")
    return CoreParseResult(unified=unified, parse_ms=parse_ms, unify_ms=unify_ms)
