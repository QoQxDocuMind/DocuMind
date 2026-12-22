"""XLSX native chart extraction (`xl/charts/chart*.xml`) and deterministic cross-block linking.

Links XLSX blocks in `unified.json` using exact OOXML references + `provenance.location` (`SheetLocation`):
  1. Native Chart (`figure` block) -> `source_ranges` + `source_table_ids` (from `<c:f>`) + exact series data
  2. PivotTable (`table` block)    -> `pivot.source_table_id`
  3. Formula cells                 -> `referenced_table_ids` (cross-table / cross-sheet refs)
  4. Form Controls (`linked_cell`) -> `target_block_id`
  5. Internal Hyperlinks           -> `target_block_id`
"""

from __future__ import annotations

import posixpath
import re
import zipfile
from typing import Any
from xml.etree import ElementTree as ET

from backend.parsing.post_processing.annotate.xlsx.location import (
    col_idx_to_letters,
    parse_a1_range,
)

_SPREADSHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

_CHART_TYPE_MAP: dict[str, str] = {
    "barChart": "bar",
    "bar3DChart": "bar",
    "lineChart": "line",
    "line3DChart": "line",
    "pieChart": "pie",
    "pie3DChart": "pie",
    "ofPieChart": "pie",
    "doughnutChart": "doughnut",
    "areaChart": "area",
    "area3DChart": "area",
    "scatterChart": "scatter",
    "bubbleChart": "bubble",
    "radarChart": "radar",
    "stockChart": "stock",
    "surfaceChart": "surface",
    "surface3DChart": "surface",
}

_SHEET_REF_RE = re.compile(
    r"^(?:'((?:[^']|'')+)'|([^'!]+))!(.+)$"
)
_MAX_SERIES_POINTS = 100


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _resolve_zip_target(base_part: str, rel_target: str) -> str:
    target = rel_target.strip()
    if target.startswith("/"):
        return target.lstrip("/")
    base_dir = posixpath.dirname(base_part)
    return posixpath.normpath(posixpath.join(base_dir, target)).lstrip("/")


def _load_rels(zin: zipfile.ZipFile, part_path: str) -> dict[str, str]:
    rels_path = posixpath.join(posixpath.dirname(part_path), "_rels", f"{posixpath.basename(part_path)}.rels")
    if rels_path not in zin.namelist():
        return {}
    out: dict[str, str] = {}
    try:
        root = ET.fromstring(zin.read(rels_path))
    except ET.ParseError:
        return {}
    for rel in root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
        if (rel.attrib.get("TargetMode") or "").lower() == "external":
            continue
        rid = rel.attrib.get("Id") or ""
        target = rel.attrib.get("Target") or ""
        if rid and target:
            out[rid] = _resolve_zip_target(part_path, target)
    return out


def _parse_sheet_and_a1(raw_ref: str, default_sheet: str) -> tuple[str, str] | None:
    """Parse `'Sheet Name'!$A$1:$B$5` or `A1:B5` into `(sheet_name, clean_a1_range)`."""
    s = (raw_ref or "").strip().lstrip("=")
    if not s or "[" in s or "]" in s:
        return None
    m = _SHEET_REF_RE.match(s)
    if m:
        sheet = (m.group(1).replace("''", "'") if m.group(1) is not None else m.group(2)).strip()
        addr = m.group(3).strip()
    else:
        sheet = default_sheet
        addr = s
    clean_addr = addr.replace("$", "").strip().upper()
    if parse_a1_range(clean_addr) is None:
        return None
    return sheet, clean_addr


def _bounds_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    return not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])


def _bounds_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    if ix1 < ix0 or iy1 < iy0:
        return 0.0
    inter = (ix1 - ix0 + 1) * (iy1 - iy0 + 1)
    area_a = (a[2] - a[0] + 1) * (a[3] - a[1] + 1)
    area_b = (b[2] - b[0] + 1) * (b[3] - b[1] + 1)
    union = area_a + area_b - inter
    return inter / union if union > 0 else 0.0


