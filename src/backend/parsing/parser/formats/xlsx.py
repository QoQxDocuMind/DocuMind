"""XLSX 2-branch (`clean` | `dirty`) sheet merging, direct media/chart extraction, & preview PDF alignment.

Extracted from `backend.parsing.run` so the top-level pipeline orchestrator stays concise.
- `clean` sheets (including `oversized` and pure `chart`/`media` sheets): parsed via `xlsx_native` XML parser,
  enriched in `core/unify` with Direct OOXML Media & Chart `figure` blocks (0% Docling, 0% PaddleOCR-VL).
- `dirty` sheets (shapes, SmartArt, OLE, ink, chartsheets): parsed via LibreOffice + PaddleOCR-VL.
"""

from __future__ import annotations

import json
import posixpath
import shutil
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from backend.parsing.parser.engines.paddle import parse_with_paddle
from backend.parsing.parser.engines.xlsx_native import parse_xlsx_native
from backend.parsing.parser.formats.base import CoreParseResult
from backend.parsing.parser.unify.paddle import from_paddle
from backend.parsing.parser.unify.utils import SCHEMA_VERSION
from backend.parsing.post_processing.annotate.xlsx.location import (
    load_xlsx_sheet_occupancy,
    parse_a1_range,
    parse_a1_ref,
    project_bbox_to_sheet_location,
    snap_sheet_location_to_xml,
)
from backend.parsing.pre_processing.inspect.pdf_split import convert_xlsx_to_smart_pdf_with_ranges
from backend.parsing.pre_processing.inspect.run import InspectionResult
from backend.parsing.pre_processing.inspect.xlsx_inspect import _read_xlsx_sheets_stdlib

ProgressCallback = Callable[[str, str, str], None]

_RASTER_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def _emit(cb: ProgressCallback | None, stage: str, action: str, message: str) -> None:
    if cb is not None:
        cb(stage, action, message)


def _ms(start: float) -> int:
    return round((time.perf_counter() - start) * 1000)


def _col_letter(col_1based: int) -> str:
    n = max(1, col_1based)
    chars: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def _sheet_axis_geometry(
    ws_root: ET.Element,
    extra_cols: list[int],
    extra_rows: list[int],
) -> tuple[int, int, dict[int, float], int, int, dict[int, float]]:
    """Compute sheet used bounds and per-col widths / per-row heights for proportional PDF chart cropping."""
    ss_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    cols: list[int] = list(extra_cols)
    rows: list[int] = list(extra_rows)
    row_h: dict[int, float] = {}
    for row_el in ws_root.iter(f"{{{ss_ns}}}row"):
        r_idx = int(row_el.attrib.get("r", "0") or "0")
        ht = row_el.attrib.get("ht")
        if r_idx > 0 and ht:
            try:
                row_h[r_idx] = max(1.0, float(ht))
            except ValueError:
                pass
    for c in ws_root.iter(f"{{{ss_ns}}}c"):
        if (
            c.find(f"{{{ss_ns}}}v") is None
            and c.find(f"{{{ss_ns}}}is") is None
            and c.find(f"{{{ss_ns}}}f") is None
        ):
            continue
        ref = parse_a1_ref(c.attrib.get("r", ""))
        if ref is not None:
            cols.append(ref[0])
            rows.append(ref[1])

    min_c, max_c = (min(cols), max(cols)) if cols else (1, 1)
    min_r, max_r = (min(rows), max(rows)) if rows else (1, 1)
    col_w: dict[int, float] = {}
    for col_el in ws_root.findall(f".//{{{ss_ns}}}col"):
        cmin = int(col_el.attrib.get("min", "0") or "0")
        cmax = int(col_el.attrib.get("max", "0") or "0")
        try:
            w = max(0.5, float(col_el.attrib.get("width", "8.43") or "8.43"))
        except ValueError:
            w = 8.43
        for ci in range(max(1, cmin), min(cmax, max_c) + 1):
            col_w[ci] = w
    return min_c, max_c, col_w, min_r, max_r, row_h


