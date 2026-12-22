"""XLSX structural metadata extraction: validations, conditional formats, hyperlinks, tables, panes, date system."""

from __future__ import annotations

import xml.etree.ElementTree as ET
import zipfile
from typing import Any

from backend.parsing.post_processing.annotate.xlsx.formulas import _extract_refs
from backend.parsing.post_processing.annotate.xlsx.location import parse_a1_range

_SS_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _ranges_overlap(a: str, b: str) -> bool:
    ba = parse_a1_range(a)
    bb = parse_a1_range(b)
    if ba is None or bb is None:
        return False
    return not (ba[2] < bb[0] or bb[2] < ba[0] or ba[3] < bb[1] or bb[3] < ba[1])


def _any_sqref_overlaps(sqref: list[str], target_addr: str) -> bool:
    return any(_ranges_overlap(r, target_addr) for r in sqref)


def extract_xlsx_metadata(zin: zipfile.ZipFile) -> dict[str, Any]:
    """Extract workbook date_system and per-sheet validations, conditional formats, hyperlinks, tables, panes."""
    names = set(zin.namelist())
    if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
        return {"date_system": "1900", "by_sheet": {}}

    wb_root = ET.fromstring(zin.read("xl/workbook.xml"))
    wb_pr = wb_root.find(f"{{{_SS_NS}}}workbookPr")
    date_system = "1904" if (wb_pr is not None and wb_pr.attrib.get("date1904") in ("1", "true")) else "1900"

    rels_root = ET.fromstring(zin.read("xl/_rels/workbook.xml.rels"))
    rid_to_path: dict[str, str] = {}
    for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
        rid = rel.attrib.get("Id") or ""
        target = (rel.attrib.get("Target") or "").lstrip("/")
        if rid and target:
            rid_to_path[rid] = target if target.startswith("xl/") else f"xl/{target}"

    by_sheet: dict[str, dict[str, Any]] = {}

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

        sheet_file = ws_path.rsplit("/", 1)[-1]
        rels_path = f"xl/worksheets/_rels/{sheet_file}.rels"
        ws_rels: dict[str, tuple[str, str]] = {}
        if rels_path in names:
            try:
                rroot = ET.fromstring(zin.read(rels_path))
                for rel in rroot.findall(f"{{{_PKG_REL_NS}}}Relationship"):
                    ws_rels[rel.attrib.get("Id") or ""] = (
                        (rel.attrib.get("Type") or "").lower(),
                        (rel.attrib.get("Target") or "").strip(),
                    )
            except Exception:
                pass

        # 1. Freeze / split pane
        pane_info: dict[str, Any] | None = None
        pane_el = ws_root.find(f".//{{{_SS_NS}}}sheetView/{{{_SS_NS}}}pane")
        if pane_el is not None:
            pane_info = {
                "state": pane_el.attrib.get("state"),
                "top_left_cell": pane_el.attrib.get("topLeftCell"),
                "x_split": float(pane_el.attrib["xSplit"]) if pane_el.attrib.get("xSplit") else None,
                "y_split": float(pane_el.attrib["ySplit"]) if pane_el.attrib.get("ySplit") else None,
            }

        # 2. Data Validations
        validations: list[dict[str, Any]] = []
        dvs_el = ws_root.find(f"{{{_SS_NS}}}dataValidations")
        if dvs_el is not None:
            for dv in dvs_el.findall(f"{{{_SS_NS}}}dataValidation"):
                sqref = [r.strip().upper() for r in (dv.attrib.get("sqref") or "").split() if r.strip()]
                f1 = (dv.findtext(f"{{{_SS_NS}}}formula1") or "").strip()
                f2 = (dv.findtext(f"{{{_SS_NS}}}formula2") or "").strip()
                formulas = [f for f in (f1, f2) if f]
                if sqref:
                    refs: list[str] = []
                    for f_expr in formulas:
                        for r_tok in _extract_refs(f_expr):
                            if r_tok not in refs:
                                refs.append(r_tok)
                    rec_dv: dict[str, Any] = {
                        "ranges": sqref,
                        "type": dv.attrib.get("type"),
                        "operator": dv.attrib.get("operator"),
                        "formulas": formulas,
                    }
                    if refs:
                        rec_dv["refs"] = refs
                    validations.append(rec_dv)

        # 3. Conditional Formatting
        cond_formats: list[dict[str, Any]] = []
        for cf in ws_root.findall(f"{{{_SS_NS}}}conditionalFormatting"):
            sqref = [r.strip().upper() for r in (cf.attrib.get("sqref") or "").split() if r.strip()]
            rules: list[dict[str, Any]] = []
            for r_el in cf.findall(f"{{{_SS_NS}}}cfRule"):
                r_formulas = [(f.text or "").strip() for f in r_el.findall(f"{{{_SS_NS}}}formula") if (f.text or "").strip()]
                r_refs: list[str] = []
                for f_expr in r_formulas:
                    for r_tok in _extract_refs(f_expr):
                        if r_tok not in r_refs:
                            r_refs.append(r_tok)
                rule_rec: dict[str, Any] = {
                    "type": r_el.attrib.get("type"),
                    "operator": r_el.attrib.get("operator"),
                    "formulas": r_formulas,
                }
                if r_refs:
                    rule_rec["refs"] = r_refs
                rules.append(rule_rec)
            if sqref and rules:
                cond_formats.append({"ranges": sqref, "rules": rules})

        # 4. Hyperlinks (ignoring any documind.local probe URIs)
        hyperlinks: list[dict[str, Any]] = []
        hls_el = ws_root.find(f"{{{_SS_NS}}}hyperlinks")
        if hls_el is not None:
            for hl in hls_el.findall(f"{{{_SS_NS}}}hyperlink"):
                href_ref = (hl.attrib.get("ref") or "").strip().upper()
                hl_rid = hl.attrib.get(f"{{{_REL_NS}}}id") or ""
                location = (hl.attrib.get("location") or "").strip() or None
                display = (hl.attrib.get("display") or "").strip() or None
                target = ws_rels.get(hl_rid, ("", ""))[1] if hl_rid else None
                if target and target.startswith("https://documind.local/"):
                    continue
                if href_ref and (target or location):
                    hyperlinks.append(
                        {
                            "address": href_ref,
                            "target": target,
                            "location": location,
                            "display": display,
                        }
                    )

        # 5. Native Excel Tables (`xl/tables/table*.xml`)
        native_tables: list[dict[str, Any]] = []
        for _, (rtype, target) in ws_rels.items():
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
            tcols = [
                c.attrib.get("name") or ""
                for c in (troot.find(f"{{{_SS_NS}}}tableColumns") or ())
                if c.tag == f"{{{_SS_NS}}}tableColumn"
            ]
            native_tables.append(
                {
                    "name": troot.attrib.get("displayName") or troot.attrib.get("name") or "",
                    "address": (troot.attrib.get("ref") or "").strip().upper(),
                    "header_rows": int(troot.attrib.get("headerRowCount") or "1"),
                    "totals_rows": int(troot.attrib.get("totalsRowCount") or "0"),
                    "columns": tcols,
                }
            )

        if pane_info or validations or cond_formats or hyperlinks or native_tables:
            by_sheet[sname] = {
                "pane": pane_info,
                "validations": validations,
                "conditional_formats": cond_formats,
                "hyperlinks": hyperlinks,
                "native_tables": native_tables,
            }

    return {
        "date_system": date_system,
        "by_sheet": by_sheet,
    }


def metadata_in_range(
    sheet_meta: dict[str, Any] | None,
    address: str,
) -> dict[str, Any]:
    """Filter sheet metadata (validations, conditional formats, hyperlinks, native tables) to A1 `address`."""
    if not sheet_meta or not address:
        return {}
    out: dict[str, Any] = {}
    vals = [v for v in (sheet_meta.get("validations") or []) if _any_sqref_overlaps(v["ranges"], address)]
    if vals:
        out["validations"] = vals
    cfs = [c for c in (sheet_meta.get("conditional_formats") or []) if _any_sqref_overlaps(c["ranges"], address)]
    if cfs:
        out["conditional_formats"] = cfs
    hls = [h for h in (sheet_meta.get("hyperlinks") or []) if _ranges_overlap(h["address"], address)]
    if hls:
        out["hyperlinks"] = hls
    ntbls = [t for t in (sheet_meta.get("native_tables") or []) if t.get("address") and _ranges_overlap(t["address"], address)]
    if ntbls:
        out["native_tables"] = ntbls
    return out