def _anchor_address(anchor_el: ET.Element) -> str | None:
    """Compute inclusive 1-based A1 range from a DrawingML `from`/`to` anchor."""
    fr = None
    to = None
    for child in anchor_el:
        loc = _local(child.tag)
        if loc == "from":
            fr = child
        elif loc == "to":
            to = child
    if fr is None:
        return None
    try:
        c0 = int(fr.findtext("{*}col") or "-1") + 1
        r0 = int(fr.findtext("{*}row") or "-1") + 1
    except ValueError:
        return None
    if c0 < 1 or r0 < 1:
        return None
    c1, r1 = c0, r0
    if to is not None:
        try:
            tc = int(to.findtext("{*}col") or "-1") + 1
            tr = int(to.findtext("{*}row") or "-1") + 1
            c_off = int(to.findtext("{*}colOff") or "0")
            r_off = int(to.findtext("{*}rowOff") or "0")
            if tc >= c0 and tr >= r0:
                if tc > c0 and c_off == 0:
                    tc -= 1
                if tr > r0 and r_off == 0:
                    tr -= 1
                c1, r1 = max(c0, tc), max(r0, tr)
        except ValueError:
            pass
    start = f"{col_idx_to_letters(c0)}{r0}"
    end = f"{col_idx_to_letters(c1)}{r1}"
    return start if start == end else f"{start}:{end}"


def _parse_chart_xml(zin: zipfile.ZipFile, chart_path: str, default_sheet: str) -> dict[str, Any] | None:
    if chart_path not in zin.namelist():
        return None
    try:
        root = ET.fromstring(zin.read(chart_path))
    except ET.ParseError:
        return None

    # 1. Chart type(s)
    chart_types: list[str] = []
    plot_area = next((el for el in root.iter() if _local(el.tag) == "plotArea"), None)
    if plot_area is not None:
        for child in plot_area:
            ctype = _CHART_TYPE_MAP.get(_local(child.tag))
            if ctype and ctype not in chart_types:
                chart_types.append(ctype)
    chart_type = "+".join(chart_types) if chart_types else "chart"

    # 2. Title
    title_parts: list[str] = []
    title_el = next((el for el in root.iter() if _local(el.tag) == "title"), None)
    if title_el is not None:
        for el in title_el.iter():
            if _local(el.tag) in ("t", "v") and el.text and el.text.strip():
                title_parts.append(el.text.strip())
    title = " ".join(title_parts).strip()

    # 3. Series & `<c:f>` source ranges
    source_ranges: list[dict[str, str]] = []
    seen_ranges: set[tuple[str, str]] = set()
    series_out: list[dict[str, Any]] = []

    def _add_formula(raw_f: str | None) -> str | None:
        if not raw_f:
            return None
        parsed = _parse_sheet_and_a1(raw_f, default_sheet)
        if parsed is None:
            return None
        sh, addr = parsed
        if (sh, addr) not in seen_ranges:
            seen_ranges.add((sh, addr))
            source_ranges.append({"sheet": sh, "address": addr})
        return f"{sh}!{addr}"

    for ser in root.iter():
        if _local(ser.tag) != "ser":
            continue
        s_name = ""
        s_cats: list[str] = []
        s_vals: list[str] = []
        s_refs: list[str] = []
        for child in ser:
            cloc = _local(child.tag)
            if cloc == "tx":
                for el in child.iter():
                    if _local(el.tag) == "f":
                        ref_s = _add_formula(el.text)
                        if ref_s:
                            s_refs.append(ref_s)
                    elif _local(el.tag) == "v" and el.text and not s_name:
                        s_name = el.text.strip()
            elif cloc in ("cat", "xVal"):
                for el in child.iter():
                    if _local(el.tag) == "f":
                        ref_s = _add_formula(el.text)
                        if ref_s:
                            s_refs.append(ref_s)
                    elif _local(el.tag) == "v" and el.text is not None and len(s_cats) < _MAX_SERIES_POINTS:
                        s_cats.append(el.text.strip())
            elif cloc in ("val", "yVal"):
                for el in child.iter():
                    if _local(el.tag) == "f":
                        ref_s = _add_formula(el.text)
                        if ref_s:
                            s_refs.append(ref_s)
                    elif _local(el.tag) == "v" and el.text is not None and len(s_vals) < _MAX_SERIES_POINTS:
                        s_vals.append(el.text.strip())
        if s_name or s_vals or s_refs:
            s_rec: dict[str, Any] = {}
            if s_name:
                s_rec["name"] = s_name
            if s_cats:
                s_rec["categories"] = s_cats
            if s_vals:
                s_rec["values"] = s_vals
            if s_refs:
                s_rec["refs"] = list(dict.fromkeys(s_refs))
            series_out.append(s_rec)

    # Catch any remaining `<c:f>` formulas outside `<c:ser>` (e.g. dynamic title ref)
    for el in root.iter():
        if _local(el.tag) == "f":
            _add_formula(el.text)

    # Compact bounding-box summary per referenced sheet
    per_sheet_bounds: dict[str, tuple[int, int, int, int]] = {}
    for sr in source_ranges:
        b = parse_a1_range(sr["address"])
        if b is None:
            continue
        sh = sr["sheet"]
        if sh not in per_sheet_bounds:
            per_sheet_bounds[sh] = b
        else:
            prev = per_sheet_bounds[sh]
            per_sheet_bounds[sh] = (min(prev[0], b[0]), min(prev[1], b[1]), max(prev[2], b[2]), max(prev[3], b[3]))
    source_refs = [
        f"{sh}!{col_idx_to_letters(b[0])}{b[1]}:{col_idx_to_letters(b[2])}{b[3]}"
        for sh, b in per_sheet_bounds.items()
    ]

    return {
        "chart_part": chart_path,
        "chart_type": chart_type,
        "title": title,
        "source_ranges": source_ranges,
        "source_refs": source_refs,
        "series": series_out,
    }