def _crop_chart_from_clean_pdf(
    pdf_doc: Any,
    sheet_range: tuple[int, int],
    geom: tuple[int, int, dict[int, float], int, int, dict[int, float]],
    anchor: tuple[int, int, int, int],
    out_png: Path,
) -> bool:
    """Crop a chart's `twoCellAnchor (c0, r0, c1, r1)` proportionally from the sheet's rendered PDF pages."""
    import pymupdf

    p0, p1 = sheet_range
    if p0 < 1 or p1 > len(pdf_doc) or p0 > p1:
        return False

    min_c, max_c, col_w, min_r, max_r, row_h = geom
    c0, r0, c1, r1 = anchor

    cum_x = [0.0]
    for ci in range(min_c, max_c + 1):
        cum_x.append(cum_x[-1] + col_w.get(ci, 8.43))
    tot_w = max(1.0, cum_x[-1])

    cum_y = [0.0]
    for ri in range(min_r, max_r + 1):
        cum_y.append(cum_y[-1] + row_h.get(ri, 15.0))
    tot_h = max(1.0, cum_y[-1])

    def _x_frac(c: int) -> float:
        idx = max(0, min(len(cum_x) - 1, c - min_c))
        return cum_x[idx] / tot_w

    def _y_frac(r: int) -> float:
        idx = max(0, min(len(cum_y) - 1, r - min_r))
        return cum_y[idx] / tot_h

    xf0 = max(0.0, min(0.98, _x_frac(c0)))
    xf1 = max(xf0 + 0.02, min(1.0, _x_frac(c1 + 1)))
    yf0 = max(0.0, min(0.98, _y_frac(r0)))
    yf1 = max(yf0 + 0.02, min(1.0, _y_frac(r1 + 1)))

    # Map fractional y-span across the sheet's rendered PDF pages [p0..p1]
    page_heights = [float(pdf_doc[pi - 1].rect.height) for pi in range(p0, p1 + 1)]
    total_pdf_h = max(1.0, sum(page_heights))
    abs_y0 = yf0 * total_pdf_h
    abs_y1 = yf1 * total_pdf_h

    acc_y = 0.0
    best_page_idx: int | None = None
    best_overlap = 0.0
    best_clip_y = (0.0, 0.0)
    for offset, ph in enumerate(page_heights):
        py0, py1 = acc_y, acc_y + ph
        ov0, ov1 = max(abs_y0, py0), min(abs_y1, py1)
        if ov1 - ov0 > best_overlap:
            best_overlap = ov1 - ov0
            best_page_idx = p0 - 1 + offset
            best_clip_y = (max(0.0, ov0 - py0), min(ph, ov1 - py0))
        acc_y += ph

    if best_page_idx is None or best_overlap < 8.0:
        return False

    page = pdf_doc[best_page_idx]
    pw, ph = float(page.rect.width), float(page.rect.height)
    est = pymupdf.Rect(
        max(0.0, xf0 * pw),
        max(0.0, best_clip_y[0]),
        min(pw, xf1 * pw),
        min(ph, best_clip_y[1]),
    )
    # Snap to the exact LibreOffice outer vector border rectangle of the chart when available
    search_zone = pymupdf.Rect(
        max(0.0, est.x0 - 40.0),
        max(0.0, est.y0 - 80.0),
        min(pw, est.x1 + 40.0),
        min(ph, est.y1 + 80.0),
    )
    snapped: Any = None
    best_score = 0.0
    for dr in page.get_drawings():
        r = dr.get("rect")
        if r is None or r.width < 60.0 or r.height < 40.0 or r.width > pw * 0.96:
            continue
        inter_sz = r & search_zone
        if inter_sz.is_empty:
            continue
        inter = r & est
        inter_area = inter.get_area() if not inter.is_empty else 0.0
        union_area = max(1.0, r.get_area() + est.get_area() - inter_area)
        iou = inter_area / union_area
        # Prefer outer chart border frame (higher IoU, tie-break slightly toward larger enclosing frame)
        score = iou + (0.05 if inter_area > 0 else 0.0) + min(0.05, r.get_area() / max(1.0, pw * ph))
        if score > best_score and (iou >= 0.15 or (inter_sz.get_area() / max(1.0, r.get_area())) >= 0.6):
            best_score = score
            snapped = r

    if snapped is not None:
        clip = pymupdf.Rect(
            max(0.0, snapped.x0 - 3.0),
            max(0.0, snapped.y0 - 3.0),
            min(pw, snapped.x1 + 3.0),
            min(ph, snapped.y1 + 3.0),
        )
    else:
        pad_x, pad_y = 6.0, 6.0
        clip = pymupdf.Rect(
            max(0.0, est.x0 - pad_x),
            max(0.0, est.y0 - pad_y),
            min(pw, est.x1 + pad_x),
            min(ph, est.y1 + pad_y),
        )
    if clip.width < 12.0 or clip.height < 12.0:
        return False

    out_png.parent.mkdir(parents=True, exist_ok=True)
    pix = page.get_pixmap(matrix=pymupdf.Matrix(2.0, 2.0), clip=clip, alpha=False)
    pix.save(str(out_png))
    return out_png.exists() and out_png.stat().st_size > 0


