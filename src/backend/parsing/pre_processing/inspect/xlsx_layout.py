"""OOXML `.xlsx` layout preparation before LibreOffice PDF export (stdlib `zipfile` + `ElementTree`).

Handles:
  - Compressing large interior blank column/row gaps via `hidden="1"` (preserving values,
    formulas, text overflow, fills/borders, merged cells, and drawings/charts/shapes).
  - Preparing continuous tall paper (`420mm x 3500mm`, `fitToWidth=1`) and normalizing
    `textRotation=255` so LibreOffice exports each sheet cleanly without clipping.
  - Isolating a single sheet while preserving native Excel AutoShapes/drawings (`xl/drawings/*`).
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

_SS_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_XDR_NS = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
_CELL_REF_RE = re.compile(r"^([A-Z]+)(\d+)$")


def _col_letters_to_idx(letters: str) -> int:
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx


def _parse_cell_ref(ref: str) -> tuple[int, int] | None:
    m = _CELL_REF_RE.match(ref.strip().upper())
    if not m:
        return None
    return _col_letters_to_idx(m.group(1)), int(m.group(2))


def _load_shared_strings(zin: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zin.namelist():
        return []
    root = ET.fromstring(zin.read("xl/sharedStrings.xml"))
    out: list[str] = []
    for si in root.findall(f"{{{_SS_NS}}}si"):
        out.append("".join(t.text or "" for t in si.findall(f".//{{{_SS_NS}}}t")))
    return out


def _load_style_flags(zin: zipfile.ZipFile) -> tuple[set[int], set[int]]:
    """Return `(visible_style_xf_ids, wrapped_xf_ids)` parsed from `xl/styles.xml`."""
    if "xl/styles.xml" not in zin.namelist():
        return set(), set()
    root = ET.fromstring(zin.read("xl/styles.xml"))

    visible_fills: set[int] = set()
    fills_el = root.find(f"{{{_SS_NS}}}fills")
    if fills_el is not None:
        for idx, fill in enumerate(fills_el.findall(f"{{{_SS_NS}}}fill")):
            if idx in (0, 1):  # built-in Excel defaults: none & gray125
                continue
            pf = fill.find(f"{{{_SS_NS}}}patternFill")
            if pf is not None:
                ptype = (pf.attrib.get("patternType") or "none").lower()
                if ptype not in ("none", "gray125"):
                    fg = pf.find(f"{{{_SS_NS}}}fgColor")
                    rgb = (fg.attrib.get("rgb") or "").upper() if fg is not None else ""
                    if rgb not in ("FFFFFFFF", "00FFFFFF"):
                        visible_fills.add(idx)
            elif fill.find(f"{{{_SS_NS}}}gradientFill") is not None:
                visible_fills.add(idx)

    visible_borders: set[int] = set()
    borders_el = root.find(f"{{{_SS_NS}}}borders")
    if borders_el is not None:
        for idx, bdr in enumerate(borders_el.findall(f"{{{_SS_NS}}}border")):
            if idx == 0:
                continue
            for side in ("left", "right", "top", "bottom", "diagonal"):
                s_el = bdr.find(f"{{{_SS_NS}}}{side}")
                if s_el is not None and (s_el.attrib.get("style") or "").lower() not in ("", "none"):
                    visible_borders.add(idx)
                    break

    visible_xfs: set[int] = set()
    wrapped_xfs: set[int] = set()
    xfs_el = root.find(f"{{{_SS_NS}}}cellXfs")
    if xfs_el is not None:
        for idx, xf in enumerate(xfs_el.findall(f"{{{_SS_NS}}}xf")):
            fill_id = int(xf.attrib.get("fillId") or "0")
            border_id = int(xf.attrib.get("borderId") or "0")
            if fill_id in visible_fills or border_id in visible_borders:
                visible_xfs.add(idx)
            align = xf.find(f"{{{_SS_NS}}}alignment")
            if align is not None and (
                align.attrib.get("wrapText") == "1" or align.attrib.get("shrinkToFit") == "1"
            ):
                wrapped_xfs.add(idx)
    return visible_xfs, wrapped_xfs


def _drawing_occupied_spans(
    zin: zipfile.ZipFile,
    sheet_path: str,
) -> tuple[set[int], set[int], bool]:
    """Return `(used_cols, used_rows, has_unsafe_anchor)` for drawings attached to `sheet_path`."""
    used_cols: set[int] = set()
    used_rows: set[int] = set()
    sheet_name = Path(sheet_path).name
    rels_path = f"xl/worksheets/_rels/{sheet_name}.rels"
    if rels_path not in zin.namelist():
        return used_cols, used_rows, False

    rels_root = ET.fromstring(zin.read(rels_path))
    for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
        rtype = (rel.attrib.get("Type") or "").lower()
        target = (rel.attrib.get("Target") or "").strip()
        if "legacydrawing" in rtype or "vmldrawing" in rtype or target.lower().endswith(".vml"):
            return used_cols, used_rows, True
        if "drawing" not in rtype or not target:
            continue
        norm = target.lstrip("/")
        if norm.startswith("../"):
            norm = "xl/" + norm[3:]
        elif not norm.startswith("xl/"):
            norm = "xl/worksheets/" + norm
        if norm not in zin.namelist():
            continue
        try:
            d_root = ET.fromstring(zin.read(norm))
        except ET.ParseError:
            return used_cols, used_rows, True
        if d_root.find(f"{{{_XDR_NS}}}absoluteAnchor") is not None:
            return used_cols, used_rows, True

        for anc in d_root.findall(f"{{{_XDR_NS}}}twoCellAnchor"):
            frm = anc.find(f"{{{_XDR_NS}}}from")
            to = anc.find(f"{{{_XDR_NS}}}to")
            if frm is None or to is None:
                continue
            c0 = int(frm.findtext(f"{{{_XDR_NS}}}col") or "0") + 1
            r0 = int(frm.findtext(f"{{{_XDR_NS}}}row") or "0") + 1
            c1 = int(to.findtext(f"{{{_XDR_NS}}}col") or "0") + 1
            r1 = int(to.findtext(f"{{{_XDR_NS}}}row") or "0") + 1
            used_cols.update(range(min(c0, c1), max(c0, c1) + 1))
            used_rows.update(range(min(r0, r1), max(r0, r1) + 1))

        for anc in d_root.findall(f"{{{_XDR_NS}}}oneCellAnchor"):
            frm = anc.find(f"{{{_XDR_NS}}}from")
            ext = anc.find(f"{{{_XDR_NS}}}ext")
            if frm is None:
                continue
            c0 = int(frm.findtext(f"{{{_XDR_NS}}}col") or "0") + 1
            r0 = int(frm.findtext(f"{{{_XDR_NS}}}row") or "0") + 1
            cx = int(ext.attrib.get("cx") or "0") if ext is not None else 0
            cy = int(ext.attrib.get("cy") or "0") if ext is not None else 0
            span_c = max(1, math.ceil(cx / 609600.0)) + 2
            span_r = max(1, math.ceil(cy / 190500.0)) + 2
            used_cols.update(range(c0, c0 + span_c))
            used_rows.update(range(r0, r0 + span_r))

    return used_cols, used_rows, False


def _visual_text_width(text: str) -> int:
    return sum(2 if ord(ch) > 127 else 1 for ch in text)


def _compute_hidden_indices(used: set[int], *, min_gap: int, keep_pad: int) -> set[int]:
    if len(used) < 2:
        return set()
    lo, hi = min(used), max(used)
    hidden: set[int] = set()
    gap_start: int | None = None
    for idx in range(lo, hi + 1):
        if idx not in used:
            if gap_start is None:
                gap_start = idx
        else:
            if gap_start is not None:
                if idx - gap_start >= min_gap:
                    hidden.update(range(gap_start + keep_pad, idx))
                gap_start = None
    return hidden


def _ranges_from_sorted(nums: set[int]) -> list[tuple[int, int]]:
    if not nums:
        return []
    s = sorted(nums)
    out: list[tuple[int, int]] = []
    start = prev = s[0]
    for n in s[1:]:
        if n == prev + 1:
            prev = n
        else:
            out.append((start, prev))
            start = prev = n
    out.append((start, prev))
    return out


def _apply_hidden_cols(ws_root: ET.Element, hidden_cols: set[int]) -> None:
    if not hidden_cols:
        return
    cols_el = ws_root.find(f"{{{_SS_NS}}}cols")
    if cols_el is None:
        cols_el = ET.Element(f"{{{_SS_NS}}}cols")
        insert_at = 0
        for idx, child in enumerate(list(ws_root)):
            local = child.tag.split("}")[-1]
            if local in ("sheetPr", "dimension", "sheetViews", "sheetFormatPr"):
                insert_at = idx + 1
        ws_root.insert(insert_at, cols_el)

    existing: list[tuple[int, int, dict[str, str]]] = []
    for col in list(cols_el.findall(f"{{{_SS_NS}}}col")):
        cmin = int(col.attrib.get("min") or "1")
        cmax = int(col.attrib.get("max") or str(cmin))
        existing.append((cmin, cmax, dict(col.attrib)))
        cols_el.remove(col)

    new_entries: list[tuple[int, int, dict[str, str]]] = []
    covered_hidden: set[int] = set()
    for cmin, cmax, attrs in existing:
        overlap = sorted(c for c in hidden_cols if cmin <= c <= cmax)
        if not overlap:
            new_entries.append((cmin, cmax, attrs))
            continue
        cursor = cmin
        for h0, h1 in _ranges_from_sorted(set(overlap)):
            if cursor < h0:
                vis_attrs = dict(attrs)
                vis_attrs["min"] = str(cursor)
                vis_attrs["max"] = str(h0 - 1)
                new_entries.append((cursor, h0 - 1, vis_attrs))
            hid_attrs = dict(attrs)
            hid_attrs["min"] = str(h0)
            hid_attrs["max"] = str(h1)
            hid_attrs["hidden"] = "1"
            new_entries.append((h0, h1, hid_attrs))
            covered_hidden.update(range(h0, h1 + 1))
            cursor = h1 + 1
        if cursor <= cmax:
            vis_attrs = dict(attrs)
            vis_attrs["min"] = str(cursor)
            vis_attrs["max"] = str(cmax)
            new_entries.append((cursor, cmax, vis_attrs))

    for h0, h1 in _ranges_from_sorted(hidden_cols - covered_hidden):
        new_entries.append((h0, h1, {"min": str(h0), "max": str(h1), "width": "1", "hidden": "1"}))

    new_entries.sort(key=lambda t: (t[0], t[1]))
    for _, _, attrs in new_entries:
        ET.SubElement(cols_el, f"{{{_SS_NS}}}col", attrs)


def _apply_hidden_rows(ws_root: ET.Element, hidden_rows: set[int]) -> None:
    if not hidden_rows:
        return
    sd = ws_root.find(f"{{{_SS_NS}}}sheetData")
    if sd is None:
        return

    existing_rows: dict[int, ET.Element] = {}
    for row in list(sd.findall(f"{{{_SS_NS}}}row")):
        r_str = row.attrib.get("r")
        if r_str and r_str.isdigit():
            existing_rows[int(r_str)] = row

    for r_idx in hidden_rows:
        if r_idx in existing_rows:
            existing_rows[r_idx].attrib["hidden"] = "1"
        else:
            existing_rows[r_idx] = ET.Element(f"{{{_SS_NS}}}row", {"r": str(r_idx), "hidden": "1"})

    for child in list(sd):
        sd.remove(child)
    for r_idx in sorted(existing_rows):
        sd.append(existing_rows[r_idx])


def compact_worksheet_xml(
    ws_root: ET.Element,
    zin: zipfile.ZipFile,
    sheet_path: str,
    *,
    shared_strings: list[str],
    visible_xfs: set[int],
    wrapped_xfs: set[int],
    min_col_gap: int = 3,
    keep_col_pad: int = 1,
    min_row_gap: int = 4,
    keep_row_pad: int = 2,
) -> bool:
    """Hide excess truly-blank interior columns and rows in `ws_root` in-place. Returns True if modified."""
    used_cols, used_rows, unsafe = _drawing_occupied_spans(zin, sheet_path)
    if unsafe:
        return False

    col_widths: dict[int, float] = {}
    cols_el = ws_root.find(f"{{{_SS_NS}}}cols")
    if cols_el is not None:
        for col in cols_el.findall(f"{{{_SS_NS}}}col"):
            cmin = int(col.attrib.get("min") or "1")
            cmax = int(col.attrib.get("max") or str(cmin))
            w_val = float(col.attrib.get("width") or "10")
            style_id = int(col.attrib.get("style") or "0")
            if cmax - cmin <= 500:
                for c in range(cmin, cmax + 1):
                    col_widths[c] = max(4.0, w_val)
                    if style_id in visible_xfs:
                        used_cols.add(c)

    mc_el = ws_root.find(f"{{{_SS_NS}}}mergeCells")
    if mc_el is not None:
        for mc in mc_el.findall(f"{{{_SS_NS}}}mergeCell"):
            ref = (mc.attrib.get("ref") or "").strip()
            if ":" in ref:
                p0, p1 = ref.split(":", 1)
                a, b = _parse_cell_ref(p0), _parse_cell_ref(p1)
                if a and b:
                    used_cols.update(range(min(a[0], b[0]), max(a[0], b[0]) + 1))
                    used_rows.update(range(min(a[1], b[1]), max(a[1], b[1]) + 1))

    sd = ws_root.find(f"{{{_SS_NS}}}sheetData")
    if sd is not None:
        for row in sd.findall(f"{{{_SS_NS}}}row"):
            r_str = row.attrib.get("r")
            r_num = int(r_str) if (r_str and r_str.isdigit()) else 0
            if r_num and row.attrib.get("customFormat") == "1":
                if int(row.attrib.get("s") or "0") in visible_xfs:
                    used_rows.add(r_num)
            for cell in row.findall(f"{{{_SS_NS}}}c"):
                parsed = _parse_cell_ref(cell.attrib.get("r") or "")
                if parsed is None:
                    continue
                c_idx, r_idx = parsed
                xf_id = int(cell.attrib.get("s") or "0")
                ctype = cell.attrib.get("t") or ""
                val_el = cell.find(f"{{{_SS_NS}}}v")
                is_el = cell.find(f"{{{_SS_NS}}}is")
                f_el = cell.find(f"{{{_SS_NS}}}f")

                text_val = ""
                if ctype == "s" and val_el is not None and (val_el.text or "").isdigit():
                    s_i = int(val_el.text or "0")
                    if 0 <= s_i < len(shared_strings):
                        text_val = shared_strings[s_i]
                elif ctype == "inlineStr" and is_el is not None:
                    text_val = "".join(t.text or "" for t in is_el.findall(f".//{{{_SS_NS}}}t"))
                elif val_el is not None and (val_el.text or "").strip():
                    text_val = val_el.text or ""

                if bool(text_val.strip()) or (f_el is not None) or (xf_id in visible_xfs):
                    used_cols.add(c_idx)
                    used_rows.add(r_idx)

                if text_val.strip() and xf_id not in wrapped_xfs:
                    vis_w = _visual_text_width(text_val.strip())
                    cw = col_widths.get(c_idx, 10.0)
                    if vis_w > cw:
                        extra_cols = min(15, math.ceil((vis_w - cw) / 9.0))
                        used_cols.update(range(c_idx + 1, c_idx + extra_cols + 1))

    hidden_cols = _compute_hidden_indices(used_cols, min_gap=min_col_gap, keep_pad=keep_col_pad)
    hidden_rows = _compute_hidden_indices(used_rows, min_gap=min_row_gap, keep_pad=keep_row_pad)
    if not hidden_cols and not hidden_rows:
        return False

    _apply_hidden_cols(ws_root, hidden_cols)
    _apply_hidden_rows(ws_root, hidden_rows)
    return True


def _register_ss_namespaces() -> None:
    ET.register_namespace("", _SS_NS)
    ET.register_namespace("r", _REL_NS)
    ET.register_namespace("mc", "http://schemas.openxmlformats.org/markup-compatibility/2006")
    ET.register_namespace("x14ac", "http://schemas.microsoft.com/office/spreadsheetml/2009/9/ac")


def _ensure_page_setup(ws_root: ET.Element) -> ET.Element:
    sheet_pr = ws_root.find(f"{{{_SS_NS}}}sheetPr")
    if sheet_pr is None:
        sheet_pr = ET.Element(f"{{{_SS_NS}}}sheetPr")
        ws_root.insert(0, sheet_pr)
    ps_pr = sheet_pr.find(f"{{{_SS_NS}}}pageSetUpPr")
    if ps_pr is None:
        ps_pr = ET.SubElement(sheet_pr, f"{{{_SS_NS}}}pageSetUpPr")
    ps_pr.attrib["fitToPage"] = "1"

    page_setup = ws_root.find(f"{{{_SS_NS}}}pageSetup")
    if page_setup is None:
        page_setup = ET.Element(f"{{{_SS_NS}}}pageSetup")
        insert_at = len(ws_root)
        for idx_c, child in enumerate(list(ws_root)):
            local = child.tag.split("}")[-1]
            if local == "pageMargins":
                insert_at = idx_c + 1
                break
            if local in ("headerFooter", "rowBreaks", "colBreaks", "drawing", "legacyDrawing", "extLst"):
                insert_at = idx_c
                break
        ws_root.insert(insert_at, page_setup)
    return page_setup


def _strip_manual_page_breaks(ws_root: ET.Element) -> None:
    """Remove Excel manual `<rowBreaks>`, `<colBreaks>`, and centering `<printOptions>` for top-aligned tall PDF."""
    for tag in (f"{{{_SS_NS}}}rowBreaks", f"{{{_SS_NS}}}colBreaks"):
        for el in list(ws_root.findall(tag)):
            ws_root.remove(el)
    po = ws_root.find(f"{{{_SS_NS}}}printOptions")
    if po is not None:
        po.attrib.pop("verticalCentered", None)
        po.attrib.pop("horizontalCentered", None)


def _col_idx_to_letters(col_1based: int) -> str:
    n = max(1, col_1based)
    chars: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def _drawing_bounds_ignoring_vml(zin: zipfile.ZipFile, sheet_path: str) -> tuple[int, int]:
    """Return `(max_col, max_row)` of DrawingML anchors (charts/images/shapes) on `sheet_path`, ignoring `.vml` notes."""
    max_c, max_r = 0, 0
    sheet_name = Path(sheet_path).name
    rels_path = f"xl/worksheets/_rels/{sheet_name}.rels"
    if rels_path not in zin.namelist():
        return max_c, max_r
    try:
        rels_root = ET.fromstring(zin.read(rels_path))
    except ET.ParseError:
        return max_c, max_r
    names = set(zin.namelist())
    for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
        rtype = (rel.attrib.get("Type") or "").lower()
        target = (rel.attrib.get("Target") or "").strip()
        if not rtype.endswith("/relationships/drawing") or not target:
            continue
        norm = target.lstrip("/")
        if norm.startswith("../"):
            norm = "xl/" + norm[3:]
        elif not norm.startswith("xl/"):
            norm = "xl/worksheets/" + norm
        if norm not in names:
            continue
        try:
            d_root = ET.fromstring(zin.read(norm))
        except ET.ParseError:
            continue
        for anc in d_root.findall(f"{{{_XDR_NS}}}twoCellAnchor"):
            frm, to = anc.find(f"{{{_XDR_NS}}}from"), anc.find(f"{{{_XDR_NS}}}to")
            if frm is not None and to is not None:
                c0 = int(frm.findtext(f"{{{_XDR_NS}}}col") or "0") + 1
                r0 = int(frm.findtext(f"{{{_XDR_NS}}}row") or "0") + 1
                c1 = int(to.findtext(f"{{{_XDR_NS}}}col") or "0") + 1
                r1 = int(to.findtext(f"{{{_XDR_NS}}}row") or "0") + 1
                max_c = max(max_c, c0, c1)
                max_r = max(max_r, r0, r1)
        for anc in d_root.findall(f"{{{_XDR_NS}}}oneCellAnchor"):
            frm, ext = anc.find(f"{{{_XDR_NS}}}from"), anc.find(f"{{{_XDR_NS}}}ext")
            if frm is not None:
                c0 = int(frm.findtext(f"{{{_XDR_NS}}}col") or "0") + 1
                r0 = int(frm.findtext(f"{{{_XDR_NS}}}row") or "0") + 1
                cx = int(ext.attrib.get("cx") or "0") if ext is not None else 0
                cy = int(ext.attrib.get("cy") or "0") if ext is not None else 0
                max_c = max(max_c, c0 + max(1, math.ceil(cx / 609600.0)) + 2)
                max_r = max(max_r, r0 + max(1, math.ceil(cy / 190500.0)) + 2)
    return max_c, max_r


def _trim_trailing_empty_styled_cells(ws_root: ET.Element, zin: zipfile.ZipFile, sheet_path: str) -> None:
    """Strip trailing empty cells/rows/cols that only carry decorative background fills (e.g. black margins)."""
    real_max_c, real_max_r = _drawing_bounds_ignoring_vml(zin, sheet_path)
    non_empty_coords: set[tuple[int, int]] = set()

    sd = ws_root.find(f"{{{_SS_NS}}}sheetData")
    if sd is not None:
        for row in sd.findall(f"{{{_SS_NS}}}row"):
            for cell in row.findall(f"{{{_SS_NS}}}c"):
                val_el = cell.find(f"{{{_SS_NS}}}v")
                is_el = cell.find(f"{{{_SS_NS}}}is")
                f_el = cell.find(f"{{{_SS_NS}}}f")
                has_val = (
                    (val_el is not None and bool((val_el.text or "").strip()))
                    or (is_el is not None)
                    or (f_el is not None)
                )
                if not has_val:
                    continue
                parsed = _parse_cell_ref(cell.attrib.get("r") or "")
                if parsed is not None:
                    non_empty_coords.add(parsed)
                    if parsed[0] > real_max_c:
                        real_max_c = parsed[0]
                    if parsed[1] > real_max_r:
                        real_max_r = parsed[1]

    if real_max_c == 0 or real_max_r == 0:
        return

    # Expand bounds for merged cells that contain at least one non-empty cell
    mc_el = ws_root.find(f"{{{_SS_NS}}}mergeCells")
    if mc_el is not None:
        for mc in list(mc_el.findall(f"{{{_SS_NS}}}mergeCell")):
            ref = (mc.attrib.get("ref") or "").strip()
            if ":" not in ref:
                continue
            p0, p1 = ref.split(":", 1)
            a, b = _parse_cell_ref(p0), _parse_cell_ref(p1)
            if not a or not b:
                continue
            c0, c1 = min(a[0], b[0]), max(a[0], b[0])
            r0, r1 = min(a[1], b[1]), max(a[1], b[1])
            if (c0, r0) in non_empty_coords:
                real_max_c = max(real_max_c, c1)
                real_max_r = max(real_max_r, r1)

    keep_max_c = real_max_c + 1
    keep_max_r = real_max_r + 1

    # 1) Remove trailing empty rows and trailing empty styled cells beyond (keep_max_c, keep_max_r)
    if sd is not None:
        for row in list(sd.findall(f"{{{_SS_NS}}}row")):
            r_str = row.attrib.get("r")
            r_num = int(r_str) if (r_str and r_str.isdigit()) else 0
            if r_num > keep_max_r:
                sd.remove(row)
                continue
            for cell in list(row.findall(f"{{{_SS_NS}}}c")):
                parsed = _parse_cell_ref(cell.attrib.get("r") or "")
                if parsed is not None and parsed[0] > keep_max_c:
                    if (
                        cell.find(f"{{{_SS_NS}}}v") is None
                        and cell.find(f"{{{_SS_NS}}}is") is None
                        and cell.find(f"{{{_SS_NS}}}f") is None
                    ):
                        row.remove(cell)

    # 2) Strip style/fill from trailing <col> ranges beyond keep_max_c so column-level black fills don't render
    cols_el = ws_root.find(f"{{{_SS_NS}}}cols")
    if cols_el is not None:
        for col in list(cols_el.findall(f"{{{_SS_NS}}}col")):
            cmin = int(col.attrib.get("min") or "1")
            cmax = int(col.attrib.get("max") or str(cmin))
            if cmin > keep_max_c:
                cols_el.remove(col)
            elif cmax > keep_max_c:
                col.attrib["max"] = str(keep_max_c)

    # 3) Update <dimension> to match the trimmed real content envelope
    dim_el = ws_root.find(f"{{{_SS_NS}}}dimension")
    if dim_el is not None:
        dim_el.attrib["ref"] = f"A1:{_col_idx_to_letters(keep_max_c)}{keep_max_r}"


def _strip_print_areas(wb_root: ET.Element) -> bool:
    """Remove `_xlnm.Print_Area` defined names so LibreOffice exports all cells on every sheet."""
    dn_container = wb_root.find(f"{{{_SS_NS}}}definedNames")
    if dn_container is None:
        return False
    removed = False
    for dn in list(dn_container.findall(f"{{{_SS_NS}}}definedName")):
        if (dn.attrib.get("name") or "").strip().lower() == "_xlnm.print_area":
            dn_container.remove(dn)
            removed = True
    if removed and len(dn_container) == 0:
        wb_root.remove(dn_container)
    return removed


def isolate_xlsx_sheet_preserving_drawings(src: Path, dst: Path, target_sheet: str) -> None:
    """Create a copy of `src` with all sheets except `target_sheet` hidden and A3 Landscape fitToWidth=1 set."""
    _register_ss_namespaces()
    with zipfile.ZipFile(src, "r") as zin:
        wb_root = ET.fromstring(zin.read("xl/workbook.xml"))
        _strip_print_areas(wb_root)
        target_rid: str | None = None
        target_idx = 0
        for idx, sh in enumerate(wb_root.findall(f".//{{{_SS_NS}}}sheet")):
            if sh.attrib.get("name") == target_sheet:
                sh.attrib.pop("state", None)
                target_rid = sh.attrib.get(f"{{{_REL_NS}}}id")
                target_idx = idx
            else:
                sh.attrib["state"] = "hidden"

        for view in wb_root.findall(f".//{{{_SS_NS}}}workbookView"):
            view.attrib["activeTab"] = str(target_idx)

        target_ws_path: str | None = None
        if target_rid and "xl/_rels/workbook.xml.rels" in zin.namelist():
            rels_root = ET.fromstring(zin.read("xl/_rels/workbook.xml.rels"))
            for rel in rels_root.findall(f".//{{{_PKG_REL_NS}}}Relationship"):
                if rel.attrib.get("Id") == target_rid:
                    t = rel.attrib.get("Target", "").lstrip("/")
                    target_ws_path = t if t.startswith("xl/") else f"xl/{t}"
                    break

        ws_bytes: bytes | None = None
        if target_ws_path and target_ws_path in zin.namelist() and "chartsheets/" not in target_ws_path:
            shared_strings = _load_shared_strings(zin)
            visible_xfs, wrapped_xfs = _load_style_flags(zin)
            ws_root = ET.fromstring(zin.read(target_ws_path))
            _strip_manual_page_breaks(ws_root)
            _trim_trailing_empty_styled_cells(ws_root, zin, target_ws_path)
            compact_worksheet_xml(
                ws_root,
                zin,
                target_ws_path,
                shared_strings=shared_strings,
                visible_xfs=visible_xfs,
                wrapped_xfs=wrapped_xfs,
            )
            page_setup = _ensure_page_setup(ws_root)
            page_setup.attrib.clear()
            page_setup.attrib["paperWidth"] = "420mm"
            page_setup.attrib["paperHeight"] = "3500mm"
            page_setup.attrib["orientation"] = "portrait"
            page_setup.attrib["fitToWidth"] = "1"
            page_setup.attrib["fitToHeight"] = "0"
            ws_bytes = ET.tostring(ws_root, encoding="utf-8", xml_declaration=True)

        wb_bytes = ET.tostring(wb_root, encoding="utf-8", xml_declaration=True)
        with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                if item.filename == "xl/workbook.xml":
                    zout.writestr(item.filename, wb_bytes)
                elif target_ws_path and item.filename == target_ws_path and ws_bytes is not None:
                    zout.writestr(item.filename, ws_bytes)
                else:
                    zout.writestr(item.filename, zin.read(item.filename))


def prepare_tall_paper_xlsx(src: Path, dst: Path, *, unhide_all: bool = True) -> None:
    """Create a copy of `src` with compacted blank gaps and tall continuous paper (`420mm x 3500mm`, `fitToWidth=1`)."""
    _register_ss_namespaces()
    with zipfile.ZipFile(src, "r") as zin, zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        shared_strings = _load_shared_strings(zin)
        visible_xfs, wrapped_xfs = _load_style_flags(zin)
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/workbook.xml":
                wb_root = ET.fromstring(data)
                wb_changed = _strip_print_areas(wb_root)
                if unhide_all:
                    for sh in wb_root.findall(f".//{{{_SS_NS}}}sheet"):
                        if "state" in sh.attrib:
                            sh.attrib.pop("state", None)
                            wb_changed = True
                if wb_changed:
                    data = ET.tostring(wb_root, encoding="utf-8", xml_declaration=True)
            elif item.filename.startswith("xl/worksheets/sheet") and item.filename.endswith(".xml"):
                ws_root = ET.fromstring(data)
                _strip_manual_page_breaks(ws_root)
                _trim_trailing_empty_styled_cells(ws_root, zin, item.filename)
                compact_worksheet_xml(
                    ws_root,
                    zin,
                    item.filename,
                    shared_strings=shared_strings,
                    visible_xfs=visible_xfs,
                    wrapped_xfs=wrapped_xfs,
                )
                page_setup = _ensure_page_setup(ws_root)
                page_setup.attrib.clear()
                page_setup.attrib["paperWidth"] = "420mm"
                page_setup.attrib["paperHeight"] = "3500mm"
                page_setup.attrib["orientation"] = "portrait"
                page_setup.attrib["fitToWidth"] = "1"
                page_setup.attrib["fitToHeight"] = "0"
                data = ET.tostring(ws_root, encoding="utf-8", xml_declaration=True)
            elif item.filename == "xl/styles.xml":
                # Normalize Excel stacked-vertical cells (textRotation=255) to horizontal wrapped text
                # so LibreOffice Calc (tdf#116220) does not overflow them across adjacent rows.
                styles_root = ET.fromstring(data)
                styles_changed = False
                for align in styles_root.findall(f".//{{{_SS_NS}}}alignment"):
                    if align.attrib.get("textRotation") == "255":
                        align.attrib["textRotation"] = "0"
                        align.attrib["wrapText"] = "1"
                        styles_changed = True
                if styles_changed:
                    data = ET.tostring(styles_root, encoding="utf-8", xml_declaration=True)
            zout.writestr(item.filename, data)
