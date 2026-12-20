"""End-to-end orchestrator for `backend.parsing` (`pre -> core -> post`)."""

from __future__ import annotations

import json
import os
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from backend.parsing.parser.pdf_paddle import parse_with_paddle
from backend.parsing.parser.unify.docling import from_docling
from backend.parsing.parser.unify.paddle import from_paddle
from backend.parsing.parser.unify.utils import (
    SCHEMA_VERSION,
    attach_docx_block_locations,
    attach_pptx_slide_locations,
)
from backend.parsing.parser.xml_docling import parse_with_docling
from backend.parsing.post_processing.annotate.notes.run import run_notes
from backend.parsing.post_processing.annotate.strikethrough.run import run_strikethrough
from backend.parsing.post_processing.annotate.xlsx.run import run_xlsx_annotate
from backend.parsing.post_processing.enrich.run import enrich
from backend.parsing.post_processing.render.run import render
from backend.parsing.post_processing.structure.run import normalize_structure
from backend.parsing.pre_processing.inspect.pdf_split import convert_xlsx_to_smart_pdf_with_ranges
from backend.parsing.pre_processing.inspect.pptx_layout import convert_pptx_with_offslide_expansion
from backend.parsing.pre_processing.inspect.run import InspectionResult, inspect
from backend.parsing.post_processing.annotate.xlsx.location import (
    load_xlsx_sheet_occupancy,
    project_bbox_to_sheet_location,
    snap_sheet_location_to_xml,
)
from backend.parsing.pre_processing.normalize import normalize
from backend.parsing.pre_processing.office_com import convert_with_office_com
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


def _build_mixed_xlsx_preview_pdf(
    clean_xlsx_path: Path,
    dirty_pdf_path: Path,
    preview_pdf_path: Path,
    sheet_order: tuple[str, ...],
    dirty_sheet_ranges: tuple[tuple[str, int, int], ...],
) -> tuple[list[tuple[str, int, int]], dict[int, int]]:
    """Assemble `preview.pdf` in original `sheet_order` by copying dirty pages verbatim from `dirty.pdf`
    (preserving 1-to-1 Paddle bbox geometry) and inserting smart-split clean sheet pages.

    Returns `(final_sheet_ranges, dirty_page_remap)` where `dirty_page_remap[old_dirty_pno] = new_preview_pno`.
    """
    import tempfile
    import pymupdf

    dirty_by_sheet = {sname: (p0, p1) for sname, p0, p1 in dirty_sheet_ranges}
    clean_by_sheet: dict[str, tuple[int, int]] = {}
    final_ranges: list[tuple[str, int, int]] = []
    dirty_page_remap: dict[int, int] = {}

    with tempfile.TemporaryDirectory(prefix="xlsx_mixed_preview_") as td:
        clean_pdf_path = Path(td) / "clean.pdf"
        _, clean_ranges = convert_xlsx_to_smart_pdf_with_ranges(clean_xlsx_path, clean_pdf_path)
        clean_by_sheet = {sname: (p0, p1) for sname, p0, p1 in clean_ranges}

        clean_doc = pymupdf.open(str(clean_pdf_path))
        dirty_doc = pymupdf.open(str(dirty_pdf_path))
        out_doc = pymupdf.open()
        try:
            for sname in sheet_order:
                if sname in dirty_by_sheet:
                    dp0, dp1 = dirty_by_sheet[sname]
                    new_p0 = len(out_doc) + 1
                    out_doc.insert_pdf(dirty_doc, from_page=dp0 - 1, to_page=dp1 - 1)
                    new_p1 = len(out_doc)
                    final_ranges.append((sname, new_p0, new_p1))
                    for offset in range(dp1 - dp0 + 1):
                        dirty_page_remap[dp0 + offset] = new_p0 + offset
                elif sname in clean_by_sheet:
                    cp0, cp1 = clean_by_sheet[sname]
                    new_p0 = len(out_doc) + 1
                    out_doc.insert_pdf(clean_doc, from_page=cp0 - 1, to_page=cp1 - 1)
                    new_p1 = len(out_doc)
                    final_ranges.append((sname, new_p0, new_p1))
            preview_pdf_path.parent.mkdir(parents=True, exist_ok=True)
            out_doc.save(str(preview_pdf_path), garbage=3, deflate=True)
        finally:
            out_doc.close()
            clean_doc.close()
            dirty_doc.close()

    return final_ranges, dirty_page_remap


