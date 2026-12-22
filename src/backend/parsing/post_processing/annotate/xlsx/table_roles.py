"""XLSX table row-role classification (`header`, `detail`, `group`, `subtotal`, `grand_total`).

Uses deterministic OOXML signals (formula functions `SUM`/`SUBTOTAL`/`AGGREGATE`, bold/top-double
border styles, `outlineLevel`, `indent`, and bilingual total keywords) to label rows inside any
table block located via `provenance.location`.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

from backend.parsing.post_processing.annotate.xlsx.location import parse_a1_range, parse_a1_ref

_SS_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

_GRAND_TOTAL_RE = re.compile(r"\b(grand\s*total|overall\s*total|net\s*total)\b|総計|総合計|合計", re.IGNORECASE)
_SUBTOTAL_RE = re.compile(r"\b(sub\s*-?\s*total|total)\b|小計|計$", re.IGNORECASE)
_AGG_FORMULA_RE = re.compile(r"\b(SUM|SUBTOTAL|AGGREGATE|SUMIF|SUMIFS)\s*\(", re.IGNORECASE)


def _load_style_cues(zin: zipfile.ZipFile) -> tuple[set[int], set[int], dict[int, int]]:
    """Return `(bold_xfs, total_border_xfs, indent_by_xf)` from `xl/styles.xml`."""
    if "xl/styles.xml" not in zin.namelist():
        return set(), set(), {}
    root = ET.fromstring(zin.read("xl/styles.xml"))

    bold_fonts: set[int] = set()
    fonts_el = root.find(f"{{{_SS_NS}}}fonts")
    if fonts_el is not None:
        for idx, font in enumerate(fonts_el.findall(f"{{{_SS_NS}}}font")):
            b_el = font.find(f"{{{_SS_NS}}}b")
            if b_el is not None and (b_el.attrib.get("val") or "1").lower() not in ("0", "false"):
                bold_fonts.add(idx)

    total_borders: set[int] = set()
    borders_el = root.find(f"{{{_SS_NS}}}borders")
    if borders_el is not None:
        for idx, bdr in enumerate(borders_el.findall(f"{{{_SS_NS}}}border")):
            bot = bdr.find(f"{{{_SS_NS}}}bottom")
            top = bdr.find(f"{{{_SS_NS}}}top")
            bot_s = (bot.attrib.get("style") or "").lower() if bot is not None else ""
            top_s = (top.attrib.get("style") or "").lower() if top is not None else ""
            if bot_s in ("double", "medium", "thick") or top_s in ("double", "medium", "thick"):
                total_borders.add(idx)

    bold_xfs: set[int] = set()
    total_border_xfs: set[int] = set()
    indent_by_xf: dict[int, int] = {}
    xfs_el = root.find(f"{{{_SS_NS}}}cellXfs")
    if xfs_el is not None:
        for idx, xf in enumerate(xfs_el.findall(f"{{{_SS_NS}}}xf")):
            fid = int(xf.attrib.get("fontId") or "0")
            bid = int(xf.attrib.get("borderId") or "0")
            if fid in bold_fonts:
                bold_xfs.add(idx)
            if bid in total_borders:
                total_border_xfs.add(idx)
            align = xf.find(f"{{{_SS_NS}}}alignment")
            if align is not None and (align.attrib.get("indent") or "").isdigit():
                ind = int(align.attrib["indent"])
                if ind > 0:
                    indent_by_xf[idx] = ind
    return bold_xfs, total_border_xfs, indent_by_xf


def _load_shared_strings(zin: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zin.namelist():
        return []
    root = ET.fromstring(zin.read("xl/sharedStrings.xml"))
    return ["".join(t.text or "" for t in si.findall(f".//{{{_SS_NS}}}t")) for si in root.findall(f"{{{_SS_NS}}}si")]


def build_sheet_row_signals(zin: zipfile.ZipFile) -> dict[str, dict[int, dict[str, Any]]]:
    """Extract per-sheet, per-row styling/text/formula/outline signals for row-role classification."""
    names = set(zin.namelist())
    if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
        return {}

    bold_xfs, total_border_xfs, indent_by_xf = _load_style_cues(zin)
    shared_strings = _load_shared_strings(zin)

    rels_root = ET.fromstring(zin.read("xl/_rels/workbook.xml.rels"))
    rid_to_path: dict[str, str] = {}
    for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
        rid = rel.attrib.get("Id") or ""
        target = (rel.attrib.get("Target") or "").lstrip("/")
        if rid and target:
            rid_to_path[rid] = target if target.startswith("xl/") else f"xl/{target}"

    wb_root = ET.fromstring(zin.read("xl/workbook.xml"))
    out: dict[str, dict[int, dict[str, Any]]] = {}

    for sh in wb_root.findall(f".//{{{_SS_NS}}}sheet"):
        sname = sh.attrib.get("name") or ""
        rid = sh.attrib.get(f"{{{_REL_NS}}}id") or ""
        ws_path = rid_to_path.get(rid, "")
        if not sname or ws_path not in names:
            continue

        try:
            ws_root = ET.fromstring(zin.read(ws_path))
        except Exception:
            continue

        sd = ws_root.find(f"{{{_SS_NS}}}sheetData")
        if sd is None:
            continue

        row_map: dict[int, dict[str, Any]] = {}
        for row in sd.findall(f"{{{_SS_NS}}}row"):
            r_str = row.attrib.get("r")
            if not (r_str and r_str.isdigit()):
                continue
            r_idx = int(r_str)
            outline = int(row.attrib.get("outlineLevel") or "0")

            cells_info: list[tuple[int, str, bool, bool, bool, int]] = []
            for cell in row.findall(f"{{{_SS_NS}}}c"):
                parsed = parse_a1_ref(cell.attrib.get("r") or "")
                if parsed is None:
                    continue
                xf_id = int(cell.attrib.get("s") or "0")
                ctype = cell.attrib.get("t") or ""
                txt = ""
                if ctype == "s":
                    v_el = cell.find(f"{{{_SS_NS}}}v")
                    if v_el is not None and (v_el.text or "").isdigit():
                        si = int(v_el.text)
                        txt = shared_strings[si] if si < len(shared_strings) else ""
                elif ctype == "inlineStr":
                    is_el = cell.find(f"{{{_SS_NS}}}is")
                    if is_el is not None:
                        txt = "".join(t.text or "" for t in is_el.iter(f"{{{_SS_NS}}}t"))
                else:
                    v_el = cell.find(f"{{{_SS_NS}}}v")
                    if v_el is not None and v_el.text is not None:
                        txt = v_el.text

                f_el = cell.find(f"{{{_SS_NS}}}f")
                has_agg = bool(f_el is not None and _AGG_FORMULA_RE.search(f_el.text or ""))
                cells_info.append(
                    (
                        parsed[0],
                        txt.strip(),
                        xf_id in bold_xfs,
                        xf_id in total_border_xfs,
                        has_agg,
                        indent_by_xf.get(xf_id, 0),
                    )
                )

            if cells_info:
                row_map[r_idx] = {"outline_level": outline, "cells": cells_info}

        if row_map:
            out[sname] = row_map
    return out


def classify_table_row_roles(
    sheet_signals: dict[int, dict[str, Any]] | None,
    address: str,
    *,
    header_rows_hint: int = 1,
) -> list[dict[str, Any]]:
    """Return non-detail row-role annotations (`header`, `group`, `subtotal`, `grand_total`) in `address`."""
    if not sheet_signals or not address:
        return []
    bounds = parse_a1_range(address)
    if bounds is None:
        return []
    c0, r0, c1, r1 = bounds
    if r1 - r0 < 1:
        return []

    roles: list[dict[str, Any]] = []
    header_end = min(r1, r0 + max(1, header_rows_hint) - 1)

    for r_idx in range(r0, r1 + 1):
        sig = sheet_signals.get(r_idx)
        if not sig:
            continue
        in_range = [c for c in sig["cells"] if c0 <= c[0] <= c1 and (c[1] or c[4])]
        if not in_range:
            continue

        outline = int(sig.get("outline_level") or 0)
        first_txt = in_range[0][1]
        all_bold = all(c[2] for c in in_range)
        any_total_border = any(c[3] for c in in_range)
        any_agg = any(c[4] for c in in_range)
        min_indent = min((c[5] for c in in_range), default=0)
        depth = max(outline, min_indent)

        role = "detail"
        if r_idx <= header_end:
            role = "header"
        elif _GRAND_TOTAL_RE.search(first_txt) and (any_agg or all_bold or any_total_border or r_idx == r1):
            role = "grand_total"
        elif _SUBTOTAL_RE.search(first_txt) and (any_agg or all_bold or any_total_border):
            role = "subtotal"
        elif any_agg and (all_bold or any_total_border) and r_idx == r1:
            role = "grand_total"
        elif any_agg and (all_bold or any_total_border):
            role = "subtotal"
        elif len(in_range) == 1 and all_bold and not any_agg and r_idx < r1:
            role = "group"

        if role != "detail" or depth > 0:
            rec: dict[str, Any] = {"row": r_idx, "role": role}
            if depth > 0:
                rec["depth"] = depth
            if first_txt:
                rec["label"] = first_txt[:80]
            roles.append(rec)

    return roles
