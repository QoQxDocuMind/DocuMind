"""Post-processing structure pass: overlap, figure noise, page furniture, tables, formulas, headings, captions, footnotes."""

from __future__ import annotations

from typing import Any

from backend.parsing.post_processing.structure.caption import link_captions
from backend.parsing.post_processing.structure.figure import filter_figure_noise
from backend.parsing.post_processing.structure.footnote import promote_footnotes
from backend.parsing.post_processing.structure.formula import merge_formula_numbers
from backend.parsing.post_processing.structure.furniture import (
    dedup_running_furniture,
    promote_unique_headers,
    reclassify_spurious_furniture,
)
from backend.parsing.post_processing.structure.heading import assign_heading_levels
from backend.parsing.post_processing.structure.overlap import dedup_figure_overlaps, dedup_paragraph_overlaps
from backend.parsing.post_processing.structure.table import merge_multipage_tables


def normalize_structure(
    blocks: list[dict[str, Any]],
    pages_meta: list[dict[str, Any]] | None = None,
    *,
    merge_tables: bool = True,
) -> list[dict[str, Any]]:
    """Run structural normalization passes on Unified Schema blocks and renumber sequentially."""
    blocks = dedup_figure_overlaps(blocks)
    blocks = dedup_paragraph_overlaps(blocks)
    blocks = filter_figure_noise(blocks, pages_meta=pages_meta)
    blocks = reclassify_spurious_furniture(blocks, pages_meta=pages_meta)
    blocks = promote_unique_headers(blocks)
    blocks = dedup_running_furniture(blocks)
    if merge_tables:
        blocks = merge_multipage_tables(blocks, pages_meta=pages_meta)
    blocks = merge_formula_numbers(blocks)
    blocks = assign_heading_levels(blocks)
    id_remap: dict[str, str] = {}
    for idx, blk in enumerate(blocks, start=1):
        old_id = str(blk.get("id") or "")
        new_id = f"b_{idx:04d}"
        if old_id:
            id_remap[old_id] = new_id
        blk["order"] = idx
        blk["id"] = new_id
    if id_remap:
        for blk in blocks:
            payload = blk.get("payload")
            if isinstance(payload, dict) and payload.get("parent_table_id"):
                mapped = id_remap.get(str(payload["parent_table_id"]))
                if mapped:
                    payload["parent_table_id"] = mapped
    blocks = link_captions(blocks, pages_meta=pages_meta)
    blocks = promote_footnotes(blocks, pages_meta=pages_meta)
    return blocks