def _align_xlsx_preview_pages(
    unified_json_path: Path,
    preview_pdf_path: Path,
    sheet_ranges: list[tuple[str, int, int]],
    *,
    dirty_page_remap: dict[int, int] | None = None,
) -> None:
    """Align XLSX block/comment `provenance.page_no` and `doc['pages']` to the actual multi-page preview PDF."""
    if not sheet_ranges or not unified_json_path.is_file() or not preview_pdf_path.is_file():
        return
    range_by_sheet = {sname: (p0, p1) for sname, p0, p1 in sheet_ranges}
    doc = json.loads(unified_json_path.read_text(encoding="utf-8"))
    blocks = doc.get("blocks") or []
    if not blocks:
        return

    fitz_doc = None
    try:
        import pymupdf

        fitz_doc = pymupdf.open(str(preview_pdf_path))
    except Exception:
        fitz_doc = None

    changed = False
    try:
        # Remap `doc['pages']` from dirty.pdf numbering to preview.pdf numbering so Paddle pixel bboxes scale 1-to-1
        if dirty_page_remap and isinstance(doc.get("pages"), list):
            remapped_pages: dict[int, dict[str, Any]] = {}
            for pm in doc["pages"]:
                if not isinstance(pm, dict) or pm.get("page_no") is None:
                    continue
                old_pno = int(pm["page_no"])
                new_pno = dirty_page_remap.get(old_pno, old_pno)
                remapped_pages[new_pno] = {**pm, "page_no": new_pno}
            if fitz_doc is not None:
                for p_idx in range(len(fitz_doc)):
                    pno = p_idx + 1
                    if pno not in remapped_pages:
                        rect = fitz_doc[p_idx].rect
                        remapped_pages[pno] = {
                            "page_no": pno,
                            "width": round(float(rect.width)),
                            "height": round(float(rect.height)),
                        }
            doc["pages"] = [remapped_pages[k] for k in sorted(remapped_pages)]
            doc.setdefault("document", {})["num_pages"] = len(fitz_doc) if fitz_doc is not None else len(doc["pages"])
            changed = True

        for blk in blocks:
            hpath = blk.get("heading_path") or []
            sname = hpath[0] if hpath else ""
            if sname not in range_by_sheet:
                continue
            p0, p1 = range_by_sheet[sname]
            prov = blk.setdefault("provenance", {})

            # Preserve exact per-page Paddle coordinates using `dirty_page_remap`
            if dirty_page_remap and prov.get("source_backend") == "pdf_paddle" and prov.get("page_no") is not None:
                old_pno = int(prov["page_no"])
                if old_pno in dirty_page_remap:
                    new_pno = dirty_page_remap[old_pno]
                    if prov.get("page_no") != new_pno:
                        prov["page_no"] = new_pno
                        changed = True
                    continue

            if blk.get("type") == "comment" and p1 > p0 and fitz_doc is not None:
                # Locate the exact page within [p0..p1] for comments on multi-page sheets
                payload = blk.get("payload") or {}
                anchor = str(payload.get("anchor_text") or "")
                # Try searching cell value (after ': ') or row/col token inside the sheet's page range
                queries: list[str] = []
                if ": " in anchor:
                    val_part = anchor.split(": ", 1)[1].strip()
                    if len(val_part) >= 2:
                        queries.append(val_part[:60])
                if "(" in anchor and ")" in anchor:
                    inner = anchor.split("(", 1)[1].split(")", 1)[0]
                    for piece in reversed(inner.split("·")):
                        pt = piece.strip()
                        if len(pt) >= 2:
                            queries.append(pt[:60])

                matched_page: int | None = None
                for q in queries:
                    for pno in range(p0, p1 + 1):
                        if 1 <= pno <= len(fitz_doc):
                            try:
                                if fitz_doc[pno - 1].search_for(q):
                                    matched_page = pno
                                    break
                            except Exception:
                                pass
                    if matched_page is not None:
                        break

                new_pno = matched_page if matched_page is not None else p0
                if prov.get("page_no") != new_pno:
                    prov["page_no"] = new_pno
                    changed = True
            else:
                if prov.get("page_no") != p0:
                    prov["page_no"] = p0
                    changed = True
                new_end = p1 if p1 > p0 else None
                if prov.get("page_end") != new_end:
                    prov["page_end"] = new_end
                    changed = True
    finally:
        if fitz_doc is not None:
            fitz_doc.close()

    if changed:
        unified_json_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")


