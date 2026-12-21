"""XLSX sheet inspection, oversized detection, and split/PDF conversion helpers.

Extracted from `backend.parsing.pre_processing.inspect.run` to keep the top-level
inspector focused on multi-format orchestration.
"""

from __future__ import annotations

import os
import posixpath
import re
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from backend.parsing.post_processing.annotate.xlsx.location import (
    SheetPageGrid,
    extract_tall_page_axes,
    parse_a1_ref,
    prepare_probe_tall_xlsx,
    slice_sheet_axes,
)
from backend.parsing.pre_processing.inspect.pdf_split import append_sheet_pages_with_smart_split_info
from backend.parsing.pre_processing.inspect.xlsx_layout import (
    isolate_xlsx_sheet_preserving_drawings,
    prepare_tall_paper_xlsx,
)
from backend.parsing.pre_processing.normalize import (
    convert_batch_with_libreoffice,
    convert_with_libreoffice,
)

if TYPE_CHECKING:
    from backend.parsing.pre_processing.inspect.run import InspectionResult


def _read_xlsx_sheets_stdlib(src: Path) -> list[tuple[str, str, str]]:
    """Return `[(sheet_name, sheet_xml_path, state), ...]` via stdlib `zipfile` + `ElementTree` (never chokes on strict XML)."""
    ss_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    pkg_rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"

    out: list[tuple[str, str, str]] = []
    with zipfile.ZipFile(src, "r") as zf:
        names = set(zf.namelist())
        if "xl/workbook.xml" not in names:
            return out
        rid_to_path: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            for rel in rels_root.findall(f"{{{pkg_rel_ns}}}Relationship"):
                rid = rel.attrib.get("Id") or ""
                tgt = (rel.attrib.get("Target") or "").strip()
                if not rid or not tgt:
                    continue
                if tgt.startswith("/"):
                    full = tgt.lstrip("/")
                else:
                    full = posixpath.normpath(posixpath.join("xl", tgt)).lstrip("/")
                rid_to_path[rid] = full
        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        for sh in wb_root.findall(f".//{{{ss_ns}}}sheet"):
            sname = sh.attrib.get("name") or ""
            rid = sh.attrib.get(f"{{{rel_ns}}}id") or ""
            state = sh.attrib.get("state") or "visible"
            spath = rid_to_path.get(rid, "")
            if sname:
                out.append((sname, spath, state))
    return out


