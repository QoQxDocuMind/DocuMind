"""Docling JSON -> Unified Schema v1.0.0 converter."""

from __future__ import annotations

import base64
import html
import json
import re
from pathlib import Path
from typing import Any

from backend.parsing.parser.unify.utils import (
    _DOCLING_CAPTION_LABELS,
    _DOCLING_HEADING_LABELS,
    SCHEMA_VERSION,
    _make_block,
    _normalize_text,
    _update_heading_path,
    make_docx_location,
)
from backend.parsing.post_processing.render.formula import sanitize_latex
from backend.parsing.post_processing.annotate.xlsx.location import (
    extract_cell_markers,
    make_sheet_location,
    union_a1_addresses,
)

_XLSX_FLOAT_NOISE_RE = re.compile(r"^([+-]?\d+\.\d{10,})(%?)$")


def _clean_xlsx_float_noise(text: str) -> str:
    """Strip IEEE-754 binary64 float noise from raw Excel XML cell values (e.g. `142.80000000000001` -> `142.8`)."""
    if not text or "." not in text:
        return text
    m = _XLSX_FLOAT_NOISE_RE.match(text)
    if not m:
        return text
    num_s, suffix = m.group(1), m.group(2)
    frac = num_s.split(".", 1)[1]
    if "00000" not in frac and "99999" not in frac:
        return text
    try:
        from decimal import Decimal

        val = float(num_s)
        rounded = Decimal(f"{val:.12g}")
        out = format(rounded, "f")
        if "." in out:
            out = out.rstrip("0").rstrip(".")
        return out + suffix
    except Exception:
        return text


def _docling_table_to_html_md(
    table_item: dict[str, Any],
    *,
    is_xlsx: bool = False,
) -> tuple[str, str, bool, list[str]]:
    """Build semantic HTML (preserving `<th>`, `rowspan`, `colspan`) & Markdown from Docling `data.table_cells`."""
    data = table_item.get("data") or {}
    cells = data.get("table_cells") or []
    if not cells:
        return "", "", False, []

    max_r = max((c.get("end_row_offset_idx", 0) for c in cells), default=0)
    max_c = max((c.get("end_col_offset_idx", 0) for c in cells), default=0)
    if max_r == 0 or max_c == 0:
        return "", "", False, []

    has_merged = any(
        c.get("row_span", 1) > 1 or c.get("col_span", 1) > 1 for c in cells
    )
    grid: list[list[str]] = [["" for _ in range(max_c)] for _ in range(max_r)]
    cell_at: dict[tuple[int, int], dict[str, Any]] = {}
    covered: set[tuple[int, int]] = set()
    cell_refs: list[str] = []

    for c in cells:
        r0 = c.get("start_row_offset_idx", 0)
        c0 = c.get("start_col_offset_idx", 0)
        rs = max(1, int(c.get("row_span", 1) or 1))
        cs = max(1, int(c.get("col_span", 1) or 1))
        cleaned_txt, refs = extract_cell_markers((c.get("text") or "").replace("\r\n", "\n").replace("\r", "\n"))
        if refs:
            cell_refs.extend(refs)
        raw_txt = _normalize_text(cleaned_txt.strip())
        if is_xlsx:
            raw_txt = _clean_xlsx_float_noise(raw_txt)
        txt = html.escape(raw_txt).replace("\n", "<br/>")
        if 0 <= r0 < max_r and 0 <= c0 < max_c:
            cell_at[(r0, c0)] = c
            for dr in range(rs):
                for dc in range(cs):
                    rr, cc = r0 + dr, c0 + dc
                    if 0 <= rr < max_r and 0 <= cc < max_c:
                        grid[rr][cc] = txt
                        if dr > 0 or dc > 0:
                            covered.add((rr, cc))

    # Semantic HTML preserving real `column_header`/`row_header` -> <th> and `rowspan`/`colspan`
    html_rows = ["<table>"]
    for r_idx in range(max_r):
        parts: list[str] = []
        for c_idx in range(max_c):
            if (r_idx, c_idx) in covered:
                continue
            c = cell_at.get((r_idx, c_idx))
            if c is None:
                parts.append("<td></td>")
                continue
            tag = "th" if (c.get("column_header") or c.get("row_header")) else "td"
            attrs = ""
            rs = max(1, int(c.get("row_span", 1) or 1))
            cs = max(1, int(c.get("col_span", 1) or 1))
            if rs > 1:
                attrs += f' rowspan="{rs}"'
            if cs > 1:
                attrs += f' colspan="{cs}"'
            val = grid[r_idx][c_idx]
            parts.append(f"<{tag}{attrs}>{val}</{tag}>")
        html_rows.append(f"<tr>{''.join(parts)}</tr>")
    html_rows.append("</table>")

    # Flat Markdown fallback
    md_grid = [[value.replace("|", r"\|") for value in row] for row in grid]
    md_lines = [
        "| " + " | ".join(md_grid[0]) + " |",
        "| " + " | ".join(["---"] * max_c) + " |",
    ]
    for row in md_grid[1:]:
        md_lines.append("| " + " | ".join(row) + " |")

    return "".join(html_rows), "\n".join(md_lines), has_merged, cell_refs


