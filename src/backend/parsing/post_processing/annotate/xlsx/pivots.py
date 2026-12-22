"""XLSX PivotTable & PivotCache extraction linking pivot blocks back to source ranges."""

from __future__ import annotations

import xml.etree.ElementTree as ET
import zipfile
from typing import Any

from backend.parsing.post_processing.annotate.xlsx.location import parse_a1_range

_SS_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _resolve_rel_path(base_dir: str, target: str) -> str:
    t = target.lstrip("/")
    if t.startswith("../"):
        parts = base_dir.rstrip("/").split("/")
        while t.startswith("../") and parts:
            parts.pop()
            t = t[3:]
        return "/".join(parts + [t]) if parts else t
    if t.startswith("xl/"):
        return t
    return f"{base_dir.rstrip('/')}/{t}"


def _ranges_overlap(a: str, b: str) -> bool:
    ba = parse_a1_range(a)
    bb = parse_a1_range(b)
    if ba is None or bb is None:
        return False
    return not (ba[2] < bb[0] or bb[2] < ba[0] or ba[3] < bb[1] or bb[3] < ba[1])


def _load_pivot_caches(zin: zipfile.ZipFile) -> dict[str, dict[str, Any]]:
    """Map `pivotCacheDefinition` XML path -> `{source_sheet, source_address, source_name, fields}`."""
    names = set(zin.namelist())
    caches: dict[str, dict[str, Any]] = {}
    for path in sorted(n for n in names if n.startswith("xl/pivotCache/pivotCacheDefinition") and n.endswith(".xml")):
        try:
            root = ET.fromstring(zin.read(path))
        except Exception:
            continue
        source_sheet = None
        source_address = None
        source_name = None
        source_kind = None
        cs = root.find(f"{{{_SS_NS}}}cacheSource")
        if cs is not None:
            source_kind = cs.attrib.get("type")
            ws_src = cs.find(f"{{{_SS_NS}}}worksheetSource")
            if ws_src is not None:
                source_sheet = ws_src.attrib.get("sheet")
                source_address = (ws_src.attrib.get("ref") or "").strip().upper() or None
                source_name = ws_src.attrib.get("name") or None
        fields: list[str] = []
        cf_el = root.find(f"{{{_SS_NS}}}cacheFields")
        if cf_el is not None:
            for f in cf_el.findall(f"{{{_SS_NS}}}cacheField"):
                fields.append(f.attrib.get("name") or "")
        caches[path] = {
            "source_kind": source_kind,
            "source_sheet": source_sheet,
            "source_address": source_address,
            "source_name": source_name,
            "fields": fields,
        }
    return caches