def inspect_xlsx_sheet_red_flags(path: str | Path) -> dict[str, tuple[str, ...]]:
    """Inspect each sheet of an .xlsx file for drawings, media, charts, SmartArt, OLE, or ink via stdlib OOXML.

    All flagged sheets route to `dirty` (PaddleOCR-VL), except `oversized` data tables which stay in `clean`
    (Docling + Direct OOXML Media/Chart Extractor, 0% Paddle).
    """
    src = Path(path)
    if src.suffix.lower() != ".xlsx":
        return {}

    try:
        sheets = _read_xlsx_sheets_stdlib(src)
    except (zipfile.BadZipFile, ET.ParseError):
        return {"Sheet1": ("corrupt_ooxml",)}

    sheet_names = [s[0] for s in sheets]
    sheet_flags: dict[str, list[str]] = {name: [] for name in sheet_names}

    try:
        with zipfile.ZipFile(src, "r") as zf:
            names = set(zf.namelist())
            for name, spath, _ in sheets:
                if not spath:
                    continue
                if "chartsheets/" in spath:
                    sheet_flags[name].append("chartsheet")
                    continue
                rels_path = posixpath.join(posixpath.dirname(spath), "_rels", f"{posixpath.basename(spath)}.rels")
                if rels_path not in names:
                    continue
                rels_data = zf.read(rels_path)
                try:
                    rels_root = ET.fromstring(rels_data)
                except ET.ParseError:
                    continue
                for el in rels_root:
                    if not el.tag.endswith("Relationship"):
                        continue
                    rt = (el.attrib.get("Type") or "").lower()
                    tgt = (el.attrib.get("Target") or "").strip()
                    if rt.endswith("/relationships/drawing"):
                        if "drawings" not in sheet_flags[name]:
                            sheet_flags[name].append("drawings")
                        draw_path = (
                            tgt.lstrip("/")
                            if tgt.startswith("/")
                            else posixpath.normpath(posixpath.join(posixpath.dirname(spath), tgt)).lstrip("/")
                        )
                        draw_rels = posixpath.join(
                            posixpath.dirname(draw_path), "_rels", f"{posixpath.basename(draw_path)}.rels"
                        )
                        if draw_rels in names:
                            dr_data = zf.read(draw_rels)
                            if b"/image" in dr_data and "media" not in sheet_flags[name]:
                                sheet_flags[name].append("media")
                            if b"/chart" in dr_data and "chart" not in sheet_flags[name]:
                                sheet_flags[name].append("chart")
                            if b"diagram" in dr_data and "smartart" not in sheet_flags[name]:
                                sheet_flags[name].append("smartart")
                    if "diagram" in rt and "smartart" not in sheet_flags[name]:
                        sheet_flags[name].append("smartart")
                    if ("oleobject" in rt or "package" in rt or "embeddings" in tgt.lower()) and "ole_object" not in sheet_flags[name]:
                        sheet_flags[name].append("ole_object")
                    if ("/ink" in rt or "inkml" in rt) and "ink" not in sheet_flags[name]:
                        sheet_flags[name].append("ink")
            if any("/ink/" in n for n in names):
                for name in sheet_names:
                    if "ink" not in sheet_flags[name] and "drawings" in sheet_flags[name]:
                        sheet_flags[name].append("ink")
    except zipfile.BadZipFile:
        for name in sheet_names:
            sheet_flags[name].append("corrupt_ooxml")

    return {name: tuple(flags) for name, flags in sheet_flags.items() if flags}