def extract_clean_xlsx_figures(
    src_xlsx: Path,
    target_sheets: set[str],
    doc_dir: Path,
    *,
    clean_xlsx_path: Path | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], Path | None, list[tuple[str, int, int]]]:
    """Extract embedded images (`xl/media/`) & cropped Excel Charts (`xl/charts/`) for `clean` sheets (0% Paddle).

    Returns `(figures_by_sheet, cached_clean_pdf, cached_clean_ranges)`.
    """
    if not target_sheets or not src_xlsx.is_file():
        return {}, None, []

    xdr_ns = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
    a_ns = "http://schemas.openxmlformats.org/drawingml/2006/main"
    r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    c_ns = "http://schemas.openxmlformats.org/drawingml/2006/chart"
    pkg_ns = "http://schemas.openxmlformats.org/package/2006/relationships"

    sheets_info = _read_xlsx_sheets_stdlib(src_xlsx)
    images_dir = doc_dir / "images"
    figures_by_sheet: dict[str, list[dict[str, Any]]] = {}
    pending_crops: list[tuple[str, str, tuple[int, int, int, int], dict[str, Any]]] = []
    sheet_ws_paths: dict[str, str] = {}
    img_counter = 0

    try:
        with zipfile.ZipFile(src_xlsx, "r") as zf:
            names = set(zf.namelist())
            for sname, spath, _ in sheets_info:
                if sname not in target_sheets or not spath or spath not in names or "chartsheets/" in spath:
                    continue
                sheet_ws_paths[sname] = spath
                rels_p = posixpath.join(posixpath.dirname(spath), "_rels", f"{posixpath.basename(spath)}.rels")
                if rels_p not in names:
                    continue
                try:
                    srels = ET.fromstring(zf.read(rels_p))
                except ET.ParseError:
                    continue

                for rel in srels.findall(f"{{{pkg_ns}}}Relationship"):
                    if not (rel.attrib.get("Type") or "").lower().endswith("/relationships/drawing"):
                        continue
                    tgt = (rel.attrib.get("Target") or "").strip()
                    draw_path = (
                        tgt.lstrip("/")
                        if tgt.startswith("/")
                        else posixpath.normpath(posixpath.join(posixpath.dirname(spath), tgt)).lstrip("/")
                    )
                    if draw_path not in names:
                        continue
                    draw_rels_p = posixpath.join(
                        posixpath.dirname(draw_path), "_rels", f"{posixpath.basename(draw_path)}.rels"
                    )
                    rid_map: dict[str, tuple[str, str]] = {}
                    if draw_rels_p in names:
                        try:
                            dr_root = ET.fromstring(zf.read(draw_rels_p))
                            for drel in dr_root.findall(f"{{{pkg_ns}}}Relationship"):
                                drid = drel.attrib.get("Id") or ""
                                drt = (drel.attrib.get("Type") or "").lower()
                                dtgt = (drel.attrib.get("Target") or "").strip()
                                if drid and dtgt:
                                    full_t = (
                                        dtgt.lstrip("/")
                                        if dtgt.startswith("/")
                                        else posixpath.normpath(
                                            posixpath.join(posixpath.dirname(draw_path), dtgt)
                                        ).lstrip("/")
                                    )
                                    rid_map[drid] = (drt, full_t)
                        except ET.ParseError:
                            pass

                    try:
                        droot = ET.fromstring(zf.read(draw_path))
                    except ET.ParseError:
                        continue

                    for anc in list(droot.findall(f"{{{xdr_ns}}}twoCellAnchor")) + list(
                        droot.findall(f"{{{xdr_ns}}}oneCellAnchor")
                    ):
                        fr = anc.find(f"{{{xdr_ns}}}from")
                        if fr is None:
                            continue
                        c0 = int(fr.findtext(f"{{{xdr_ns}}}col") or "0") + 1
                        r0 = int(fr.findtext(f"{{{xdr_ns}}}row") or "0") + 1
                        to = anc.find(f"{{{xdr_ns}}}to")
                        if to is not None:
                            c1 = max(c0, int(to.findtext(f"{{{xdr_ns}}}col") or "0") + 1)
                            r1 = max(r0, int(to.findtext(f"{{{xdr_ns}}}row") or "0") + 1)
                        else:
                            c1, r1 = c0 + 6, r0 + 18
                        addr = f"{_col_letter(c0)}{r0}:{_col_letter(c1)}{r1}"

                        # 1) Embedded Picture (<xdr:pic>)
                        pic = anc.find(f"{{{xdr_ns}}}pic")
                        if pic is not None:
                            blip = pic.find(f".//{{{a_ns}}}blip")
                            rid = blip.attrib.get(f"{{{r_ns}}}embed", "") if blip is not None else ""
                            _, media_p = rid_map.get(rid, ("", ""))
                            if not media_p or media_p not in names:
                                continue
                            img_counter += 1
                            ext = Path(media_p).suffix.lower() or ".png"
                            rel_img: str | None = None
                            if ext in _RASTER_EXTS:
                                images_dir.mkdir(parents=True, exist_ok=True)
                                out_name = f"xlsx_media_{img_counter:03d}{ext}"
                                (images_dir / out_name).write_bytes(zf.read(media_p))
                                rel_img = f"images/{out_name}"
                            blk = {
                                "id": f"b_m{img_counter:04d}",
                                "order": 0,
                                "type": "figure",
                                "heading_path": [sname],
                                "text": "",
                                "payload": {"image_path": rel_img, "caption": ""},
                                "enrichment": None,
                                "provenance": {
                                    "page_no": 1,
                                    "page_end": None,
                                    "bbox": None,
                                    "source_backend": "xml_xlsx_drawing",
                                    "source_label": "image",
                                    "source_id": f"{sname}:{addr}:img{img_counter}",
                                    "location": {"kind": "sheet", "sheet": sname, "address": addr},
                                },
                                "include_in_markdown": True,
                            }
                            figures_by_sheet.setdefault(sname, []).append(blk)
                            if rel_img is None:
                                pending_crops.append((sname, f"xlsx_media_{img_counter:03d}.png", (c0, r0, c1, r1), blk))
                            continue

                        # 2) Native Excel Chart (<xdr:graphicFrame> -> <c:chart>)
                        gf = anc.find(f"{{{xdr_ns}}}graphicFrame")
                        if gf is not None:
                            ch = gf.find(f".//{{{c_ns}}}chart")
                            rid = ch.attrib.get(f"{{{r_ns}}}id", "") if ch is not None else ""
                            _, chart_p = rid_map.get(rid, ("", ""))
                            if not chart_p:
                                continue
                            img_counter += 1
                            blk = {
                                "id": f"b_c{img_counter:04d}",
                                "order": 0,
                                "type": "figure",
                                "heading_path": [sname],
                                "text": "",
                                "payload": {"image_path": None, "caption": ""},
                                "enrichment": None,
                                "provenance": {
                                    "page_no": 1,
                                    "page_end": None,
                                    "bbox": None,
                                    "source_backend": "xml_xlsx_drawing",
                                    "source_label": "chart",
                                    "source_id": f"{sname}:{addr}:chart{img_counter}",
                                    "location": {"kind": "sheet", "sheet": sname, "address": addr},
                                },
                                "include_in_markdown": True,
                            }
                            figures_by_sheet.setdefault(sname, []).append(blk)
                            # Skip cropping collapsed 1-cell charts (e.g. B5:B5 macro placeholders); XML series still link
                            if not (c0 == c1 and r0 == r1):
                                pending_crops.append((sname, f"xlsx_chart_{img_counter:03d}.png", (c0, r0, c1, r1), blk))
    except zipfile.BadZipFile:
        return {}, None, []

    cached_pdf: Path | None = None
    cached_ranges: list[tuple[str, int, int]] = []

    # Crop native Excel charts (and non-raster WMF/EMF media) from a single cached clean PDF
    if pending_crops:
        try:
            import pymupdf

            src_for_pdf = clean_xlsx_path if (clean_xlsx_path is not None and clean_xlsx_path.exists()) else src_xlsx
            cand_pdf = doc_dir / f"{src_xlsx.stem}__clean_preview.pdf"
            _, cached_ranges = convert_xlsx_to_smart_pdf_with_ranges(src_for_pdf, cand_pdf)
            if cand_pdf.exists():
                cached_pdf = cand_pdf
                range_by_sheet = {sn: (p0, p1) for sn, p0, p1 in cached_ranges}
                geom_cache: dict[str, tuple[int, int, dict[int, float], int, int, dict[int, float]]] = {}
                with zipfile.ZipFile(src_xlsx, "r") as zf:
                    pdf_doc = pymupdf.open(str(cand_pdf))
                    try:
                        for sname, out_fname, anchor, blk in pending_crops:
                            sr = range_by_sheet.get(sname)
                            if sr is None:
                                continue
                            if sname not in geom_cache:
                                spath = sheet_ws_paths.get(sname, "")
                                extra_c = [a[0] for sn, _, a, _ in pending_crops if sn == sname] + [
                                    a[2] for sn, _, a, _ in pending_crops if sn == sname
                                ]
                                extra_r = [a[1] for sn, _, a, _ in pending_crops if sn == sname] + [
                                    a[3] for sn, _, a, _ in pending_crops if sn == sname
                                ]
                                ws_root = ET.fromstring(zf.read(spath))
                                geom_cache[sname] = _sheet_axis_geometry(ws_root, extra_c, extra_r)
                            out_png = images_dir / out_fname
                            if _crop_chart_from_clean_pdf(pdf_doc, sr, geom_cache[sname], anchor, out_png):
                                blk["payload"]["image_path"] = f"images/{out_fname}"
                    finally:
                        pdf_doc.close()
        except Exception:
            pass

    return figures_by_sheet, cached_pdf, cached_ranges


