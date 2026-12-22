"""XLSX formula extraction, error audit, static dependency references, and lineage notes.

Pure-stdlib OOXML reader (`zipfile` + `xml.etree.ElementTree`) covering:
  - Cell formulas, shared formulas, array/CSE & dynamic spill formulas
  - Structured Excel Table calculated-column & totals-row formulas (`xl/tables/table*.xml`)
  - Workbook & sheet-scoped `definedNames` (Named Ranges) and external workbook links
  - Formula error flags (`#REF!`, `#DIV/0!`, `#VALUE!`, `#NAME?`, `#N/A`, `#NUM!`, `#NULL!`)
  - Missing cached values (`stale_or_missing_cache`) and concise static lineage references
"""

from __future__ import annotations

import re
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

_EXCEL_ERRORS = {"#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!", "#NULL!", "#SPILL!", "#CALC!"}

# Matches cross-sheet or same-sheet A1 refs/ranges, e.g. `'Sheet 1'!$A$1:$B$5`, `Sheet2!C4`, `B2:E2`
_REF_TOKEN_RE = re.compile(
    r"(?:(?:\[\d+\])?(?:'[^']+'|[A-Za-z0-9_.\-]+)!)?"
    r"\$?[A-Z]{1,3}\$?\d{1,7}(?::\$?[A-Z]{1,3}\$?\d{1,7})?"
)
_EXTERNAL_REF_RE = re.compile(r"\[\d+\]")
_CELL_SHIFT_RE = re.compile(r"(\$?)([A-Z]{1,3})(\$?)(\d{1,7})")


def _shift_formula_refs(formula: str, col_delta: int, row_delta: int) -> str:
    """Shift relative A1 cell references in a shared master formula by `(col_delta, row_delta)`."""
    if col_delta == 0 and row_delta == 0:
        return formula

    def _repl(m: re.Match[str]) -> str:
        c_abs, c_let, r_abs, r_num = m.group(1), m.group(2), m.group(3), m.group(4)
        parsed = parse_a1_ref(f"{c_let}{r_num}")
        if parsed is None:
            return m.group(0)
        c_idx, r_idx = parsed
        new_c = c_idx if c_abs else max(1, c_idx + col_delta)
        new_r = r_idx if r_abs else max(1, r_idx + row_delta)
        return f"{c_abs}{col_idx_to_letters(new_c)}{r_abs}{new_r}"

    return _CELL_SHIFT_RE.sub(_repl, formula)


def _extract_refs(formula: str) -> list[str]:
    """Extract unique A1 reference tokens from a formula expression (stripping string literals)."""
    no_strings = re.sub(r'"[^"]*"', "", formula)
    seen: list[str] = []
    for tok in _REF_TOKEN_RE.findall(no_strings):
        clean = tok.replace("$", "")
        if clean not in seen:
            seen.append(clean)
    return seen


def _sheet_map(zin: zipfile.ZipFile) -> list[tuple[str, str, str]]:
    """Return `[(sheet_name, ws_path, state), ...]` in workbook order."""
    names = set(zin.namelist())
    if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
        return []
    rels_root = ET.fromstring(zin.read("xl/_rels/workbook.xml.rels"))
    rid_to_path: dict[str, str] = {}
    for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
        rid = rel.attrib.get("Id") or ""
        target = (rel.attrib.get("Target") or "").lstrip("/")
        if rid and target:
            rid_to_path[rid] = target if target.startswith("xl/") else f"xl/{target}"

    wb_root = ET.fromstring(zin.read("xl/workbook.xml"))
    sheets: list[tuple[str, str, str]] = []
    for sh in wb_root.findall(f".//{{{_SS_NS}}}sheet"):
        sname = sh.attrib.get("name") or ""
        rid = sh.attrib.get(f"{{{_REL_NS}}}id") or ""
        state = sh.attrib.get("state") or "visible"
        ws_path = rid_to_path.get(rid, "")
        if sname and ws_path in names:
            sheets.append((sname, ws_path, state))
    return sheets