def _find_oversized_xlsx_sheets(
    src: Path,
    sheets_info: list[tuple[str, str, str]],
    sheet_flags: dict[str, tuple[str, ...]],
) -> set[str]:
    """Return flagged sheet names that are oversized data tables and must stay in `clean` (Docling + Direct Extractor)."""
    min_cols = max(1, int(os.getenv("XLSX_OVERSIZED_MIN_COLS", "18") or "18"))
    min_width = max(50, int(os.getenv("XLSX_OVERSIZED_MIN_WIDTH", "340") or "340"))
    min_rows = max(20, int(os.getenv("XLSX_OVERSIZED_MIN_ROWS", "200") or "200"))

    ss_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    xdr_ns = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
    pkg_ns = "http://schemas.openxmlformats.org/package/2006/relationships"

    oversized: set[str] = set()
    try:
        with zipfile.ZipFile(src, "r") as zf:
            names = set(zf.namelist())
            for sname, spath, _ in sheets_info:
                if sname not in sheet_flags or not spath or spath not in names or "chartsheets/" in spath:
                    continue
                try:
                    ws_root = ET.fromstring(zf.read(spath))
                except ET.ParseError:
                    continue

                cols_used: set[int] = set()
                rows_used: set[int] = set()
                n_cells = 0
                for c in ws_root.iter(f"{{{ss_ns}}}c"):
                    if (
                        c.find(f"{{{ss_ns}}}v") is None
                        and c.find(f"{{{ss_ns}}}is") is None
                        and c.find(f"{{{ss_ns}}}f") is None
                    ):
                        continue
                    ref = parse_a1_ref(c.attrib.get("r", ""))
                    if ref is not None:
                        cols_used.add(ref[0])
                        rows_used.add(ref[1])
                        n_cells += 1
                if not cols_used or not rows_used:
                    continue

                # Guard against Japanese Houganshi grid forms (high merge ratio)
                merges = ws_root.findall(f".//{{{ss_ns}}}mergeCell")
                merge_pct = 100.0 * len(merges) / max(1, n_cells)
                if merge_pct >= 30.0:
                    continue

                max_c = max(cols_used)
                col_w: dict[int, float] = {}
                for col_el in ws_root.findall(f".//{{{ss_ns}}}col"):
                    cmin = int(col_el.attrib.get("min", "0") or "0")
                    cmax = int(col_el.attrib.get("max", "0") or "0")
                    w = float(col_el.attrib.get("width", "8.43") or "8.43")
                    for ci in range(cmin, min(cmax, max_c) + 1):
                        col_w[ci] = w
                eff_w = sum(col_w.get(ci, 8.43) for ci in range(min(cols_used), max_c + 1))

                # Collect 1-based drawing row coverage from DrawingML anchors
                drw_rows: set[int] = set()
                rels_p = spath.rsplit("/", 1)[0] + "/_rels/" + spath.rsplit("/", 1)[1] + ".rels"
                if rels_p in names:
                    try:
                        rels_root = ET.fromstring(zf.read(rels_p))
                        for rel in rels_root.findall(f"{{{pkg_ns}}}Relationship"):
                            if not (rel.attrib.get("Type") or "").lower().endswith("/relationships/drawing"):
                                continue
                            tgt = (rel.attrib.get("Target") or "").lstrip("/")
                            dp = (
                                "xl/" + tgt[3:]
                                if tgt.startswith("../")
                                else (tgt if tgt.startswith("xl/") else f"xl/worksheets/{tgt}")
                            )
                            if dp not in names:
                                continue
                            droot = ET.fromstring(zf.read(dp))
                            for anc in droot.findall(f"{{{xdr_ns}}}twoCellAnchor"):
                                fr, to = anc.find(f"{{{xdr_ns}}}from"), anc.find(f"{{{xdr_ns}}}to")
                                if fr is not None and to is not None:
                                    r0 = int(fr.findtext(f"{{{xdr_ns}}}row") or "0") + 1
                                    r1 = int(to.findtext(f"{{{xdr_ns}}}row") or "0") + 1
                                    lo, hi = min(r0, r1), max(r0, r1)
                                    drw_rows.update(range(lo, hi + 1))
                            for anc in droot.findall(f"{{{xdr_ns}}}oneCellAnchor"):
                                fr = anc.find(f"{{{xdr_ns}}}from")
                                if fr is not None:
                                    r0 = int(fr.findtext(f"{{{xdr_ns}}}row") or "0") + 1
                                    drw_rows.update(range(r0, r0 + 21))
                    except ET.ParseError:
                        pass

                row_span = max(rows_used) - min(rows_used) + 1
                drw_pct = 100.0 * len(drw_rows) / max(1, row_span)

                too_wide = len(cols_used) >= min_cols and eff_w >= min_width
                too_tall = row_span >= min_rows and drw_pct < 50.0
                if too_wide or too_tall:
                    oversized.add(sname)
    except zipfile.BadZipFile:
        return set()

    return oversized