def _interleave_sheet_blocks_by_row(sname: str, blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort blocks within a sheet in A1 top-row order while keeping the sheet heading first."""
    if len(blocks) <= 2:
        return blocks

    def _row_sort_key(pair: tuple[int, dict[str, Any]]) -> tuple[int, int, int]:
        orig_idx, b = pair
        if b.get("type") == "heading" and (b.get("text") or "").strip() == sname:
            return (0, 0, orig_idx)
        loc = (b.get("provenance") or {}).get("location")
        if isinstance(loc, dict) and loc.get("address"):
            rng = parse_a1_range(str(loc["address"]))
            if rng is not None:
                return (1, rng[1], orig_idx)
        return (2, 10**9, orig_idx)

    return [b for _, b in sorted(enumerate(blocks), key=_row_sort_key)]


def attach_clean_xlsx_figures_to_doc(
    unified: dict[str, Any],
    src_xlsx: Path,
    doc_dir: Path,
) -> tuple[Path | None, list[tuple[str, int, int]]]:
    """Attach direct media/chart `figure` blocks to an all-clean Docling XLSX unified document."""
    sheets_info = _read_xlsx_sheets_stdlib(src_xlsx)
    all_sheets = [s[0] for s in sheets_info]
    if not all_sheets:
        return None, []
    figs_by_sheet, cached_pdf, cached_ranges = extract_clean_xlsx_figures(
        src_xlsx, set(all_sheets), doc_dir
    )
    if not figs_by_sheet:
        return cached_pdf, cached_ranges

    blocks_by_sheet: dict[str, list[dict[str, Any]]] = {}
    for blk in unified.get("blocks") or []:
        hpath = blk.get("heading_path") or []
        sname = hpath[0] if hpath else all_sheets[0]
        blocks_by_sheet.setdefault(sname, []).append(blk)

    for sname, figs in figs_by_sheet.items():
        # Drop duplicate Docling figure blocks on sheets covered by Direct OOXML extractor
        existing = [
            b
            for b in blocks_by_sheet.get(sname, [])
            if not (b.get("type") == "figure" and (b.get("provenance") or {}).get("source_backend") == "xml_docling")
        ]
        existing.extend(figs)
        blocks_by_sheet[sname] = _interleave_sheet_blocks_by_row(sname, existing)

    merged_blocks: list[dict[str, Any]] = []
    order = 0
    ordered_names = list(all_sheets) + [s for s in blocks_by_sheet if s not in all_sheets]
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

    unified["blocks"] = merged_blocks
    return cached_pdf, cached_ranges


def build_mixed_xlsx_preview_pdf(
    clean_xlsx_path: Path,
    dirty_pdf_path: Path,
    preview_pdf_path: Path,
    sheet_order: tuple[str, ...],
    dirty_sheet_ranges: tuple[tuple[str, int, int], ...],
    *,
    cached_clean_pdf: Path | None = None,
    cached_clean_ranges: list[tuple[str, int, int]] | None = None,
) -> tuple[list[tuple[str, int, int]], dict[int, int]]:
    """Assemble `preview.pdf` in original `sheet_order` by copying dirty pages verbatim from `dirty.pdf`
    (preserving 1-to-1 Paddle bbox geometry) and inserting smart-split pages for clean sheets.

    Returns `(final_sheet_ranges, dirty_page_remap)` where `dirty_page_remap[old_dirty_pno] = new_preview_pno`.
    """
    import pymupdf

    dirty_by_sheet = {sname: (p0, p1) for sname, p0, p1 in dirty_sheet_ranges}
    final_ranges: list[tuple[str, int, int]] = []
    dirty_page_remap: dict[int, int] = {}

    with tempfile.TemporaryDirectory(prefix="xlsx_mixed_preview_") as td:
        if cached_clean_pdf is not None and cached_clean_pdf.exists() and cached_clean_ranges:
            clean_pdf_path = cached_clean_pdf
            clean_ranges = cached_clean_ranges
        else:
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


def align_xlsx_preview_pages(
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
                if old_pno not in dirty_page_remap:
                    continue
                new_pno = dirty_page_remap[old_pno]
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
        elif fitz_doc is not None and not doc.get("pages"):
            doc["pages"] = [
                {
                    "page_no": p_idx + 1,
                    "width": round(float(fitz_doc[p_idx].rect.width)),
                    "height": round(float(fitz_doc[p_idx].rect.height)),
                }
                for p_idx in range(len(fitz_doc))
            ]
            doc.setdefault("document", {})["num_pages"] = len(fitz_doc)
            changed = True

        dirty_preview_pages = set(dirty_page_remap.values()) if dirty_page_remap else set()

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

            if blk.get("type") == "comment":
                is_clean_sheet = not any(p in dirty_preview_pages for p in range(p0, p1 + 1))
                if not is_clean_sheet and dirty_page_remap and prov.get("page_no") is not None:
                    old_pno = int(prov["page_no"])
                    if old_pno in dirty_page_remap:
                        new_pno = dirty_page_remap[old_pno]
                        if prov.get("page_no") != new_pno:
                            prov["page_no"] = new_pno
                            changed = True
                        continue

                # Locate exact page + bbox on preview.pdf for clean-sheet comments (and multi-page fallback)
                if fitz_doc is not None:
                    payload = blk.get("payload") or {}
                    anchor = str(payload.get("anchor_text") or "")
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
                    matched_bbox: list[float] | None = None
                    for q in queries:
                        for pno in range(p0, p1 + 1):
                            if 1 <= pno <= len(fitz_doc):
                                try:
                                    hits = fitz_doc[pno - 1].search_for(q)
                                    if hits:
                                        r = hits[0]
                                        matched_page = pno
                                        matched_bbox = [
                                            round(float(r.x0), 2),
                                            round(float(r.y0), 2),
                                            round(float(r.x1), 2),
                                            round(float(r.y1), 2),
                                        ]
                                        break
                                except Exception:
                                    pass
                        if matched_page is not None:
                            break

                    new_pno = matched_page if matched_page is not None else p0
                    if prov.get("page_no") != new_pno:
                        prov["page_no"] = new_pno
                        changed = True
                    if is_clean_sheet and prov.get("bbox") != matched_bbox:
                        prov["bbox"] = matched_bbox
                        changed = True
                else:
                    if prov.get("page_no") != p0:
                        prov["page_no"] = p0
                        changed = True
                    if is_clean_sheet and prov.get("bbox") is not None:
                        prov["bbox"] = None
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


def merge_xlsx_sheets(
    insp: InspectionResult,
    on_progress: ProgressCallback | None = None,
    *,
    do_annotate: bool = True,
) -> tuple[dict[str, Any], int, int, Path | None, list[tuple[str, int, int]]]:
    """Parse clean sheets via Docling + Direct Media/Chart Extractor and dirty sheets via PaddleOCR-VL, then merge."""
    blocks_by_sheet: dict[str, list[dict[str, Any]]] = {}
    doc_dir = insp.output_path.parent
    parse_ms = 0
    unify_ms = 0
    cached_clean_pdf: Path | None = None
    cached_clean_ranges: list[tuple[str, int, int]] = []

    dirty_sheet_set = {sname for sname, _, _ in insp.sheet_page_ranges}
    clean_sheet_set = {s for s in insp.sheet_order if s not in dirty_sheet_set}

    if insp.target_format == "xlsx" and clean_sheet_set:
        _emit(on_progress, "core", "parse", f"Parsing {len(clean_sheet_set)} clean XLSX sheet(s) via Native XML Parser...")
        t_p = time.perf_counter()
        u_clean, _, _ = parse_xlsx_native(
            insp.source_path,
            sheet_names=clean_sheet_set,
            source_file=insp.source_path.name,
            red_flags=insp.red_flags,
        )
        parse_ms += _ms(t_p)
        t_u = time.perf_counter()
        for blk in u_clean.get("blocks") or []:
            hpath = blk.get("heading_path") or []
            sname = hpath[0] if hpath else (insp.sheet_order[0] if insp.sheet_order else "Sheet1")
            blocks_by_sheet.setdefault(sname, []).append(blk)

        # Direct OOXML extraction of embedded images & cropped Excel charts on clean/oversized sheets (0% Paddle)
        figs_by_sheet, cached_clean_pdf, cached_clean_ranges = extract_clean_xlsx_figures(
            insp.source_path,
            clean_sheet_set,
            doc_dir,
            clean_xlsx_path=insp.output_path if insp.output_path.exists() else None,
        )
        for sname, figs in figs_by_sheet.items():
            existing = list(blocks_by_sheet.get(sname, []))
            existing.extend(figs)
            blocks_by_sheet[sname] = _interleave_sheet_blocks_by_row(sname, existing)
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

    backend_label = "xml_xlsx_native+pdf_paddle" if dirty_pages else "xml_xlsx_native"
    _emit(on_progress, "core", "unify", f"Merged {len(merged_blocks)} blocks across {len(ordered_names)} sheet(s)")
    unified = {
        "schema_version": SCHEMA_VERSION,
        "document": {
            "doc_id": insp.source_path.stem,
            "source_file": insp.source_path.name,
            "source_format": "xlsx",
            "parser_backend": backend_label,
            "sheet_name": None,
            "num_pages": len(dirty_pages) if dirty_pages else None,
            "languages": [],
            "red_flags": list(insp.red_flags),
        },
        "pages": dirty_pages,
        "blocks": merged_blocks,
    }
    return unified, parse_ms, unify_ms, cached_clean_pdf, cached_clean_ranges


def parse_xlsx(
    insp: InspectionResult,
    *,
    do_annotate: bool = True,
    on_progress: ProgressCallback | None = None,
) -> CoreParseResult:
    """Parse an inspected `.xlsx` workbook (mixed clean/dirty or all-clean Native XML + direct media/chart)."""
    if insp.sheet_order:
        unified, parse_ms, unify_ms, cached_clean_pdf, cached_clean_ranges = merge_xlsx_sheets(
            insp, on_progress=on_progress, do_annotate=do_annotate
        )
        return CoreParseResult(
            unified=unified,
            parse_ms=parse_ms,
            unify_ms=unify_ms,
            cached_clean_pdf=cached_clean_pdf,
            cached_clean_ranges=cached_clean_ranges,
        )

    _emit(on_progress, "core", "parse", "Parsing clean XLSX workbook via Native XML Parser...")
    t_p = time.perf_counter()
    unified, _, _ = parse_xlsx_native(
        insp.source_path,
        source_file=insp.source_path.name,
        red_flags=insp.red_flags,
    )
    parse_ms = _ms(t_p)

    t0 = time.perf_counter()
    cached_clean_pdf, cached_clean_ranges = attach_clean_xlsx_figures_to_doc(
        unified, insp.source_path, insp.output_path.parent
    )
    unify_ms = _ms(t0)
    _emit(
        on_progress,
        "core",
        "unify",
        f"Unified {len(unified.get('blocks') or [])} blocks via Native XML Parser",
    )
    return CoreParseResult(
        unified=unified,
        parse_ms=parse_ms,
        unify_ms=unify_ms,
        cached_clean_pdf=cached_clean_pdf,
        cached_clean_ranges=cached_clean_ranges,
    )


def ensure_xlsx_preview_pdf(
    insp: InspectionResult,
    unified_json_path: Path,
    preview_pdf_path: Path,
    core_res: CoreParseResult,
) -> None:
    """Assemble and align `preview.pdf` for `.xlsx` (mixed dirty/clean or all-clean)."""
    doc_dir = insp.output_path.parent
    stem = insp.source_path.stem
    dirty_pdf_path = doc_dir / f"{stem}_dirty.pdf"
    clean_xlsx_path = doc_dir / f"{stem}_clean.xlsx"

    if dirty_pdf_path.exists() and not clean_xlsx_path.exists():
        shutil.copyfile(dirty_pdf_path, preview_pdf_path)
    elif dirty_pdf_path.exists() and clean_xlsx_path.exists() and insp.sheet_order:
        sheet_ranges, dirty_remap = build_mixed_xlsx_preview_pdf(
            clean_xlsx_path,
            dirty_pdf_path,
            preview_pdf_path,
            insp.sheet_order,
            insp.sheet_page_ranges,
            cached_clean_pdf=core_res.cached_clean_pdf,
            cached_clean_ranges=core_res.cached_clean_ranges,
        )
        align_xlsx_preview_pages(
            unified_json_path,
            preview_pdf_path,
            sheet_ranges,
            dirty_page_remap=dirty_remap,
        )
    elif core_res.cached_clean_pdf is not None and core_res.cached_clean_pdf.exists() and core_res.cached_clean_ranges:
        shutil.copyfile(core_res.cached_clean_pdf, preview_pdf_path)
        align_xlsx_preview_pages(unified_json_path, preview_pdf_path, core_res.cached_clean_ranges)
    else:
        _, sheet_ranges = convert_xlsx_to_smart_pdf_with_ranges(insp.source_path, preview_pdf_path)
        align_xlsx_preview_pages(unified_json_path, preview_pdf_path, sheet_ranges)

    if core_res.cached_clean_pdf is not None:
        core_res.cached_clean_pdf.unlink(missing_ok=True)