def _extract_workbook_names_and_links(zin: zipfile.ZipFile, sheet_names: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    names = set(zin.namelist())
    defined_names: list[dict[str, Any]] = []
    external_links: list[dict[str, Any]] = []

    if "xl/workbook.xml" in names:
        wb_root = ET.fromstring(zin.read("xl/workbook.xml"))
        dn_el = wb_root.find(f"{{{_SS_NS}}}definedNames")
        if dn_el is not None:
            for dn in dn_el.findall(f"{{{_SS_NS}}}definedName"):
                dname = (dn.attrib.get("name") or "").strip()
                expr = (dn.text or "").strip()
                if not dname or dname.lower().startswith("_xlnm."):
                    continue
                local_id = dn.attrib.get("localSheetId")
                scope_sheet = None
                if local_id is not None and local_id.isdigit():
                    idx = int(local_id)
                    if 0 <= idx < len(sheet_names):
                        scope_sheet = sheet_names[idx]
                defined_names.append(
                    {
                        "name": dname,
                        "expression": expr,
                        "sheet": scope_sheet,
                        "refs": _extract_refs(expr),
                    }
                )

    for rel_path in sorted(n for n in names if n.startswith("xl/externalLinks/_rels/") and n.endswith(".rels")):
        try:
            rroot = ET.fromstring(zin.read(rel_path))
            for rel in rroot.findall(f"{{{_PKG_REL_NS}}}Relationship"):
                target = (rel.attrib.get("Target") or "").strip()
                if target:
                    external_links.append(
                        {
                            "part": rel_path,
                            "target": target,
                            "external": (rel.attrib.get("TargetMode") or "").lower() == "external",
                        }
                    )
        except Exception:
            continue

    return defined_names, external_links


def _extract_table_formulas(zin: zipfile.ZipFile, ws_path: str) -> list[dict[str, Any]]:
    """Extract structured table calculated-column & totals-row formulas linked to `ws_path`."""
    names = set(zin.namelist())
    sheet_file = ws_path.rsplit("/", 1)[-1]
    rels_path = f"xl/worksheets/_rels/{sheet_file}.rels"
    if rels_path not in names:
        return []

    out: list[dict[str, Any]] = []
    try:
        rels_root = ET.fromstring(zin.read(rels_path))
    except Exception:
        return []

    for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
        rtype = (rel.attrib.get("Type") or "").lower()
        target = (rel.attrib.get("Target") or "").strip()
        if not rtype.endswith("/relationships/table") or not target:
            continue
        tpath = target.lstrip("/")
        if tpath.startswith("../"):
            tpath = "xl/" + tpath[3:]
        elif not tpath.startswith("xl/"):
            tpath = "xl/worksheets/" + tpath
        if tpath not in names:
            continue

        try:
            troot = ET.fromstring(zin.read(tpath))
        except Exception:
            continue
        tname = troot.attrib.get("displayName") or troot.attrib.get("name") or ""
        tref = (troot.attrib.get("ref") or "").strip().upper()
        tcols_el = troot.find(f"{{{_SS_NS}}}tableColumns")
        if tcols_el is None:
            continue
        for col_el in tcols_el.findall(f"{{{_SS_NS}}}tableColumn"):
            cname = col_el.attrib.get("name") or ""
            calc_el = col_el.find(f"{{{_SS_NS}}}calculatedColumnFormula")
            tot_el = col_el.find(f"{{{_SS_NS}}}totalsRowFormula")
            if calc_el is not None and (calc_el.text or "").strip():
                expr = (calc_el.text or "").strip()
                out.append(
                    {
                        "kind": "table_calculated_column",
                        "table_name": tname,
                        "table_ref": tref,
                        "column": cname,
                        "formula": expr if expr.startswith("=") else f"={expr}",
                    }
                )
            if tot_el is not None and (tot_el.text or "").strip():
                expr = (tot_el.text or "").strip()
                out.append(
                    {
                        "kind": "table_totals_row",
                        "table_name": tname,
                        "table_ref": tref,
                        "column": cname,
                        "formula": expr if expr.startswith("=") else f"={expr}",
                    }
                )
    return out


def extract_xlsx_formulas(zin: zipfile.ZipFile) -> dict[str, Any]:
    """Extract all formulas, errors, lineage refs, defined names, and external links from an open `.xlsx`."""
    sheets = _sheet_map(zin)
    sheet_names = [s[0] for s in sheets]
    defined_names, external_links = _extract_workbook_names_and_links(zin, sheet_names)

    by_sheet: dict[str, list[dict[str, Any]]] = {}
    table_formulas_by_sheet: dict[str, list[dict[str, Any]]] = {}
    total_formulas = 0
    error_count = 0
    missing_cache_count = 0

    for sname, ws_path, _ in sheets:
        t_forms = _extract_table_formulas(zin, ws_path)
        if t_forms:
            table_formulas_by_sheet[sname] = t_forms

        try:
            ws_root = ET.fromstring(zin.read(ws_path))
        except Exception:
            continue

        # Pass 1: collect shared formula masters (`si -> (origin_col, origin_row, formula_text)`)
        shared_masters: dict[str, tuple[int, int, str]] = {}
        sd = ws_root.find(f"{{{_SS_NS}}}sheetData")
        if sd is None:
            continue

        for cell in sd.iter(f"{{{_SS_NS}}}c"):
            f_el = cell.find(f"{{{_SS_NS}}}f")
            if f_el is None:
                continue
            if f_el.attrib.get("t") == "shared" and (f_el.text or "").strip():
                si = f_el.attrib.get("si")
                parsed = parse_a1_ref(cell.attrib.get("r") or "")
                if si is not None and parsed is not None:
                    shared_masters[si] = (parsed[0], parsed[1], (f_el.text or "").strip())

        # Pass 2: build normalized formula records
        sheet_records: list[dict[str, Any]] = []
        for cell in sd.iter(f"{{{_SS_NS}}}c"):
            f_el = cell.find(f"{{{_SS_NS}}}f")
            if f_el is None:
                continue
            cell_ref = (cell.attrib.get("r") or "").strip().upper()
            parsed = parse_a1_ref(cell_ref)
            if parsed is None:
                continue

            f_type = (f_el.attrib.get("t") or "normal").strip().lower()
            raw_expr = (f_el.text or "").strip()
            if f_type == "shared" and not raw_expr:
                si = f_el.attrib.get("si")
                if si in shared_masters:
                    m_col, m_row, m_expr = shared_masters[si]
                    raw_expr = _shift_formula_refs(m_expr, parsed[0] - m_col, parsed[1] - m_row)

            if not raw_expr:
                continue

            formula_str = raw_expr if raw_expr.startswith("=") else f"={raw_expr}"
            v_el = cell.find(f"{{{_SS_NS}}}v")
            cached_val = v_el.text if (v_el is not None and v_el.text is not None) else None
            ctype = cell.attrib.get("t") or ""

            err_flag: str | None = None
            if ctype == "e" or (cached_val is not None and cached_val.strip().upper() in _EXCEL_ERRORS):
                err_flag = (cached_val or "#ERROR!").strip().upper()
                error_count += 1

            missing_cache = cached_val is None
            if missing_cache:
                missing_cache_count += 1

            refs = _extract_refs(raw_expr)
            has_external = bool(_EXTERNAL_REF_RE.search(raw_expr))

            rec: dict[str, Any] = {
                "cell": cell_ref,
                "formula": formula_str,
                "kind": f_type,
                "cached_value": cached_val,
                "refs": refs,
            }
            if f_el.attrib.get("ref"):
                rec["formula_range"] = f_el.attrib["ref"].upper()
            if err_flag:
                rec["error"] = err_flag
            if missing_cache:
                rec["missing_cache"] = True
            if has_external:
                rec["external_ref"] = True

            sheet_records.append(rec)
            total_formulas += 1

        if sheet_records:
            by_sheet[sname] = sheet_records

    return {
        "by_sheet": by_sheet,
        "table_formulas_by_sheet": table_formulas_by_sheet,
        "defined_names": defined_names,
        "external_links": external_links,
        "summary": {
            "total_formulas": total_formulas,
            "error_count": error_count,
            "missing_cache_count": missing_cache_count,
            "defined_names_count": len(defined_names),
            "external_links_count": len(external_links),
        },
    }


def formulas_in_range(
    sheet_formulas: list[dict[str, Any]],
    address: str,
) -> list[dict[str, Any]]:
    """Filter `sheet_formulas` to those whose `cell` lies within 1-based inclusive A1 `address`."""
    bounds = parse_a1_range(address)
    if bounds is None or not sheet_formulas:
        return []
    c0, r0, c1, r1 = bounds
    matched: list[dict[str, Any]] = []
    for rec in sheet_formulas:
        p = parse_a1_ref(rec.get("cell") or "")
        if p is not None and c0 <= p[0] <= c1 and r0 <= p[1] <= r1:
            matched.append(rec)
    return matched


def summarize_table_formulas(
    formulas: list[dict[str, Any]],
    *,
    max_items: int = 12,
) -> list[str]:
    """Build concise, human/RAG-readable formula & cache-audit notes for a table block."""
    if not formulas:
        return []

    notes: list[str] = []
    # 1. Always surface stale_cache and formula errors first
    for rec in formulas:
        status = rec.get("recalc_status")
        cell = rec.get("cell") or ""
        expr = rec.get("formula") or ""
        if status == "stale_cache":
            notes.append(
                f"{cell} ({expr}): stale cache (cached={rec.get('cached_value')}, computed={rec.get('computed_value')})"
            )
        elif status == "error" or rec.get("error"):
            err = rec.get("error") or rec.get("computed_value") or "#ERROR!"
            notes.append(f"{cell} ({expr}): error {err}")

    # 2. Group normal formulas by column + normalized pattern (replacing row digits with '#')
    col_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for rec in formulas:
        if rec.get("recalc_status") in ("stale_cache", "error") or rec.get("error"):
            continue
        cell = rec.get("cell") or ""
        m = re.match(r"^([A-Z]+)(\d+)$", cell)
        col_let = m.group(1) if m else ""
        pat = re.sub(r"\d+", "#", rec.get("formula") or "")
        col_groups.setdefault((col_let, pat), []).append(rec)

    for (col_let, _), grp in col_groups.items():
        if len(notes) >= max_items:
            break
        if len(grp) == 1:
            r0 = grp[0]
            val_part = f" = {r0['computed_value']}" if r0.get("computed_value") is not None else ""
            notes.append(f"{r0['cell']}: `{r0['formula']}`{val_part}")
        else:
            first_c = grp[0]["cell"]
            last_c = grp[-1]["cell"]
            notes.append(f"{first_c}..{last_c} ({len(grp)} cells in col {col_let}): e.g. `{grp[0]['formula']}`")

    return notes[:max_items]
