"""Office red-flag inspection & routing to `outputs/<doc_stem>/`.

Step 2 of `backend.parsing.pre_processing`:
  - Receives a canonical file (`.pdf`, `.docx`, `.xlsx`, `.pptx`, `.md`, `.html`) from `normalize.py`.
  - Creates `outputs/<input_stem>/`.
  - Scans `.docx` / `.pptx` for red flags (oMath, OLE, SmartArt, charts, shapes/connectors):
    clean files are copied to `outputs/<stem>/`; red-flagged files are converted to `.pdf` via Office COM.
  - Scans `.xlsx` per sheet for drawings, images, charts, SmartArt, or OLE embeddings:
    dirty sheets are converted to `<stem>_dirty.pdf` via LibreOffice + smart PDF splitting;
    clean sheets remain in `<stem>_clean.xlsx`.
  - `.pdf`, `.md`, `.html` are copied directly to `outputs/<stem>/`.
"""

from __future__ import annotations

import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path

from backend.parsing.pre_processing.inspect.pdf_split import append_sheet_pages_with_smart_split_info
from backend.parsing.pre_processing.inspect.pptx_layout import convert_pptx_with_offslide_expansion
from backend.parsing.pre_processing.inspect.xlsx_layout import (
    isolate_xlsx_sheet_preserving_drawings,
    prepare_tall_paper_xlsx,
)
from backend.parsing.post_processing.annotate.xlsx.location import (
    SheetPageGrid,
    extract_tall_page_axes,
    prepare_probe_tall_xlsx,
    slice_sheet_axes,
)
from backend.parsing.pre_processing.normalize import (
    CANONICAL_EXTS,
    CanonicalFormat,
    convert_with_libreoffice,
    get_target_format,
)
from backend.parsing.pre_processing.office_com import convert_with_office_com


@dataclass(frozen=True)
class InspectionResult:
    source_path: Path
    output_path: Path
    target_format: CanonicalFormat
    converted: bool
    method: str
    red_flags: tuple[str, ...] = ()
    extra_outputs: tuple[Path, ...] = ()
    sheet_order: tuple[str, ...] = ()
    sheet_page_ranges: tuple[tuple[str, int, int], ...] = ()
    sheet_page_grids: tuple[SheetPageGrid, ...] = ()


def prepare_doc_output_dir(input_path: str | Path, outputs_root: str | Path = "outputs") -> Path:
    """Create and return `<outputs_root>/<input_stem>/` for storing all outputs of a document."""
    src = Path(input_path)
    safe_stem = re.sub(r'[<>:"/\\|?*]+', "_", src.stem).strip() or "document"
    doc_dir = Path(outputs_root).resolve() / safe_stem
    doc_dir.mkdir(parents=True, exist_ok=True)
    return doc_dir


_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _w_int_attr(parent: ET.Element | None, child_tag: str, default: int) -> int:
    if parent is None:
        return default
    node = parent.find(f"{_W_NS}{child_tag}")
    if node is None:
        return default
    try:
        return int(node.attrib.get(f"{_W_NS}val", str(default)))
    except ValueError:
        return default