def split_and_convert_xlsx(
    src: Path,
    out_dir: Path,
    sheet_flags: dict[str, tuple[str, ...]],
    *,
    soffice_path: str | None = None,
    timeout: int = 120,
) -> InspectionResult:
    """Route each XLSX sheet to `clean` (Docling + Direct Media/Chart) or `dirty` (LibreOffice + PaddleOCR-VL)."""
    import openpyxl
    import pymupdf

    from backend.parsing.pre_processing.inspect.run import InspectionResult

    sheets_info = _read_xlsx_sheets_stdlib(src)
    all_sheets = [s[0] for s in sheets_info]
    oversized_sheets = _find_oversized_xlsx_sheets(src, sheets_info, sheet_flags)
    dirty_sheets = [s for s in all_sheets if s in sheet_flags and s not in oversized_sheets]
    clean_sheets = [s for s in all_sheets if s not in dirty_sheets]

    # Pre-check if openpyxl can build `_clean.xlsx`; if it chokes on strict XML, route all sheets via PDF
    clean_dst: Path | None = None
    if clean_sheets:
        try:
            wb_clean = openpyxl.load_workbook(src)
            for dirty in dirty_sheets:
                if dirty in wb_clean.sheetnames:
                    del wb_clean[dirty]
            for ws in wb_clean.worksheets:
                ws.sheet_state = "visible"
            clean_dst = out_dir / f"{src.stem}_clean.xlsx"
            clean_dst.parent.mkdir(parents=True, exist_ok=True)
            wb_clean.save(clean_dst)
            wb_clean.close()
        except Exception:
            clean_dst = None
            dirty_sheets = list(all_sheets)
            clean_sheets = []

    if not dirty_sheets and clean_dst is not None and clean_dst.exists():
        return InspectionResult(
            src,
            clean_dst,
            "xlsx",
            converted=True,
            method="openpyxl",
            red_flags=(),
            extra_outputs=(),
            sheet_order=tuple(all_sheets),
            sheet_page_ranges=(),
            sheet_page_grids=(),
        )

    merged_pdf = out_dir / f"{src.stem}_dirty.pdf"
    merged_pdf.parent.mkdir(parents=True, exist_ok=True)
    sheet_page_ranges: list[tuple[str, int, int]] = []
    sheet_page_grids: list[SheetPageGrid] = []

    with tempfile.TemporaryDirectory(prefix="xlsx_split_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        used_tall_single_pass = False
        tall_xlsx = tmp_root / f"{src.stem}__tall.xlsx"
        combined_pdf = tmp_root / f"{src.stem}__tall.pdf"
        out_doc = pymupdf.open()
        dirty_slice_meta: list[tuple[str, int, int, float, list[tuple[float, float]]]] = []
        try:
            prepare_tall_paper_xlsx(src, tall_xlsx)
            convert_with_libreoffice(
                tall_xlsx,
                combined_pdf,
                "pdf",
                soffice_path=soffice_path,
                timeout=timeout,
            )
            src_doc = pymupdf.open(combined_pdf)
            try:
                if len(src_doc) == len(all_sheets):
                    sheet_to_idx = {name: i for i, name in enumerate(all_sheets)}
                    for sname in dirty_sheets:
                        p0, p1, content_w, slices = append_sheet_pages_with_smart_split_info(
                            src_doc, sheet_to_idx[sname], out_doc
                        )
                        sheet_page_ranges.append((sname, p0, p1))
                        dirty_slice_meta.append((sname, sheet_to_idx[sname], p0, content_w, slices))
                    used_tall_single_pass = True
            finally:
                src_doc.close()
        except Exception:
            used_tall_single_pass = False

        if used_tall_single_pass and dirty_slice_meta:
            try:
                probe_xlsx = tmp_root / f"{src.stem}__probe.xlsx"
                probe_pdf = tmp_root / f"{src.stem}__probe.pdf"
                prepare_probe_tall_xlsx(tall_xlsx, probe_xlsx)
                convert_with_libreoffice(
                    probe_xlsx,
                    probe_pdf,
                    "pdf",
                    soffice_path=soffice_path,
                    timeout=timeout,
                )
                probe_doc = pymupdf.open(probe_pdf)
                try:
                    if len(probe_doc) == len(all_sheets):
                        for sname, s_idx, p0, content_w, slices in dirty_slice_meta:
                            col_x, row_y = extract_tall_page_axes(probe_doc[s_idx])
                            if col_x and row_y:
                                sheet_page_grids.extend(
                                    slice_sheet_axes(sname, col_x, row_y, slices, start_page=p0, content_w=content_w)
                                )
                finally:
                    probe_doc.close()
            except Exception:
                sheet_page_grids.clear()

        if not used_tall_single_pass:
            out_doc.close()
            out_doc = pymupdf.open()
            sheet_page_ranges.clear()
            sheet_page_grids.clear()

            # Build all isolated sheet + probe workbooks upfront, then convert them in ONE LibreOffice batch boot
            prepared_sheets: list[tuple[str, Path, Path | None]] = []
            batch_inputs: list[Path] = []
            for idx_s, sname in enumerate(dirty_sheets):
                safe_sheet = re.sub(r'[<>:"/\\|?*\s]+', "_", sname).strip("_") or "sheet"
                tmp_xlsx = tmp_root / f"{src.stem}__{idx_s:02d}_{safe_sheet}.xlsx"
                isolate_xlsx_sheet_preserving_drawings(src, tmp_xlsx, sname)
                batch_inputs.append(tmp_xlsx)

                probe_sheet_xlsx: Path | None = None
                try:
                    cand_probe = tmp_root / f"{src.stem}__{idx_s:02d}_{safe_sheet}__probe.xlsx"
                    prepare_probe_tall_xlsx(tmp_xlsx, cand_probe)
                    probe_sheet_xlsx = cand_probe
                    batch_inputs.append(cand_probe)
                except Exception:
                    probe_sheet_xlsx = None
                prepared_sheets.append((sname, tmp_xlsx, probe_sheet_xlsx))

            pdf_map = convert_batch_with_libreoffice(
                batch_inputs,
                tmp_root,
                "pdf",
                soffice_path=soffice_path,
                timeout=max(timeout, 240),
            )

            for sname, tmp_xlsx, probe_sheet_xlsx in prepared_sheets:
                tmp_pdf = pdf_map.get(tmp_xlsx)
                if tmp_pdf is None or not tmp_pdf.exists():
                    tmp_pdf = tmp_xlsx.with_suffix(".pdf")
                    convert_with_libreoffice(tmp_xlsx, tmp_pdf, "pdf", soffice_path=soffice_path, timeout=timeout)

                sdoc = pymupdf.open(tmp_pdf)
                sheet_chunks: list[tuple[int, int, float, list[tuple[float, float]]]] = []
                try:
                    start_p = len(out_doc) + 1
                    n_src_pages = len(sdoc)
                    for pi in range(n_src_pages):
                        p0, _p1, content_w, slices = append_sheet_pages_with_smart_split_info(
                            sdoc, pi, out_doc
                        )
                        sheet_chunks.append((pi, p0, content_w, slices))
                    if len(out_doc) >= start_p:
                        sheet_page_ranges.append((sname, start_p, len(out_doc)))
                finally:
                    sdoc.close()

                # Extract 2-axis hyperlink probe grids from the batch-converted probe PDF
                probe_sheet_pdf = pdf_map.get(probe_sheet_xlsx) if probe_sheet_xlsx is not None else None
                if sheet_chunks and probe_sheet_pdf is not None and probe_sheet_pdf.exists():
                    try:
                        pdoc = pymupdf.open(probe_sheet_pdf)
                        try:
                            if len(pdoc) == n_src_pages:
                                first_col_x: dict[int, tuple[float, float]] = {}
                                for pi, p0, content_w, slices in sheet_chunks:
                                    col_x, row_y = extract_tall_page_axes(pdoc[pi])
                                    if col_x and not first_col_x:
                                        first_col_x = col_x
                                    eff_col_x = col_x or first_col_x
                                    if eff_col_x and row_y:
                                        sheet_page_grids.extend(
                                            slice_sheet_axes(
                                                sname,
                                                eff_col_x,
                                                row_y,
                                                slices,
                                                start_page=p0,
                                                content_w=content_w,
                                            )
                                        )
                        finally:
                            pdoc.close()
                    except Exception:
                        pass

        try:
            if len(out_doc) > 0:
                out_doc.save(merged_pdf, garbage=3, deflate=True)
        finally:
            out_doc.close()

    dirty_set = set(dirty_sheets)
    all_flags = tuple(dict.fromkeys(f for s, flist in sheet_flags.items() if s in dirty_set for f in flist))
    if clean_sheets and clean_dst is not None and clean_dst.exists():
        return InspectionResult(
            src,
            clean_dst,
            "xlsx",
            converted=True,
            method="openpyxl+libreoffice",
            red_flags=all_flags,
            extra_outputs=(merged_pdf,) if merged_pdf.exists() else (),
            sheet_order=tuple(all_sheets),
            sheet_page_ranges=tuple(sheet_page_ranges),
            sheet_page_grids=tuple(sheet_page_grids),
        )

    return InspectionResult(
        src,
        merged_pdf,
        "pdf",
        converted=True,
        method="libreoffice",
        red_flags=all_flags,
        extra_outputs=(),
        sheet_order=tuple(all_sheets),
        sheet_page_ranges=tuple(sheet_page_ranges),
        sheet_page_grids=tuple(sheet_page_grids),
    )
