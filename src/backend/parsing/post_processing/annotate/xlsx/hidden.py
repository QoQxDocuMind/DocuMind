"""XLSX hidden sheets, hidden rows/columns with data, and outline/collapsed hierarchy extraction.

Pure-stdlib OOXML reader (`zipfile` + `xml.etree.ElementTree`) that preserves audit visibility
for content LibreOffice hides during PDF rendering (`hidden`/`veryHidden` sheets, `hidden="1"`
rows/cols containing data, and `outlineLevel`/`collapsed` groups).
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
import zipfile
from typing import Any

from backend.parsing.post_processing.annotate.xlsx.location import (
    col_idx_to_letters,
    parse_a1_range,
    parse_a1_ref,
)

_SS_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _load_shared_strings(zin: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zin.namelist():
        return []
    root = ET.fromstring(zin.read("xl/sharedStrings.xml"))
    return ["".join(t.text or "" for t in si.findall(f".//{{{_SS_NS}}}t")) for si in root.findall(f"{{{_SS_NS}}}si")]


def _cell_text(cell: ET.Element, shared_strings: list[str]) -> str:
    ctype = cell.attrib.get("t") or ""
    if ctype == "s":
        v_el = cell.find(f"{{{_SS_NS}}}v")
        if v_el is not None and (v_el.text or "").isdigit():
            idx = int(v_el.text)
            return shared_strings[idx] if idx < len(shared_strings) else ""
        return ""
    if ctype == "inlineStr":
        is_el = cell.find(f"{{{_SS_NS}}}is")
        return "".join(t.text or "" for t in is_el.iter(f"{{{_SS_NS}}}t")) if is_el is not None else ""
    v_el = cell.find(f"{{{_SS_NS}}}v")
    if v_el is not None and v_el.text is not None:
        return v_el.text
    f_el = cell.find(f"{{{_SS_NS}}}f")
    if f_el is not None and (f_el.text or "").strip():
        return f"={f_el.text.strip()}"
    return ""


def extract_xlsx_hidden_and_outline(zin: zipfile.ZipFile) -> dict[str, Any]:
    """Extract hidden sheets, non-empty hidden rows/cols, and outline/collapsed metadata."""
    names = set(zin.namelist())
    if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
        return {"hidden_sheets": [], "by_sheet": {}}

    shared_strings = _load_shared_strings(zin)
    rels_root = ET.fromstring(zin.read("xl/_rels/workbook.xml.rels"))
    rid_to_path: dict[str, str] = {}
    for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
        rid = rel.attrib.get("Id") or ""
        target = (rel.attrib.get("Target") or "").lstrip("/")
        if rid and target:
            rid_to_path[rid] = target if target.startswith("xl/") else f"xl/{target}"

    wb_root = ET.fromstring(zin.read("xl/workbook.xml"))
    hidden_sheets: list[dict[str, Any]] = []
    by_sheet: dict[str, dict[str, Any]] = {}

    for sh in wb_root.findall(f".//{{{_SS_NS}}}sheet"):
        sname = sh.attrib.get("name") or ""
        rid = sh.attrib.get(f"{{{_REL_NS}}}id") or ""
        state = sh.attrib.get("state") or "visible"
        ws_path = rid_to_path.get(rid, "")
        if not sname or ws_path not in names:
            continue

        try:
            ws_root = ET.fromstring(zin.read(ws_path))
        except Exception:
            continue

        # 1. Hidden & outlined columns
        hidden_col_indices: set[int] = set()
        col_outlines: list[dict[str, Any]] = []
        cols_el = ws_root.find(f"{{{_SS_NS}}}cols")
        if cols_el is not None:
            for col in cols_el.findall(f"{{{_SS_NS}}}col"):
                cmin = int(col.attrib.get("min") or "1")
                cmax = int(col.attrib.get("max") or str(cmin))
                is_hidden = col.attrib.get("hidden") in ("1", "true")
                outline = int(col.attrib.get("outlineLevel") or "0")
                collapsed = col.attrib.get("collapsed") in ("1", "true")
                if is_hidden and cmax - cmin <= 500:
                    hidden_col_indices.update(range(cmin, cmax + 1))
                if outline > 0 or collapsed:
                    col_outlines.append(
                        {
                            "start_col": col_idx_to_letters(cmin),
                            "end_col": col_idx_to_letters(cmax),
                            "outline_level": outline,
                            "collapsed": collapsed,
                            "hidden": is_hidden,
                        }
                    )

        # 2. Scan rows for non-empty hidden rows, non-empty hidden cols, outline levels, and hidden-sheet preview
        hidden_rows: list[dict[str, Any]] = []
        hidden_cols_with_data: dict[int, int] = {}
        row_outlines: dict[int, dict[str, Any]] = {}
        non_empty_cell_count = 0
        sample_rows: list[list[str]] = []

        sd = ws_root.find(f"{{{_SS_NS}}}sheetData")
        if sd is not None:
            for row in sd.findall(f"{{{_SS_NS}}}row"):
                r_str = row.attrib.get("r")
                if not (r_str and r_str.isdigit()):
                    continue
                r_idx = int(r_str)
                is_hidden = row.attrib.get("hidden") in ("1", "true")
                outline = int(row.attrib.get("outlineLevel") or "0")
                collapsed = row.attrib.get("collapsed") in ("1", "true")

                row_vals: list[tuple[int, str, str]] = []
                for cell in row.findall(f"{{{_SS_NS}}}c"):
                    cref = (cell.attrib.get("r") or "").strip().upper()
                    parsed = parse_a1_ref(cref)
                    if parsed is None:
                        continue
                    txt = _cell_text(cell, shared_strings).strip()
                    if txt:
                        non_empty_cell_count += 1
                        row_vals.append((parsed[0], cref, txt))
                        if parsed[0] in hidden_col_indices:
                            hidden_cols_with_data[parsed[0]] = hidden_cols_with_data.get(parsed[0], 0) + 1

                if outline > 0 or collapsed:
                    row_outlines[r_idx] = {
                        "row": r_idx,
                        "outline_level": outline,
                        "collapsed": collapsed,
                        "hidden": is_hidden,
                    }

                if is_hidden and row_vals:
                    hidden_rows.append(
                        {
                            "row": r_idx,
                            "outline_level": outline,
                            "cells": {cref: txt for _, cref, txt in row_vals[:20]},
                        }
                    )

                if state != "visible" and row_vals and len(sample_rows) < 15:
                    sample_rows.append([txt for _, _, txt in row_vals[:12]])

        if state != "visible":
            dim_el = ws_root.find(f"{{{_SS_NS}}}dimension")
            hidden_sheets.append(
                {
                    "sheet": sname,
                    "state": state,
                    "used_range": dim_el.attrib.get("ref") if dim_el is not None else None,
                    "non_empty_cells": non_empty_cell_count,
                    "preview_rows": sample_rows,
                }
            )

        hidden_cols_list = [
            {"col": col_idx_to_letters(c_idx), "col_idx": c_idx, "non_empty_cells": cnt}
            for c_idx, cnt in sorted(hidden_cols_with_data.items())
        ]

        if hidden_rows or hidden_cols_list or row_outlines or col_outlines:
            by_sheet[sname] = {
                "hidden_rows": hidden_rows,
                "hidden_cols": hidden_cols_list,
                "row_outlines": row_outlines,
                "col_outlines": col_outlines,
            }

    return {
        "hidden_sheets": hidden_sheets,
        "by_sheet": by_sheet,
    }


def hidden_info_in_range(
    sheet_hidden: dict[str, Any] | None,
    address: str,
) -> dict[str, Any]:
    """Return subset of hidden rows/cols falling inside 1-based inclusive A1 `address`."""
    if not sheet_hidden:
        return {}
    bounds = parse_a1_range(address)
    if bounds is None:
        return {}
    c0, r0, c1, r1 = bounds
    h_rows = [r for r in (sheet_hidden.get("hidden_rows") or []) if r0 <= r["row"] <= r1]
    h_cols = [c for c in (sheet_hidden.get("hidden_cols") or []) if c0 <= c["col_idx"] <= c1]
    out: dict[str, Any] = {}
    if h_rows:
        out["hidden_rows"] = h_rows
    if h_cols:
        out["hidden_cols"] = h_cols
    return out
