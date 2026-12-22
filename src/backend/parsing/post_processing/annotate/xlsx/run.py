"""Unified entry point for `post_processing/annotate/xlsx` (Mức 1 + Mức 2).

Runs a single-pass stdlib OOXML inspection over the original `.xlsx` file and attaches
workbook-level & block-level annotations (anchored by `provenance.location`):
  - Mức 1: Formulas + lineage/error audit, Hidden sheets/rows/cols + outline, Metadata
           (validations, conditional formatting, hyperlinks, native tables, panes, date system)
  - Mức 2: PivotTables + PivotCache source links, Table RowRoles, Form Controls & embedded Visio
"""

from __future__ import annotations

import json
import logging
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from backend.parsing.post_processing.annotate.xlsx.controls import (
    controls_in_range,
    extract_xlsx_controls_and_visio,
)
from backend.parsing.post_processing.annotate.xlsx.formulas import (
    extract_xlsx_formulas,
    formulas_in_range,
    summarize_table_formulas,
)
from backend.parsing.post_processing.annotate.xlsx.hidden import (
    extract_xlsx_hidden_and_outline,
    hidden_info_in_range,
)
from backend.parsing.post_processing.annotate.xlsx.links import (
    extract_xlsx_charts,
    link_xlsx_blocks,
)
from backend.parsing.post_processing.annotate.xlsx.location import (
    load_xlsx_sheet_occupancy_from_zip,
    trim_table_sheet_location,
)
from backend.parsing.post_processing.annotate.xlsx.metadata import (
    extract_xlsx_metadata,
    metadata_in_range,
)
from backend.parsing.post_processing.annotate.xlsx.pivots import (
    extract_xlsx_pivots,
    pivot_in_range,
)
from backend.parsing.post_processing.annotate.xlsx.recalc import recalculate_and_audit_formulas
from backend.parsing.post_processing.annotate.xlsx.table_roles import (
    build_sheet_row_signals,
    classify_table_row_roles,
)

logger = logging.getLogger(__name__)


