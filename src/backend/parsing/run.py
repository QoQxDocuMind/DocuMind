"""End-to-end orchestrator for `backend.parsing` (`pre -> core -> post`)."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from backend.parsing.parser.run import ensure_preview_pdf, parse_core
from backend.parsing.post_processing.annotate.notes.run import run_notes
from backend.parsing.post_processing.annotate.strikethrough.run import run_strikethrough
from backend.parsing.post_processing.annotate.xlsx.run import run_xlsx_annotate
from backend.parsing.post_processing.enrich.run import enrich
from backend.parsing.post_processing.render.run import render
from backend.parsing.post_processing.structure.run import normalize_structure
from backend.parsing.pre_processing.inspect.run import inspect
from backend.parsing.pre_processing.normalize import normalize
from backend.parsing.pre_processing.validate import validate

ProgressCallback = Callable[[str, str, str], None]


@dataclass(frozen=True)
class ParsePipelineResult:
    source_path: Path
    output_dir: Path
    unified_json_path: Path
    index_md_path: Path | None = None
    preview_md_path: Path | None = None
    red_flags: tuple[str, ...] = ()
    metrics: dict[str, Any] = field(default_factory=dict)


def _emit(cb: ProgressCallback | None, stage: str, action: str, message: str) -> None:
    if cb is not None:
        cb(stage, action, message)


def _env_enabled(primary: str, legacy: str | None = None) -> bool:
    raw = os.getenv(primary)
    if raw is None and legacy:
        raw = os.getenv(legacy)
    if raw is None:
        return True
    return raw.strip().lower() not in ("0", "false", "off")


def _ms(start: float) -> int:
    return round((time.perf_counter() - start) * 1000)


def parse(
    input_path: str | Path,
    *,
    outputs_root: str | Path = "outputs",
    do_enrich: bool = True,
    do_annotate: bool = True,
    do_render: bool = True,
    show_page_markers: bool = True,
    on_progress: ProgressCallback | None = None,
) -> ParsePipelineResult:
    """Run the full DocuMind parsing pipeline: `validate -> normalize -> inspect -> core -> unify -> post`."""
    t_total = time.perf_counter()
    src_name = Path(input_path).name

    # 1. Pre-parser: validate input -> normalize format -> inspect red flags into outputs/<stem>/
    _emit(on_progress, "pre", "validate", f"Validating {src_name}...")
    t0 = time.perf_counter()
    source_sha256 = validate(input_path)
    val_ms = _ms(t0)

    _emit(on_progress, "pre", "normalize", f"Normalizing {src_name}...")
    t0 = time.perf_counter()
    norm_res = normalize(input_path)
    norm_ms = _ms(t0)
    if norm_res.converted:
        _emit(on_progress, "pre", "normalize", f"Converted {src_name} → {norm_res.output_path.name}")
    else:
        _emit(on_progress, "pre", "normalize", f"Format ready: {norm_res.output_path.name}")

    _emit(on_progress, "pre", "inspect", "Inspecting layout and red flags...")
    t0 = time.perf_counter()
    insp_res = inspect(norm_res.output_path, outputs_root=outputs_root)
    insp_ms = _ms(t0)
    doc_dir = insp_res.output_path.parent
    stem = insp_res.source_path.stem

    if insp_res.sheet_order:
        n_dirty = len(insp_res.sheet_page_ranges)
        n_clean = len(insp_res.sheet_order) - n_dirty
        _emit(on_progress, "pre", "inspect", f"XLSX split: {n_clean} clean sheet(s), {n_dirty} dirty sheet(s)")
    elif insp_res.red_flags:
        flags = ", ".join(insp_res.red_flags)
        _emit(on_progress, "pre", "inspect", f"Red flags ({flags}) → routed to PDF")
    else:
        _emit(on_progress, "pre", "inspect", f"Clean layout → routed to {insp_res.target_format.upper()}")

    # 2. Core parser + Unify into Unified Schema v1.0.0 (dispatched by format handler)
    core_res = parse_core(insp_res, do_annotate=do_annotate, on_progress=on_progress)
    unified = core_res.unified
    parse_ms = core_res.parse_ms
    unify_ms = core_res.unify_ms

    # 3. Post-parser: Structure -> Annotate (xlsx, notes, strikethrough) -> VLM enrichment -> Render both Markdown modes
    unified.setdefault("document", {})["source_sha256"] = source_sha256
    _emit(on_progress, "post", "structure", "Normalizing structure (overlaps, headers, tables, footnotes)...")
    t0 = time.perf_counter()
    before_blocks = unified.get("blocks") or []
    is_xml_only = (unified.get("document") or {}).get("parser_backend") in ("xml_docling", "xml_xlsx_native")
    unified["blocks"] = normalize_structure(
        before_blocks,
        pages_meta=unified.get("pages") or [],
        merge_tables=not is_xml_only,
    )
    structure_ms = _ms(t0)
    _emit(
        on_progress,
        "post",
        "structure",
        f"Normalized structure ({len(before_blocks)} → {len(unified['blocks'])} blocks)",
    )

    unified_json_path = doc_dir / f"{stem}.json"
    unified_json_path.write_text(json.dumps(unified, ensure_ascii=False, indent=2), encoding="utf-8")

    annotate_usage: dict[str, Any] = {
        "model": "",
        "calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
    }
    t0 = time.perf_counter()
    if not do_annotate:
        _emit(on_progress, "post", "annotate", "Skipped annotation (do_annotate=False)")
    else:
        if _env_enabled("ENABLE_ANNOTATE_XLSX", "ENABLE_XLSX_ANNOTATE"):
            if insp_res.source_path.suffix.lower() == ".xlsx":
                run_xlsx_annotate(
                    unified_json_path,
                    source_path=insp_res.source_path,
                    on_progress=on_progress,
                )
        if _env_enabled("ENABLE_ANNOTATE_NOTES", "ENABLE_NOTES"):
            notes_pdf: Path | None = None
            if insp_res.target_format == "pdf" and insp_res.output_path.exists():
                notes_pdf = insp_res.output_path
            elif (doc_dir / f"{stem}_dirty.pdf").exists():
                notes_pdf = doc_dir / f"{stem}_dirty.pdf"
            run_notes(
                unified_json_path,
                source_path=insp_res.source_path,
                pdf_path=notes_pdf,
                sheet_page_grids=insp_res.sheet_page_grids,
                on_progress=on_progress,
            )
        if _env_enabled("ENABLE_ANNOTATE_STRIKETHROUGH", "ENABLE_STRIKETHROUGH"):
            st_stats = run_strikethrough(unified_json_path, on_progress=on_progress, usage_out=annotate_usage)
            found_cnt = st_stats["xml_updated"] + st_stats["direct_wrapped"] + st_stats["vision_annotated"]
            if found_cnt:
                _emit(
                    on_progress,
                    "post",
                    "annotate",
                    f"Annotated strikethrough in {found_cnt} block(s) "
                    f"(xml={st_stats['xml_updated']}, vec={st_stats['direct_wrapped']}, vlm={st_stats['vision_annotated']})",
                )
    annotate_ms = _ms(t0)

    enrich_usage: dict[str, Any] = {
        "model": "",
        "calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "thinking_tokens": 0,
        "total_tokens": 0,
        "cost_usd": 0.0,
    }
    t0 = time.perf_counter()
    enable_enrich_env = _env_enabled("ENABLE_ENRICH")
    if do_enrich and enable_enrich_env:
        enrich(unified_json_path, on_progress=on_progress, usage_out=enrich_usage)
    else:
        reason = "do_enrich=False" if not do_enrich else "ENABLE_ENRICH=0"
        _emit(on_progress, "post", "enrich", f"Skipped enrichment ({reason})")
    enrich_ms = _ms(t0)

    index_md_path: Path | None = None
    preview_md_path: Path | None = None
    render_ms = 0
    if do_render:
        _emit(on_progress, "post", "render", "Rendering index.md and preview.md...")
        t0 = time.perf_counter()
        ensure_preview_pdf(insp_res, unified_json_path, core_res)
        idx_out = render(unified_json_path, mode="index", show_page_markers=show_page_markers)
        prv_out = render(unified_json_path, mode="preview", show_page_markers=show_page_markers)
        render_ms = _ms(t0)
        assert isinstance(idx_out, Path) and isinstance(prv_out, Path)
        index_md_path, preview_md_path = idx_out, prv_out
        _emit(on_progress, "post", "render", f"Rendered {index_md_path.name} and {preview_md_path.name}")
    else:
        _emit(on_progress, "post", "render", "Skipped render (do_render=False)")

    total_in = annotate_usage["input_tokens"] + enrich_usage["input_tokens"]
    total_out = annotate_usage["output_tokens"] + enrich_usage["output_tokens"]
    total_thk = annotate_usage["thinking_tokens"] + enrich_usage["thinking_tokens"]
    total_tok = annotate_usage["total_tokens"] + enrich_usage["total_tokens"]
    total_cost = round(float(annotate_usage["cost_usd"]) + float(enrich_usage["cost_usd"]), 6)

    metrics: dict[str, Any] = {
        "total_latency_ms": _ms(t_total),
        "stages": {
            "pre": {"latency_ms": val_ms + norm_ms + insp_ms},
            "core": {"latency_ms": parse_ms + unify_ms},
            "post": {"latency_ms": structure_ms + annotate_ms + enrich_ms + render_ms},
        },
        "steps": {
            "validate": {"latency_ms": val_ms},
            "normalize": {"latency_ms": norm_ms},
            "inspect": {"latency_ms": insp_ms},
            "parse": {"latency_ms": parse_ms},
            "unify": {"latency_ms": unify_ms},
            "structure": {"latency_ms": structure_ms},
            "annotate": {
                "latency_ms": annotate_ms,
                "calls": annotate_usage["calls"],
                "input_tokens": annotate_usage["input_tokens"],
                "output_tokens": annotate_usage["output_tokens"],
                "thinking_tokens": annotate_usage["thinking_tokens"],
                "cost_usd": annotate_usage["cost_usd"],
            },
            "enrich": {
                "latency_ms": enrich_ms,
                "calls": enrich_usage["calls"],
                "input_tokens": enrich_usage["input_tokens"],
                "output_tokens": enrich_usage["output_tokens"],
                "thinking_tokens": enrich_usage["thinking_tokens"],
                "cost_usd": enrich_usage["cost_usd"],
            },
            "render": {"latency_ms": render_ms},
        },
        "tokens": {
            "input": total_in,
            "output": total_out,
            "thinking": total_thk,
            "total": total_tok,
        },
        "cost_usd": total_cost,
        "model": enrich_usage["model"] or annotate_usage["model"] or None,
    }

    return ParsePipelineResult(
        source_path=Path(input_path).resolve(),
        output_dir=doc_dir,
        unified_json_path=unified_json_path,
        index_md_path=index_md_path,
        preview_md_path=preview_md_path,
        red_flags=insp_res.red_flags,
        metrics=metrics,
    )