def extract_xlsx_charts(zin: zipfile.ZipFile) -> dict[str, Any]:
    """Extract all native DrawingML charts (`xl/charts/chart*.xml`) anchored on worksheets."""
    names = set(zin.namelist())
    if "xl/workbook.xml" not in names:
        return {"charts": [], "by_sheet": {}}

    wb_rels = _load_rels(zin, "xl/workbook.xml")
    wb_root = ET.fromstring(zin.read("xl/workbook.xml"))

    all_charts: list[dict[str, Any]] = []
    by_sheet: dict[str, list[dict[str, Any]]] = {}

    for sheet_el in wb_root.findall(f".//{{{_SPREADSHEET_NS}}}sheet"):
        sname = sheet_el.attrib.get("name") or ""
        rid = sheet_el.attrib.get(f"{{{_REL_NS}}}id") or ""
        sheet_path = wb_rels.get(rid)
        if not sname or not sheet_path or sheet_path not in names:
            continue
        sheet_rels = _load_rels(zin, sheet_path)
        try:
            sheet_root = ET.fromstring(zin.read(sheet_path))
        except ET.ParseError:
            continue

        for draw_el in sheet_root.iter():
            if _local(draw_el.tag) != "drawing":
                continue
            d_rid = draw_el.attrib.get(f"{{{_REL_NS}}}id") or ""
            draw_path = sheet_rels.get(d_rid)
            if not draw_path or draw_path not in names:
                continue
            draw_rels = _load_rels(zin, draw_path)
            try:
                draw_root = ET.fromstring(zin.read(draw_path))
            except ET.ParseError:
                continue

            for anchor in draw_root:
                if _local(anchor.tag) not in ("twoCellAnchor", "oneCellAnchor", "absoluteAnchor"):
                    continue
                chart_ref_el = next((el for el in anchor.iter() if _local(el.tag) == "chart"), None)
                if chart_ref_el is None:
                    continue
                c_rid = chart_ref_el.attrib.get(f"{{{_REL_NS}}}id") or ""
                chart_path = draw_rels.get(c_rid)
                if not chart_path:
                    continue
                parsed = _parse_chart_xml(zin, chart_path, sname)
                if parsed is None:
                    continue
                parsed["sheet"] = sname
                parsed["address"] = _anchor_address(anchor)
                all_charts.append(parsed)
                by_sheet.setdefault(sname, []).append(parsed)

    return {"charts": all_charts, "by_sheet": by_sheet}