def _has_broken_docx_table(xml_bytes: bytes) -> bool:
    """Return True if any `<w:tbl>` has mismatched column grids or orphaned `<w:vMerge>` continuations."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return False

    for tbl in root.iter(f"{_W_NS}tbl"):
        grid = tbl.find(f"{_W_NS}tblGrid")
        columns = len(grid.findall(f"{_W_NS}gridCol")) if grid is not None else 0
        prev_merges: set[tuple[int, int]] = set()
        for tr in tbl.findall(f"{_W_NS}tr"):
            tr_pr = tr.find(f"{_W_NS}trPr")
            col = _w_int_attr(tr_pr, "gridBefore", 0)
            merged: set[tuple[int, int]] = set()
            for tc in tr.findall(f"{_W_NS}tc"):
                tc_pr = tc.find(f"{_W_NS}tcPr")
                span = _w_int_attr(tc_pr, "gridSpan", 1)
                if span < 1:
                    return True
                vmerge = tc_pr.find(f"{_W_NS}vMerge") if tc_pr is not None else None
                if vmerge is not None:
                    seg = (col, span)
                    if vmerge.attrib.get(f"{_W_NS}val") != "restart" and seg not in prev_merges:
                        return True
                    merged.add(seg)
                col += span
            col += _w_int_attr(tr_pr, "gridAfter", 0)
            if columns and col != columns:
                return True
            columns = col
            prev_merges = merged
    return False


def inspect_office_red_flags(path: str | Path) -> tuple[str, ...]:
    """Fast ZIP/XML scan (~2-5ms) for DOCX/PPTX elements that Docling XML may drop or distort."""
    src = Path(path)
    ext = src.suffix.lower()
    if ext not in (".docx", ".pptx"):
        return ()

    flags: list[str] = []
    try:
        with zipfile.ZipFile(src, "r") as zf:
            names = zf.namelist()
            if any("/diagrams/" in n for n in names):
                flags.append("smartart")
            if any("/charts/" in n for n in names):
                flags.append("chart")
            if any("/ink/" in n for n in names):
                flags.append("ink")

            if ext == ".docx":
                xml_targets = [n for n in names if n.startswith("word/") and n.endswith(".xml")]
            else:
                xml_targets = [n for n in names if n.startswith("ppt/slides/slide") and n.endswith(".xml")]

            has_omath = has_ole = has_shapes = has_connectors = has_ink = has_broken_table = False
            for name in xml_targets:
                data = zf.read(name)
                if b"m:oMath" in data or b"a14:m" in data:
                    has_omath = True
                if b"oleObject" in data:
                    has_ole = True
                if ext == ".docx" and (b"wps:wsp" in data or b"v:shape" in data):
                    has_shapes = True
                if ext == ".docx" and name == "word/document.xml" and b"<w:tbl" in data and _has_broken_docx_table(data):
                    has_broken_table = True
                if ext == ".pptx" and b"p:cxnSp" in data:
                    has_connectors = True
                if b"inkml" in data or b"w:ink" in data:
                    has_ink = True

            if has_omath:
                flags.append("omath")
            if has_ole:
                flags.append("ole_object")
            if has_shapes:
                flags.append("shapes")
            if has_broken_table:
                flags.append("broken_table")
            if has_connectors:
                flags.append("connectors_diagram")
            if has_ink and "ink" not in flags:
                flags.append("ink")
    except zipfile.BadZipFile:
        flags.append("corrupt_ooxml")

    return tuple(flags)


def _read_xlsx_sheets_stdlib(src: Path) -> list[tuple[str, str, str]]:
    """Return `[(sheet_name, sheet_xml_path, state), ...]` via stdlib `zipfile` + `ElementTree` (never chokes on strict XML)."""
    import posixpath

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
    """Inspect each sheet of an .xlsx file for drawings, images, charts, SmartArt, or OLE embeddings via stdlib OOXML."""
    import posixpath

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
                    sheet_flags[name].append("chart")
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
                        # Inspect drawing rels to distinguish media/chart/smartart inside drawings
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


def _split_and_convert_xlsx(
    src: Path,
    out_dir: Path,
    sheet_flags: dict[str, tuple[str, ...]],
    *,
    soffice_path: str | None = None,
    timeout: int = 120,
) -> InspectionResult:
    """Convert all red-flagged sheets into a single PDF (`<stem>_dirty.pdf`) and keep clean sheets in `.xlsx`."""
    import openpyxl
    import pymupdf

    sheets_info = _read_xlsx_sheets_stdlib(src)
    all_sheets = [s[0] for s in sheets_info]
    dirty_sheets = [s for s in all_sheets if s in sheet_flags]
    clean_sheets = [s for s in all_sheets if s not in sheet_flags]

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
            for sname in dirty_sheets:
                safe_sheet = re.sub(r'[<>:"/\\|?*\s]+', "_", sname).strip("_") or "sheet"
                tmp_xlsx = tmp_root / f"{src.stem}__{safe_sheet}.xlsx"
                isolate_xlsx_sheet_preserving_drawings(src, tmp_xlsx, sname)

                tmp_pdf = tmp_root / f"{src.stem}__{safe_sheet}.pdf"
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

                # Run 2-axis hyperlink probe on the isolated sheet so fallback sheets still get SheetLocation
                if sheet_chunks:
                    try:
                        probe_sheet_xlsx = tmp_root / f"{src.stem}__{safe_sheet}__probe.xlsx"
                        probe_sheet_pdf = tmp_root / f"{src.stem}__{safe_sheet}__probe.pdf"
                        prepare_probe_tall_xlsx(tmp_xlsx, probe_sheet_xlsx)
                        convert_with_libreoffice(
                            probe_sheet_xlsx,
                            probe_sheet_pdf,
                            "pdf",
                            soffice_path=soffice_path,
                            timeout=timeout,
                        )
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

    all_flags = tuple(dict.fromkeys(f for flist in sheet_flags.values() for f in flist))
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


def inspect(
    input_path: str | Path,
    outputs_root: str | Path = "outputs",
    *,
    soffice_path: str | None = None,
    timeout: int = 120,
) -> InspectionResult:
    """Inspect a canonical file for red flags and write final artifacts into `outputs/<stem>/`."""
    src = Path(input_path).resolve()
    if not src.exists():
        raise FileNotFoundError(f"Canonical file not found: {src}")

    ext = src.suffix.lower()
    if ext not in CANONICAL_EXTS:
        raise ValueError(f"Expected canonical format {sorted(CANONICAL_EXTS)}, got {ext!r}. Run normalize first.")

    target_fmt = get_target_format(src)
    out_dir = prepare_doc_output_dir(src, outputs_root)

    if ext in (".docx", ".pptx"):
        flags = inspect_office_red_flags(src)
        if flags:
            dst = out_dir / f"{src.stem}.pdf"
            if ext == ".pptx":
                convert_pptx_with_offslide_expansion(
                    src,
                    dst,
                    lambda s, d: convert_with_office_com(s, d, "pdf", timeout=timeout),
                )
            else:
                convert_with_office_com(src, dst, "pdf", timeout=timeout)
            return InspectionResult(src, dst, "pdf", converted=True, method="office_com", red_flags=flags)

    if ext == ".xlsx":
        xlsx_flags = inspect_xlsx_sheet_red_flags(src)
        if xlsx_flags:
            return _split_and_convert_xlsx(
                src, out_dir, xlsx_flags, soffice_path=soffice_path, timeout=timeout
            )

    dst = out_dir / src.name
    if dst.resolve() != src:
        shutil.copyfile(src, dst)
    return InspectionResult(src, dst, target_fmt, converted=False, method="passthrough")