def _save_data_uri(uri: str, out_dir: Path, stem: str) -> str:
    """Decode a `data:image/<ext>;base64,...` URI into `out_dir/imgs/` and return relative path."""
    if not uri.startswith("data:image/") or ";base64," not in uri:
        return ""
    header, b64 = uri.split(";base64,", 1)
    ext = header.split("/", 1)[1].split(";", 1)[0].lower()
    if ext == "jpeg":
        ext = "jpg"
    imgs_dir = out_dir / "imgs"
    imgs_dir.mkdir(parents=True, exist_ok=True)
    fname = f"{stem}.{ext}"
    (imgs_dir / fname).write_bytes(base64.b64decode(b64))
    return f"imgs/{fname}"


def from_docling(
    raw: dict[str, Any] | str | Path,
    *,
    source_file: str = "",
    source_format: str = "docx",
    sheet_name: str | None = None,
    red_flags: list[str] | tuple[str, ...] = (),
    output_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Convert Docling `export_to_dict()` JSON into Unified Schema v1.0.0."""
    doc = json.loads(Path(raw).read_text(encoding="utf-8")) if isinstance(raw, (str, Path)) else raw
    out_dir = Path(output_dir).resolve() if output_dir is not None else None

    ref_map: dict[str, dict[str, Any]] = {}
    for bucket in ("texts", "tables", "pictures", "groups"):
        for item in doc.get(bucket) or []:
            if "self_ref" in item:
                ref_map[item["self_ref"]] = item

    blocks: list[dict[str, Any]] = []
    heading_path: list[str] = [_normalize_text(sheet_name)] if sheet_name else []
    order = 0
    visited: set[str] = set()

    def _prov(item: dict[str, Any]) -> dict[str, Any]:
        prov_list = item.get("prov") or []
        p0 = prov_list[0] if prov_list else {}
        bbox_obj = p0.get("bbox")
        bbox = None
        # Docling's XLSX bbox uses Excel cell indices (col/row), not PDF coordinates — omit to avoid bogus UI overlays.
        if isinstance(bbox_obj, dict) and source_format != "xlsx":
            bbox = [bbox_obj.get("l", 0), bbox_obj.get("t", 0), bbox_obj.get("r", 0), bbox_obj.get("b", 0)]
        return {
            "page_no": p0.get("page_no"),
            "page_end": None,
            "bbox": bbox,
            "source_backend": "xml_docling",
            "source_label": item.get("label", ""),
            "source_id": item.get("self_ref", ""),
        }

    def _format_docling_text(item: dict[str, Any], txt: str, *, allow_emphasis: bool = True) -> str:
        if not txt or not allow_emphasis:
            return txt
        fmt = item.get("formatting") or {}
        out = txt
        if fmt.get("strikethrough") and "⟦DEL⟧" not in out and "~~" not in out:
            out = f"~~{out}~~"
        bold = bool(fmt.get("bold"))
        italic = bool(fmt.get("italic"))
        if bold and italic:
            out = f"***{out}***"
        elif bold:
            out = f"**{out}**"
        elif italic:
            out = f"*{out}*"
        link = item.get("hyperlink")
        if isinstance(link, str) and link.strip() and not out.startswith("["):
            out = f"[{out}]({link.strip()})"
        return out

    def _join_inline_parts(parts: list[str]) -> str:
        out = ""
        for p in parts:
            if not p:
                continue
            if not out:
                out = p
            elif out[-1] in ("：", "。", "、", "（", "「", "『", "【") or p[0] in ("。", "、", "：", "）", "」", "』", "】"):
                out += p
            else:
                out += f" {p}"
        return out

    def _attach_xlsx_location(prov: dict[str, Any], refs: list[str]) -> dict[str, Any]:
        if source_format != "xlsx" or not refs:
            return prov
        addr = union_a1_addresses(refs)
        cur_sheet = heading_path[0] if heading_path else (sheet_name or "")
        if addr and cur_sheet:
            prov["location"] = make_sheet_location(cur_sheet, addr)
        return prov

    def _extract_group_text(
        group_item: dict[str, Any],
        _seen: set[str] | None = None,
        *,
        allow_emphasis: bool = True,
        refs_out: list[str] | None = None,
    ) -> str:
        seen = _seen if _seen is not None else set()
        parts: list[str] = []
        for ch in group_item.get("children") or []:
            ref = ch.get("$ref", "")
            if not ref or ref in seen:
                continue
            seen.add(ref)
            target = ref_map.get(ref)
            if not target:
                continue
            if ref.startswith("#/groups/"):
                if target.get("label") == "list":
                    continue
                sub = _extract_group_text(target, seen, allow_emphasis=allow_emphasis, refs_out=refs_out)
                if sub:
                    parts.append(sub)
            elif ref.startswith("#/texts/"):
                cleaned_raw, refs = extract_cell_markers(target.get("text") or target.get("orig") or "")
                if refs and refs_out is not None:
                    refs_out.extend(refs)
                txt = _normalize_text(cleaned_raw.strip())
                if not txt and target.get("children"):
                    txt = _extract_group_text(target, seen, allow_emphasis=allow_emphasis, refs_out=refs_out)
                else:
                    txt = _format_docling_text(target, txt, allow_emphasis=allow_emphasis)
                if txt:
                    parts.append(txt)
        return _join_inline_parts(parts)

    def _group_has_only_text(group_item: dict[str, Any], _seen: set[str] | None = None) -> bool:
        seen = _seen if _seen is not None else set()
        for ch in group_item.get("children") or []:
            ref = ch.get("$ref", "")
            if not ref or ref in seen:
                continue
            seen.add(ref)
            if ref.startswith("#/texts/"):
                continue
            if ref.startswith("#/groups/"):
                target = ref_map.get(ref)
                if target and target.get("label") in ("inline", "unspecified") and _group_has_only_text(target, seen):
                    continue
            return False
        return True

    def _first_group_prov(group_item: dict[str, Any]) -> dict[str, Any]:
        prov = _prov(group_item)
        if prov.get("page_no") is not None or prov.get("bbox") is not None:
            return prov
        for ch in group_item.get("children") or []:
            target = ref_map.get(ch.get("$ref", ""))
            if target:
                cprov = _prov(target)
                if cprov.get("page_no") is not None or cprov.get("bbox") is not None:
                    cprov["source_id"] = group_item.get("self_ref", "") or cprov.get("source_id", "")
                    return cprov
        return prov

    def _first_group_child_label(group_item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        for ch in group_item.get("children") or []:
            target = ref_map.get(ch.get("$ref", ""))
            if target and (target.get("label") or "") not in ("", "inline", "unspecified"):
                return target.get("label", ""), target
        return "", group_item

    def _is_target_enumerated(target: dict[str, Any]) -> bool:
        if target.get("enumerated") is True:
            return True
        for ch in target.get("children") or []:
            sub = ref_map.get(ch.get("$ref", ""))
            if sub and sub.get("enumerated") is True:
                return True
        return False

    def _collect_list(
        group_item: dict[str, Any],
        depth: int = 0,
        refs_out: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], bool]:
        items: list[dict[str, Any]] = []
        is_ordered = False
        for ch in group_item.get("children") or []:
            ref = ch.get("$ref", "")
            target = ref_map.get(ref)
            if not target:
                continue
            lbl = target.get("label", "")
            if lbl == "list":
                sub_items, _ = _collect_list(target, depth + 1, refs_out=refs_out)
                items.extend(sub_items)
            elif ref.startswith("#/groups/"):
                item_ord = _is_target_enumerated(target)
                if depth == 0 and item_ord:
                    is_ordered = True
                txt = _extract_group_text(target, refs_out=refs_out)
                if txt:
                    items.append({"text": txt, "level": depth, "ordered": item_ord})
            else:
                item_ord = _is_target_enumerated(target)
                if depth == 0 and item_ord:
                    is_ordered = True
                cleaned_raw, refs = extract_cell_markers(target.get("text") or target.get("orig") or "")
                if refs and refs_out is not None:
                    refs_out.extend(refs)
                txt = _normalize_text(cleaned_raw.strip())
                if not txt and target.get("children"):
                    txt = _extract_group_text(target, refs_out=refs_out)
                else:
                    txt = _format_docling_text(target, txt)
                if txt:
                    items.append({"text": txt, "level": depth, "ordered": item_ord})
                for sub_ch in target.get("children") or []:
                    sub_ref = sub_ch.get("$ref", "")
                    sub_target = ref_map.get(sub_ref)
                    if sub_target and sub_target.get("label") == "list":
                        sub_items, _ = _collect_list(sub_target, depth + 1, refs_out=refs_out)
                        items.extend(sub_items)
        return items, is_ordered

    def _emit_text_block(lbl: str, txt: str, item: dict[str, Any], prov: dict[str, Any]) -> None:
        nonlocal order, heading_path
        if not txt:
            return
        if lbl in _DOCLING_HEADING_LABELS:
            lvl = 1 if lbl == "title" else int(item.get("level") or 2)
            heading_path = _update_heading_path(heading_path, lvl, txt)
            order += 1
            blocks.append(_make_block(order, "heading", heading_path, txt, {"level": lvl}, prov))
        elif lbl == "formula":
            order += 1
            blocks.append(_make_block(order, "formula", heading_path, "", {"latex": sanitize_latex(txt), "display": True}, prov))
        elif lbl == "code":
            order += 1
            blocks.append(_make_block(order, "code", heading_path, txt, {"language": item.get("code_language", "")}, prov))
        elif lbl == "footnote":
            order += 1
            blocks.append(_make_block(order, "footnote", heading_path, txt, {"detection_source": "native"}, prov))
        elif lbl in _DOCLING_CAPTION_LABELS:
            order += 1
            blocks.append(_make_block(order, "caption", heading_path, txt, {}, prov))
        elif lbl in ("page_header", "page_footer"):
            btype = "header" if lbl == "page_header" else "footer"
            order += 1
            blocks.append(_make_block(order, btype, heading_path, txt, {}, prov, include_in_markdown=False))
        else:
            order += 1
            blocks.append(_make_block(order, "paragraph", heading_path, txt, {}, prov))

    def _walk(node: dict[str, Any]) -> None:
        nonlocal order, heading_path
        for ch in node.get("children") or []:
            ref = ch.get("$ref", "")
            if not ref or ref in visited:
                continue
            item = ref_map.get(ref)
            if not item:
                continue
            visited.add(ref)
            lbl = item.get("label", "")

            if ref.startswith("#/groups/"):
                if lbl == "list":
                    list_refs: list[str] = []
                    list_items, is_ordered = _collect_list(item, depth=0, refs_out=list_refs)
                    if list_items:
                        order += 1
                        blocks.append(
                            _make_block(
                                order,
                                "list",
                                heading_path,
                                "",
                                {"ordered": is_ordered, "items": list_items},
                                _attach_xlsx_location(_prov(item), list_refs),
                            )
                        )
                elif lbl == "inline" and _group_has_only_text(item):
                    child_lbl, child_meta = _first_group_child_label(item)
                    allow_emph = child_lbl not in _DOCLING_HEADING_LABELS and child_lbl not in ("formula", "code")
                    grp_refs: list[str] = []
                    txt = _extract_group_text(item, allow_emphasis=allow_emph, refs_out=grp_refs)
                    _emit_text_block(
                        child_lbl or "paragraph",
                        txt,
                        child_meta,
                        _attach_xlsx_location(_first_group_prov(item), grp_refs),
                    )
                elif lbl == "sheet":
                    sname = _normalize_text((item.get("name") or "").strip())
                    if sname:
                        heading_path = _update_heading_path(heading_path, 1, sname)
                        order += 1
                        blocks.append(_make_block(order, "heading", heading_path, sname, {"level": 1}, _prov(item)))
                    _walk(item)
                else:
                    _walk(item)
                continue

            if ref.startswith("#/texts/"):
                cleaned_raw, txt_refs = extract_cell_markers(item.get("text") or item.get("orig") or "")
                raw_txt = _normalize_text(cleaned_raw.strip())
                allow_emph = lbl not in _DOCLING_HEADING_LABELS and lbl not in ("formula", "code")
                txt = _format_docling_text(item, raw_txt, allow_emphasis=allow_emph)
                _emit_text_block(lbl, txt, item, _attach_xlsx_location(_prov(item), txt_refs))
                _walk(item)

            elif ref.startswith("#/tables/"):
                html_s, md_s, merged, tbl_refs = _docling_table_to_html_md(item, is_xlsx=(source_format == "xlsx"))
                order += 1
                blocks.append(_make_block(order, "table", heading_path, "", {
                    "caption": "",
                    "html": html_s,
                    "markdown": md_s,
                    "has_merged_cells": merged,
                    "image_path": None,
                }, _attach_xlsx_location(_prov(item), tbl_refs)))

            elif ref.startswith("#/pictures/"):
                order += 1
                img_path = ""
                uri = (item.get("image") or {}).get("uri") or ""
                if uri and out_dir is not None:
                    img_path = _save_data_uri(uri, out_dir, f"fig_{order:04d}")
                blocks.append(_make_block(order, "figure", heading_path, "", {
                    "caption": "",
                    "image_path": img_path,
                    "ocr_text": "",
                }, _prov(item)))

    _walk(doc.get("body") or {})
    if source_format == "docx":
        docx_idx = 0
        for blk in blocks:
            if blk.get("type") in ("header", "footer"):
                continue
            blk.setdefault("provenance", {})["location"] = make_docx_location(docx_idx)
            docx_idx += 1
    doc_name = source_file or doc.get("name") or "document"
    return {
        "schema_version": SCHEMA_VERSION,
        "document": {
            "doc_id": Path(doc_name).stem,
            "source_file": doc_name,
            "source_format": source_format,
            "parser_backend": "xml_docling",
            "sheet_name": sheet_name,
            "num_pages": len(doc.get("pages") or {}) or None,
            "languages": [],
            "red_flags": list(red_flags),
        },
        "pages": [],
        "blocks": blocks,
    }