def run_xlsx_annotate(
    unified_json_path: str | Path,
    *,
    source_path: str | Path | None = None,
    on_progress: Callable[[str, str, str], None] | None = None,
) -> dict[str, int]:
    """Enrich an XLSX `unified.json` in-place with native OOXML formulas, hidden data, pivots, roles & controls."""
    uj_path = Path(unified_json_path).resolve()
    src = Path(source_path).resolve() if source_path else None
    if src is None or not src.exists() or src.suffix.lower() != ".xlsx":
        return {"blocks_annotated": 0, "formulas": 0, "hidden_sheets": 0, "pivots": 0, "controls": 0}

    doc: dict[str, Any] = json.loads(uj_path.read_text(encoding="utf-8"))
    if (doc.get("document") or {}).get("source_format") != "xlsx":
        return {"blocks_annotated": 0, "formulas": 0, "hidden_sheets": 0, "pivots": 0, "controls": 0}

    try:
        with zipfile.ZipFile(src, "r") as zin:
            f_data = extract_xlsx_formulas(zin)
            m_data = extract_xlsx_metadata(zin)
            native_tables_by_sheet = {
                s: d["native_tables"]
                for s, d in m_data["by_sheet"].items()
                if d.get("native_tables")
            }
            recalculate_and_audit_formulas(zin, f_data, native_tables_by_sheet=native_tables_by_sheet)
            h_data = extract_xlsx_hidden_and_outline(zin)
            p_data = extract_xlsx_pivots(zin)
            row_signals = build_sheet_row_signals(zin)
            c_data = extract_xlsx_controls_and_visio(zin)
            ch_data = extract_xlsx_charts(zin)
            occ_by_sheet = load_xlsx_sheet_occupancy_from_zip(zin)
    except Exception as exc:
        logger.warning("XLSX annotate failed for %s: %s", src.name, exc, exc_info=True)
        if on_progress is not None:
            on_progress("post", "annotate", f"Warning: XLSX annotate skipped ({exc})")
        return {"blocks_annotated": 0, "formulas": 0, "hidden_sheets": 0, "pivots": 0, "controls": 0}

    # 1. Attach block-level annotations via `provenance.location` (SheetLocation A1 range)
    blocks_annotated = 0
    for blk in doc.get("blocks") or []:
        prov = blk.get("provenance") or {}
        loc = prov.get("location")
        if not isinstance(loc, dict) or loc.get("kind") != "sheet":
            continue
        sheet = str(loc.get("sheet") or "")
        addr = str(loc.get("address") or "")
        if not sheet or not addr:
            continue

        btype = str(blk.get("type") or "")
        if btype == "table":
            trimmed_loc = trim_table_sheet_location(loc, occ_by_sheet.get(sheet))
            if trimmed_loc is not None and trimmed_loc.get("address") != addr:
                prov["location"] = trimmed_loc
                addr = str(trimmed_loc["address"])
        ann: dict[str, Any] = {}

        # Mức 1: Formulas, Formula Notes, Hidden rows/cols, Structural metadata
        blk_formulas = formulas_in_range(f_data["by_sheet"].get(sheet) or [], addr)
        if blk_formulas:
            ann["formulas"] = blk_formulas
            f_notes = summarize_table_formulas(blk_formulas)
            if f_notes:
                ann["formula_notes"] = f_notes

        blk_hidden = hidden_info_in_range(h_data["by_sheet"].get(sheet), addr)
        if blk_hidden:
            ann.update(blk_hidden)

        blk_meta = metadata_in_range(m_data["by_sheet"].get(sheet), addr)
        if blk_meta:
            ann.update(blk_meta)

        # Mức 2: Pivots, Table RowRoles, Form Controls
        if btype == "table":
            pv = pivot_in_range(p_data["by_sheet"].get(sheet), addr)
            if pv is not None:
                ann["pivot"] = pv

            header_hint = 1
            for nt in blk_meta.get("native_tables") or []:
                if nt.get("header_rows"):
                    header_hint = max(header_hint, int(nt["header_rows"]))
            roles = classify_table_row_roles(row_signals.get(sheet), addr, header_rows_hint=header_hint)
            if roles:
                ann["row_roles"] = roles

        blk_ctrls = controls_in_range(c_data["controls_by_sheet"].get(sheet), addr)
        if blk_ctrls:
            ann["controls"] = blk_ctrls

        if ann:
            payload = blk.setdefault("payload", {})
            payload["xlsx_annotations"] = ann
            blocks_annotated += 1

    # 2. Attach workbook-level `document.xlsx_metadata`
    wb_meta: dict[str, Any] = {"date_system": m_data["date_system"]}
    if f_data["summary"]["total_formulas"] or f_data["defined_names"] or f_data["external_links"]:
        wb_meta["formula_summary"] = f_data["summary"]
    if f_data["defined_names"]:
        wb_meta["defined_names"] = f_data["defined_names"]
    if f_data["external_links"]:
        wb_meta["external_links"] = f_data["external_links"]
    if f_data["table_formulas_by_sheet"]:
        wb_meta["table_formulas"] = f_data["table_formulas_by_sheet"]
    if h_data["hidden_sheets"]:
        wb_meta["hidden_sheets"] = h_data["hidden_sheets"]

    panes = {s: d["pane"] for s, d in m_data["by_sheet"].items() if d.get("pane")}
    if panes:
        wb_meta["panes"] = panes
    if p_data["pivots"]:
        wb_meta["pivots"] = p_data["pivots"]
    all_controls = [c for clist in c_data["controls_by_sheet"].values() for c in clist]
    if all_controls:
        wb_meta["controls"] = all_controls
    if c_data["embedded_visio"]:
        wb_meta["embedded_visio"] = c_data["embedded_visio"]

    link_stats = link_xlsx_blocks(doc, ch_data, wb_meta)
    doc.setdefault("document", {})["xlsx_metadata"] = wb_meta
    uj_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")

    total_links = (
        link_stats["chart_links"]
        + link_stats["pivot_links"]
        + link_stats["formula_links"]
        + link_stats["control_links"]
        + link_stats["hyperlink_links"]
    )
    stats = {
        "blocks_annotated": blocks_annotated,
        "formulas": int(f_data["summary"]["total_formulas"]),
        "stale_cache": int(f_data["summary"].get("stale_cache_count", 0)),
        "filled_missing_cache": int(f_data["summary"].get("filled_missing_cache_count", 0)),
        "hidden_sheets": len(h_data["hidden_sheets"]),
        "pivots": len(p_data["pivots"]),
        "controls": len(all_controls),
        "embedded_visio": len(c_data["embedded_visio"]),
        **link_stats,
    }
    if on_progress is not None and (
        blocks_annotated
        or stats["formulas"]
        or stats["hidden_sheets"]
        or stats["pivots"]
        or stats["controls"]
        or stats["charts"]
    ):
        on_progress(
            "post",
            "annotate",
            f"Annotated XLSX metadata ({blocks_annotated} block(s), "
            f"formulas={stats['formulas']}, hidden_sheets={stats['hidden_sheets']}, "
            f"pivots={stats['pivots']}, controls={stats['controls']}, "
            f"charts={stats['charts']}, links={total_links})",
        )
    return stats