def extract_xlsx_pivots(zin: zipfile.ZipFile) -> dict[str, Any]:
    """Extract all PivotTables per sheet with their axis fields and PivotCache source bounds."""
    names = set(zin.namelist())
    if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
        return {"pivots": [], "by_sheet": {}}

    caches = _load_pivot_caches(zin)
    rels_root = ET.fromstring(zin.read("xl/_rels/workbook.xml.rels"))
    rid_to_path: dict[str, str] = {}
    for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
        rid = rel.attrib.get("Id") or ""
        target = (rel.attrib.get("Target") or "").lstrip("/")
        if rid and target:
            rid_to_path[rid] = target if target.startswith("xl/") else f"xl/{target}"

    wb_root = ET.fromstring(zin.read("xl/workbook.xml"))
    all_pivots: list[dict[str, Any]] = []
    by_sheet: dict[str, list[dict[str, Any]]] = {}

    for sh in wb_root.findall(f".//{{{_SS_NS}}}sheet"):
        sname = sh.attrib.get("name") or ""
        rid = sh.attrib.get(f"{{{_REL_NS}}}id") or ""
        ws_path = rid_to_path.get(rid, "")
        if not sname or ws_path not in names:
            continue

        sheet_file = ws_path.rsplit("/", 1)[-1]
        rels_path = f"xl/worksheets/_rels/{sheet_file}.rels"
        if rels_path not in names:
            continue

        try:
            rroot = ET.fromstring(zin.read(rels_path))
        except Exception:
            continue

        for rel in rroot.findall(f"{{{_PKG_REL_NS}}}Relationship"):
            rtype = (rel.attrib.get("Type") or "").lower()
            target = (rel.attrib.get("Target") or "").strip()
            if not rtype.endswith("/relationships/pivottable") or not target:
                continue
            pt_path = _resolve_rel_path("xl/worksheets", target)
            if pt_path not in names:
                continue

            try:
                pt_root = ET.fromstring(zin.read(pt_path))
            except Exception:
                continue

            loc_el = pt_root.find(f"{{{_SS_NS}}}location")
            address = (loc_el.attrib.get("ref") or "").strip().upper() if loc_el is not None else ""

            # Resolve linked pivotCacheDefinition via pivotTable's .rels
            pt_file = pt_path.rsplit("/", 1)[-1]
            pt_rels_path = f"xl/pivotTables/_rels/{pt_file}.rels"
            cache_info: dict[str, Any] = {}
            if pt_rels_path in names:
                try:
                    pr_root = ET.fromstring(zin.read(pt_rels_path))
                    for prel in pr_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
                        if (prel.attrib.get("Type") or "").lower().endswith("/relationships/pivotcachedefinition"):
                            cpath = _resolve_rel_path("xl/pivotTables", prel.attrib.get("Target") or "")
                            if cpath in caches:
                                cache_info = caches[cpath]
                                break
                except Exception:
                    pass

            cache_fields: list[str] = cache_info.get("fields") or []

            def _field_name(idx: int) -> str:
                if idx == -2:
                    return "Values"
                if 0 <= idx < len(cache_fields):
                    return cache_fields[idx]
                return f"field_{idx}"

            row_fields: list[str] = []
            col_fields: list[str] = []
            filter_fields: list[str] = []
            data_fields: list[dict[str, Any]] = []

            rf_el = pt_root.find(f"{{{_SS_NS}}}rowFields")
            if rf_el is not None:
                for f in rf_el.findall(f"{{{_SS_NS}}}field"):
                    x = int(f.attrib.get("x") or "-1")
                    row_fields.append(_field_name(x))

            cf_el = pt_root.find(f"{{{_SS_NS}}}colFields")
            if cf_el is not None:
                for f in cf_el.findall(f"{{{_SS_NS}}}field"):
                    x = int(f.attrib.get("x") or "-1")
                    col_fields.append(_field_name(x))

            pf_el = pt_root.find(f"{{{_SS_NS}}}pageFields")
            if pf_el is not None:
                for f in pf_el.findall(f"{{{_SS_NS}}}pageField"):
                    fld = int(f.attrib.get("fld") or "-1")
                    filter_fields.append(f.attrib.get("name") or _field_name(fld))

            df_el = pt_root.find(f"{{{_SS_NS}}}dataFields")
            if df_el is not None:
                for f in df_el.findall(f"{{{_SS_NS}}}dataField"):
                    fld = int(f.attrib.get("fld") or "-1")
                    data_fields.append(
                        {
                            "name": f.attrib.get("name") or _field_name(fld),
                            "field": _field_name(fld),
                            "aggregation": f.attrib.get("subtotal") or "sum",
                        }
                    )

            rec = {
                "sheet": sname,
                "name": pt_root.attrib.get("name") or "",
                "address": address,
                "row_fields": row_fields,
                "col_fields": col_fields,
                "filter_fields": filter_fields,
                "data_fields": data_fields,
                "row_grand_totals": pt_root.attrib.get("rowGrandTotals", "1") not in ("0", "false"),
                "col_grand_totals": pt_root.attrib.get("colGrandTotals", "1") not in ("0", "false"),
                "source_sheet": cache_info.get("source_sheet"),
                "source_address": cache_info.get("source_address"),
                "source_name": cache_info.get("source_name"),
            }
            all_pivots.append(rec)
            by_sheet.setdefault(sname, []).append(rec)

    return {"pivots": all_pivots, "by_sheet": by_sheet}


def pivot_in_range(sheet_pivots: list[dict[str, Any]] | None, address: str) -> dict[str, Any] | None:
    if not sheet_pivots or not address:
        return None
    for pv in sheet_pivots:
        if pv.get("address") and _ranges_overlap(pv["address"], address):
            return pv
    return None