def link_xlsx_blocks(
    doc: dict[str, Any],
    charts_data: dict[str, Any],
    wb_meta: dict[str, Any],
) -> dict[str, int]:
    """Attach deterministic cross-block links across `doc['blocks']` using `SheetLocation` ranges."""
    blocks = doc.get("blocks") or []

    # Spatial index of blocks by sheet
    tables_by_sheet: dict[str, list[tuple[str, tuple[int, int, int, int]]]] = {}
    blocks_by_sheet: dict[str, list[tuple[str, str, tuple[int, int, int, int]]]] = {}

    for blk in blocks:
        bid = str(blk.get("id") or "")
        btype = str(blk.get("type") or "")
        loc = (blk.get("provenance") or {}).get("location")
        if not bid or not isinstance(loc, dict) or loc.get("kind") != "sheet":
            continue
        sh = str(loc.get("sheet") or "")
        addr = str(loc.get("address") or "")
        b = parse_a1_range(addr)
        if not sh or b is None:
            continue
        blocks_by_sheet.setdefault(sh, []).append((bid, btype, b))
        if btype == "table":
            tables_by_sheet.setdefault(sh, []).append((bid, b))

    def _find_tables(sheet: str, addr: str, *, exclude_id: str = "") -> list[str]:
        b = parse_a1_range(addr)
        if b is None:
            return []
        hits: list[str] = []
        for tid, tb in tables_by_sheet.get(sheet, ()):
            if tid != exclude_id and _bounds_overlap(b, tb):
                hits.append(tid)
        return hits

    def _find_best_block(sheet: str, addr: str, *, exclude_id: str = "") -> str | None:
        b = parse_a1_range(addr)
        if b is None:
            return None
        # Prefer table > other content > heading
        best: tuple[int, float, str] | None = None
        for bid, btype, bb in blocks_by_sheet.get(sheet, ()):
            if bid == exclude_id or btype == "comment":
                continue
            if not _bounds_overlap(b, bb):
                continue
            prio = 2 if btype == "table" else (0 if btype == "heading" else 1)
            score = _bounds_iou(b, bb)
            cand = (prio, score, bid)
            if best is None or cand > best:
                best = cand
        return best[2] if best is not None else None

    chart_links = 0
    pivot_links = 0
    formula_links = 0
    control_links = 0
    hyperlink_links = 0

    charts_by_sheet: dict[str, list[dict[str, Any]]] = charts_data.get("by_sheet") or {}

    # 1. Chart -> Figure 1-to-1 matching by highest IoU (avoids adjacent diagrams grazing a chart edge)
    figures_by_sheet: dict[str, list[tuple[dict[str, Any], tuple[int, int, int, int]]]] = {}
    for blk in blocks:
        if blk.get("type") != "figure":
            continue
        loc = (blk.get("provenance") or {}).get("location")
        if not isinstance(loc, dict) or loc.get("kind") != "sheet":
            continue
        sh = str(loc.get("sheet") or "")
        fb = parse_a1_range(str(loc.get("address") or ""))
        if sh and fb is not None:
            figures_by_sheet.setdefault(sh, []).append((blk, fb))

    for sh, sheet_charts in charts_by_sheet.items():
        sheet_figs = figures_by_sheet.get(sh) or []
        if not sheet_figs:
            continue
        pairs: list[tuple[float, int, int]] = []
        for c_idx, ch in enumerate(sheet_charts):
            c_addr = ch.get("address")
            c_bounds = parse_a1_range(c_addr) if c_addr else None
            if c_bounds is None:
                continue
            for f_idx, (_, fb) in enumerate(sheet_figs):
                if _bounds_overlap(fb, c_bounds):
                    pairs.append((_bounds_iou(fb, c_bounds), c_idx, f_idx))
        pairs.sort(key=lambda t: t[0], reverse=True)
        used_charts: set[int] = set()
        used_figs: set[int] = set()
        for _, c_idx, f_idx in pairs:
            if c_idx in used_charts or f_idx in used_figs:
                continue
            used_charts.add(c_idx)
            used_figs.add(f_idx)
            ch = sheet_charts[c_idx]
            blk = sheet_figs[f_idx][0]
            bid = str(blk.get("id") or "")
            src_tbl_ids: list[str] = []
            for sr in ch.get("source_ranges") or []:
                for tid in _find_tables(sr["sheet"], sr["address"], exclude_id=bid):
                    if tid not in src_tbl_ids:
                        src_tbl_ids.append(tid)
            payload = blk.setdefault("payload", {})
            payload["xlsx_chart"] = {
                "chart_type": ch["chart_type"],
                "title": ch["title"],
                "source_refs": ch["source_refs"],
                "source_table_ids": src_tbl_ids,
                "series": ch["series"],
            }
            if src_tbl_ids:
                chart_links += 1

    for blk in blocks:
        bid = str(blk.get("id") or "")
        loc = (blk.get("provenance") or {}).get("location")
        if not isinstance(loc, dict) or loc.get("kind") != "sheet":
            continue
        sh = str(loc.get("sheet") or "")
        payload = blk.setdefault("payload", {})

        ann = payload.get("xlsx_annotations")
        if not isinstance(ann, dict):
            continue

        # 2. PivotTable -> `source_table_id`
        pv = ann.get("pivot")
        if isinstance(pv, dict):
            pv_sheet = str(pv.get("source_sheet") or sh)
            pv_ref = str(pv.get("source_ref") or "")
            if pv_ref:
                tbls = _find_tables(pv_sheet, pv_ref, exclude_id=bid)
                if tbls:
                    pv["source_table_id"] = tbls[0]
                    pivot_links += 1

        # 3. Formulas -> `referenced_table_ids` (cross-table / cross-sheet)
        formulas = ann.get("formulas")
        if isinstance(formulas, list) and formulas:
            ref_tbls: list[str] = []
            for f in formulas:
                if not isinstance(f, dict):
                    continue
                for raw_ref in f.get("refs") or []:
                    parsed = _parse_sheet_and_a1(str(raw_ref), sh)
                    if parsed is None:
                        continue
                    for tid in _find_tables(parsed[0], parsed[1], exclude_id=bid):
                        if tid not in ref_tbls:
                            ref_tbls.append(tid)
            if ref_tbls:
                ann["referenced_table_ids"] = ref_tbls
                formula_links += len(ref_tbls)

        # 4. Form Controls -> `target_block_id`
        ctrls = ann.get("controls")
        if isinstance(ctrls, list):
            for c in ctrls:
                if not isinstance(c, dict) or not c.get("linked_cell"):
                    continue
                parsed = _parse_sheet_and_a1(str(c["linked_cell"]), sh)
                if parsed is not None:
                    tgt = _find_best_block(parsed[0], parsed[1])
                    if tgt:
                        c["target_block_id"] = tgt
                        control_links += 1

        # 5. Internal Hyperlinks -> `target_block_id`
        hls = ann.get("hyperlinks")
        if isinstance(hls, list):
            for hl in hls:
                if not isinstance(hl, dict) or not hl.get("location"):
                    continue
                parsed = _parse_sheet_and_a1(str(hl["location"]), sh)
                if parsed is not None:
                    tgt = _find_best_block(parsed[0], parsed[1], exclude_id=bid)
                    if tgt:
                        hl["target_block_id"] = tgt
                        hyperlink_links += 1

    # Workbook-level chart summary
    all_charts = charts_data.get("charts") or []
    if all_charts:
        wb_meta["charts"] = [
            {
                "sheet": ch.get("sheet"),
                "address": ch.get("address"),
                "chart_type": ch.get("chart_type"),
                "title": ch.get("title"),
                "source_refs": ch.get("source_refs") or [],
            }
            for ch in all_charts
        ]

    return {
        "charts": len(all_charts),
        "chart_links": chart_links,
        "pivot_links": pivot_links,
        "formula_links": formula_links,
        "control_links": control_links,
        "hyperlink_links": hyperlink_links,
    }