def _merge_xlsx_sheets(
    insp: InspectionResult,
    on_progress: ProgressCallback | None = None,
    *,
    do_annotate: bool = True,
) -> tuple[dict[str, Any], int, int]:
    """Parse clean XLSX sheets via Docling and dirty sheet PDFs via PaddleOCR-VL, then merge in original sheet order."""
    blocks_by_sheet: dict[str, list[dict[str, Any]]] = {}
    doc_dir = insp.output_path.parent
    parse_ms = 0
    unify_ms = 0

    if insp.target_format == "xlsx" and insp.output_path.exists():
        _emit(on_progress, "core", "parse", "Parsing clean XLSX sheets via Docling...")
        t_p = time.perf_counter()
        doc_res = parse_with_docling(insp.output_path, do_annotate=do_annotate)
        parse_ms += _ms(t_p)
        t_u = time.perf_counter()
        u_clean = from_docling(
            doc_res.data,
            source_file=insp.source_path.name,
            source_format="xlsx",
            red_flags=insp.red_flags,
            output_dir=doc_dir,
        )
        for blk in u_clean.get("blocks") or []:
            hpath = blk.get("heading_path") or []
            sname = hpath[0] if hpath else (insp.sheet_order[0] if insp.sheet_order else "Sheet1")
            blocks_by_sheet.setdefault(sname, []).append(blk)
        unify_ms += _ms(t_u)

    dirty_pages: list[dict[str, Any]] = []
    dirty_pdf: Path | None = None
    if insp.sheet_page_ranges:
        dirty_pdf = insp.extra_outputs[0] if insp.target_format == "xlsx" and insp.extra_outputs else insp.output_path

    if dirty_pdf is not None and dirty_pdf.exists():
        n_sheets = len(insp.sheet_page_ranges)
        _emit(on_progress, "core", "parse", f"Parsing {n_sheets} dirty sheet(s) ({dirty_pdf.name}) via PaddleOCR-VL...")
        t_p = time.perf_counter()
        pad_res = parse_with_paddle(
            dirty_pdf,
            on_progress=(lambda msg: _emit(on_progress, "core", "parse", msg)) if on_progress else None,
            use_doc_orientation_classify=False,
        )
        parse_ms += _ms(t_p)
        t_u = time.perf_counter()
        u_dirty = from_paddle(
            pad_res.data,
            source_file=dirty_pdf.name,
            source_format="pdf",
            red_flags=insp.red_flags,
            pdf_path=dirty_pdf,
            output_dir=doc_dir,
            synthetic_pages=True,
        )
        dirty_pages = list(u_dirty.get("pages") or [])
        grid_by_page = {g.page_no: g for g in insp.sheet_page_grids}
        occ_by_sheet = load_xlsx_sheet_occupancy(insp.source_path) if grid_by_page else {}
        paddle_page_dims: dict[int, tuple[float | None, float | None]] = {
            int(pm["page_no"]): (pm.get("width"), pm.get("height"))
            for pm in dirty_pages
            if pm.get("page_no") is not None
        }
        page_to_sheet: dict[int, str] = {}
        for sname, p0, p1 in insp.sheet_page_ranges:
            for pno in range(p0, p1 + 1):
                page_to_sheet[pno] = sname

        for blk in u_dirty.get("blocks") or []:
            prov = blk.get("provenance") or {}
            pno = int(prov.get("page_no") or 1)
            sname = page_to_sheet.get(pno) or insp.sheet_page_ranges[0][0]
            hpath = list(blk.get("heading_path") or [])
            if not hpath or hpath[0] != sname:
                blk["heading_path"] = [sname, *hpath]
            grid = grid_by_page.get(pno)
            if grid is not None and prov.get("bbox"):
                pw, ph = paddle_page_dims.get(pno, (None, None))
                loc = project_bbox_to_sheet_location(
                    prov.get("bbox"),
                    grid,
                    paddle_page_w=pw,
                    paddle_page_h=ph,
                )
                if loc is not None:
                    loc = snap_sheet_location_to_xml(
                        loc,
                        occ_by_sheet.get(sname),
                        block_type=str(blk.get("type") or ""),
                    )
                if loc is not None:
                    prov["location"] = loc
            blocks_by_sheet.setdefault(sname, []).append(blk)

        for sname, p0, _ in insp.sheet_page_ranges:
            sheet_blocks = blocks_by_sheet.setdefault(sname, [])
            has_sheet_heading = bool(
                sheet_blocks and sheet_blocks[0].get("type") == "heading" and sheet_blocks[0].get("text") == sname
            )
            if not has_sheet_heading:
                sheet_blocks.insert(
                    0,
                    {
                        "id": "b_0000",
                        "order": 0,
                        "type": "heading",
                        "heading_path": [sname],
                        "text": sname,
                        "payload": {"level": 1},
                        "enrichment": None,
                        "provenance": {
                            "page_no": p0,
                            "page_end": None,
                            "bbox": None,
                            "source_backend": "pdf_paddle",
                            "source_label": "sheet",
                            "source_id": sname,
                        },
                        "include_in_markdown": True,
                    },
                )
        unify_ms += _ms(t_u)

    t_m = time.perf_counter()
    merged_blocks: list[dict[str, Any]] = []
    order = 0
    ordered_names = list(insp.sheet_order) + [s for s in blocks_by_sheet if s not in insp.sheet_order]
    for sname in ordered_names:
        sheet_id_remap: dict[str, str] = {}
        sheet_list = blocks_by_sheet.get(sname, [])
        for blk in sheet_list:
            old_id = str(blk.get("id") or "")
            order += 1
            new_id = f"b_{order:04d}"
            if old_id and old_id != "b_0000":
                sheet_id_remap[old_id] = new_id
            blk["id"] = new_id
            blk["order"] = order
            merged_blocks.append(blk)
        if sheet_id_remap:
            for blk in sheet_list:
                payload = blk.get("payload")
                if isinstance(payload, dict) and payload.get("parent_table_id"):
                    mapped = sheet_id_remap.get(str(payload["parent_table_id"]))
                    if mapped:
                        payload["parent_table_id"] = mapped
    unify_ms += _ms(t_m)

    _emit(on_progress, "core", "unify", f"Merged {len(merged_blocks)} blocks across {len(ordered_names)} sheet(s)")
    unified = {
        "schema_version": SCHEMA_VERSION,
        "document": {
            "doc_id": insp.source_path.stem,
            "source_file": insp.source_path.name,
            "source_format": "xlsx",
            "parser_backend": "xml_docling+pdf_paddle",
            "sheet_name": None,
            "num_pages": len(dirty_pages) if dirty_pages else None,
            "languages": [],
            "red_flags": list(insp.red_flags),
        },
        "pages": dirty_pages,
        "blocks": merged_blocks,
    }
    return unified, parse_ms, unify_ms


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

    # 2. Core parser + Unify into Unified Schema v1.0.0
    if insp_res.sheet_order:
        unified, parse_ms, unify_ms = _merge_xlsx_sheets(
            insp_res, on_progress=on_progress, do_annotate=do_annotate
        )
    elif insp_res.target_format == "pdf":
        _emit(on_progress, "core", "parse", "Parsing PDF via PaddleOCR-VL...")
        t0 = time.perf_counter()
        is_native_pdf = insp_res.source_path.suffix.lower() == ".pdf"
        pad_res = parse_with_paddle(
            insp_res.output_path,
            on_progress=(lambda msg: _emit(on_progress, "core", "parse", msg)) if on_progress else None,
            use_doc_orientation_classify=is_native_pdf,
        )
        parse_ms = _ms(t0)
        t0 = time.perf_counter()
        unified = from_paddle(
            pad_res.data,
            source_file=insp_res.source_path.name,
            source_format="pdf",
            red_flags=insp_res.red_flags,
            pdf_path=insp_res.output_path,
            output_dir=doc_dir,
        )
        src_ext = insp_res.source_path.suffix.lower()
        if src_ext == ".pptx":
            attach_pptx_slide_locations(unified, insp_res.source_path)
        elif src_ext == ".docx":
            attach_docx_block_locations(unified, insp_res.source_path)
        unify_ms = _ms(t0)
        _emit(on_progress, "core", "unify", f"Unified {len(unified.get('blocks') or [])} blocks from PaddleOCR-VL")
    else:
        _emit(on_progress, "core", "parse", f"Parsing {insp_res.target_format.upper()} via Docling...")
        t0 = time.perf_counter()
        doc_res = parse_with_docling(insp_res.output_path, do_annotate=do_annotate)
        parse_ms = _ms(t0)
        t0 = time.perf_counter()
        unified = from_docling(
            doc_res.data,
            source_file=insp_res.source_path.name,
            source_format=insp_res.target_format,
            red_flags=insp_res.red_flags,
            output_dir=doc_dir,
        )
        if insp_res.target_format == "pptx":
            attach_pptx_slide_locations(unified, insp_res.source_path)
        unify_ms = _ms(t0)
        _emit(on_progress, "core", "unify", f"Unified {len(unified.get('blocks') or [])} blocks from Docling")

    # 3. Post-parser: Structure -> Annotate (xlsx, notes, strikethrough) -> VLM enrichment -> Render both Markdown modes
    unified.setdefault("document", {})["source_sha256"] = source_sha256
    _emit(on_progress, "post", "structure", "Normalizing structure (overlaps, headers, tables, footnotes)...")
    t0 = time.perf_counter()
    before_blocks = unified.get("blocks") or []
    is_docling_only = (unified.get("document") or {}).get("parser_backend") == "xml_docling"
    unified["blocks"] = normalize_structure(
        before_blocks,
        pages_meta=unified.get("pages") or [],
        merge_tables=not is_docling_only,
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
        preview_pdf_path = doc_dir / f"{stem}.pdf"
        dirty_pdf_path = doc_dir / f"{stem}_dirty.pdf"
        clean_xlsx_path = doc_dir / f"{stem}_clean.xlsx"
        if not preview_pdf_path.exists():
            ext = insp_res.source_path.suffix.lower()
            if ext == ".xlsx":
                if dirty_pdf_path.exists() and not clean_xlsx_path.exists():
                    shutil.copyfile(dirty_pdf_path, preview_pdf_path)
                elif dirty_pdf_path.exists() and clean_xlsx_path.exists() and insp_res.sheet_order:
                    sheet_ranges, dirty_remap = _build_mixed_xlsx_preview_pdf(
                        clean_xlsx_path,
                        dirty_pdf_path,
                        preview_pdf_path,
                        insp_res.sheet_order,
                        insp_res.sheet_page_ranges,
                    )
                    _align_xlsx_preview_pages(
                        unified_json_path,
                        preview_pdf_path,
                        sheet_ranges,
                        dirty_page_remap=dirty_remap,
                    )
                else:
                    _, sheet_ranges = convert_xlsx_to_smart_pdf_with_ranges(insp_res.source_path, preview_pdf_path)
                    _align_xlsx_preview_pages(unified_json_path, preview_pdf_path, sheet_ranges)
            elif ext == ".pptx":
                convert_pptx_with_offslide_expansion(
                    insp_res.source_path,
                    preview_pdf_path,
                    lambda s, d: convert_with_office_com(s, d, "pdf"),
                )
            elif ext == ".docx":
                convert_with_office_com(insp_res.source_path, preview_pdf_path, "pdf")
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
