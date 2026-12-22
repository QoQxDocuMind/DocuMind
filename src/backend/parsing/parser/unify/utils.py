"""Shared Unified Schema v1.0.0 builders and text/heading helpers."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0.0"

_DOCLING_HEADING_LABELS = {"title", "section_header"}
_DOCLING_CAPTION_LABELS = {"caption"}
_PADDLE_HEADING_MAP = {"doc_title": 1, "paragraph_title": 2}
_PADDLE_LIST_LABELS = {"reference", "content"}
_PADDLE_FIGURE_LABELS = {"image", "chart", "seal"}
_PADDLE_FOOTNOTE_LABELS = {"footnote", "vision_footnote"}
_PADDLE_CAPTION_LABELS = {"figure_title", "table_title", "chart_title"}

_FULLWIDTH_ALNUM_TABLE = str.maketrans(
    "０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ",
    "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
)
_RE_NUM_FW_COMMA = re.compile(r"(?<=\d)，(?=\d)")
_RE_NUM_FW_DOT = re.compile(r"(?<=\d)．(?=\d)")
_RE_NUM_FW_PERCENT = re.compile(r"(?<=\d)％")


def _normalize_text(text: str) -> str:
    """Normalize full-width ASCII alphanumerics (`０-９`, `Ａ-Ｚ`, `ａ-ｚ`) and
    numeric punctuation (`3，000` -> `3,000`, `10．5` -> `10.5`, `50％` -> `50%`) to half-width.

    Preserves CJK sentence punctuation (`，`, `。`, `、`, `（`, `）`), circled numbers
    (`①`, `②`), and superscripts (`m²`) that broad NFKC normalization would alter.
    """
    if not text:
        return text
    out = text.translate(_FULLWIDTH_ALNUM_TABLE)
    out = _RE_NUM_FW_COMMA.sub(",", out)
    out = _RE_NUM_FW_DOT.sub(".", out)
    out = _RE_NUM_FW_PERCENT.sub("%", out)
    return out


def _make_block(
    order: int,
    btype: str,
    heading_path: list[str],
    text: str,
    payload: dict[str, Any],
    provenance: dict[str, Any],
    *,
    include_in_markdown: bool = True,
) -> dict[str, Any]:
    return {
        "id": f"b_{order:04d}",
        "order": order,
        "type": btype,
        "heading_path": list(heading_path),
        "text": text,
        "payload": payload,
        "enrichment": None,
        "provenance": provenance,
        "include_in_markdown": include_in_markdown,
    }


def _update_heading_path(path: list[str], level: int, title: str) -> list[str]:
    lvl = max(1, min(level, 6))
    new_path = path[: lvl - 1]
    new_path.append(title)
    return new_path


# ---------------------------------------------------------------------------
# sepaal-agent-compatible Location builders (PDF, DOCX, PPTX)
# ---------------------------------------------------------------------------


def _clamp01(v: float) -> float:
    return max(0.0, min(1.0, v))


def make_pdf_location(
    page_no: int,
    bbox: list[float] | tuple[float, ...],
    width: float,
    height: float,
    *,
    unit: str = "pixels",
) -> dict[str, Any] | None:
    """Build a `sepaal-agent`-compatible `PdfLocation` (0-based `page`, `[0, 1]` top-left `bbox`)."""
    if not bbox or len(bbox) < 4 or not width or not height or width <= 0 or height <= 0:
        return None
    x0 = round(_clamp01(float(bbox[0]) / float(width)), 6)
    y0 = round(_clamp01(float(bbox[1]) / float(height)), 6)
    x1 = round(_clamp01(float(bbox[2]) / float(width)), 6)
    y1 = round(_clamp01(float(bbox[3]) / float(height)), 6)
    if x1 < x0:
        x0, x1 = x1, x0
    if y1 < y0:
        y0, y1 = y1, y0
    return {
        "kind": "pdf",
        "page": max(0, int(page_no) - 1),
        "bbox": [x0, y0, x1, y1],
        "width": float(width),
        "height": float(height),
        "unit": unit if unit in ("points", "pixels") else "pixels",
    }


def make_docx_location(
    block_idx: int,
    *,
    row: int | None = None,
    column: int | None = None,
) -> dict[str, Any]:
    """Build a `sepaal-agent`-compatible `DocxLocation` (0-based body `block` index)."""
    return {
        "kind": "docx",
        "block": max(0, int(block_idx)),
        "row": int(row) if row is not None else None,
        "column": int(column) if column is not None else None,
    }


def make_slide_location(
    slide_no: int,
    bbox_norm: list[float] | tuple[float, ...],
    emu: list[int] | tuple[int, ...],
    z_order: int = 0,
) -> dict[str, Any] | None:
    """Build a `sepaal-agent`-compatible `SlideLocation` (0-based `slide`, `[0, 1]` `bbox`, EMU rect, `z_order`)."""
    if len(bbox_norm) < 4 or len(emu) < 4:
        return None
    x0, y0, x1, y1 = (round(_clamp01(float(v)), 6) for v in bbox_norm[:4])
    if x1 < x0:
        x0, x1 = x1, x0
    if y1 < y0:
        y0, y1 = y1, y0
    return {
        "kind": "slide",
        "slide": max(0, int(slide_no) - 1),
        "bbox": [x0, y0, x1, y1],
        "emu": [int(emu[0]), int(emu[1]), int(emu[2]), int(emu[3])],
        "z_order": max(0, int(z_order)),
    }


def _box_iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    if inter <= 0.0:
        return 0.0
    area_a = max(1e-9, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(1e-9, (b[2] - b[0]) * (b[3] - b[1]))
    return inter / max(1e-9, area_a + area_b - inter)


def _compact_cmp(text: str) -> str:
    return re.sub(r"\W+", "", (text or "").lower())


def attach_pptx_slide_locations(unified: dict[str, Any], pptx_path: str | Path) -> int:
    """Attach `SlideLocation` (`kind='slide'`, `slide`, `bbox`, `emu`, `z_order`) to PPTX blocks."""
    src = Path(pptx_path)
    if not src.exists() or src.suffix.lower() != ".pptx":
        return 0

    _P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
    _A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
    _R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    _PKG_NS = "http://schemas.openxmlformats.org/package/2006/relationships"

    slide_cx = 12_192_000  # 13.333 in default widescreen
    slide_cy = 6_858_000   # 7.5 in
    shapes_by_slide: dict[int, list[tuple[tuple[float, float, float, float], tuple[int, int, int, int], int, str]]] = {}

    try:
        with zipfile.ZipFile(src, "r") as zf:
            names = set(zf.namelist())
            if "ppt/presentation.xml" not in names or "ppt/_rels/presentation.xml.rels" not in names:
                return 0
            pres_root = ET.fromstring(zf.read("ppt/presentation.xml"))
            sld_sz = pres_root.find(f"{{{_P_NS}}}sldSz")
            if sld_sz is not None:
                slide_cx = max(1, int(sld_sz.attrib.get("cx") or slide_cx))
                slide_cy = max(1, int(sld_sz.attrib.get("cy") or slide_cy))

            rels_root = ET.fromstring(zf.read("ppt/_rels/presentation.xml.rels"))
            rid_to_path: dict[str, str] = {}
            for rel in rels_root.findall(f"{{{_PKG_NS}}}Relationship"):
                rid = rel.attrib.get("Id") or ""
                tgt = (rel.attrib.get("Target") or "").lstrip("/")
                if rid and tgt:
                    rid_to_path[rid] = tgt if tgt.startswith("ppt/") else f"ppt/{tgt}"

            slide_idx = 0
            for sld_id in pres_root.findall(f".//{{{_P_NS}}}sldIdLst/{{{_P_NS}}}sldId"):
                rid = sld_id.attrib.get(f"{{{_R_NS}}}id") or ""
                spath = rid_to_path.get(rid, "")
                if spath not in names:
                    continue
                sroot = ET.fromstring(zf.read(spath))
                if sroot.attrib.get("show") in ("0", "false"):
                    continue
                slide_idx += 1
                sp_tree = sroot.find(f".//{{{_P_NS}}}cSld/{{{_P_NS}}}spTree")
                if sp_tree is None:
                    continue

                slide_shapes: list[tuple[tuple[float, float, float, float], tuple[int, int, int, int], int, str]] = []
                z = 0
                for child in sp_tree:
                    local = child.tag.split("}")[-1]
                    if local not in ("sp", "pic", "graphicFrame", "grpSp", "cxnSp"):
                        continue
                    xfrm = child.find(f".//{{{_A_NS}}}xfrm")
                    if xfrm is None:
                        xfrm = child.find(f"{{{_P_NS}}}xfrm")
                    if xfrm is None:
                        z += 1
                        continue
                    off = xfrm.find(f"{{{_A_NS}}}off")
                    ext = xfrm.find(f"{{{_A_NS}}}ext")
                    if off is None or ext is None:
                        z += 1
                        continue
                    x = int(off.attrib.get("x") or "0")
                    y = int(off.attrib.get("y") or "0")
                    cx = max(0, int(ext.attrib.get("cx") or "0"))
                    cy = max(0, int(ext.attrib.get("cy") or "0"))
                    emu_box = (x, y, x + cx, y + cy)
                    norm_box = (
                        _clamp01(x / slide_cx),
                        _clamp01(y / slide_cy),
                        _clamp01((x + cx) / slide_cx),
                        _clamp01((y + cy) / slide_cy),
                    )
                    txt = _compact_cmp(" ".join(t.text or "" for t in child.iter(f"{{{_A_NS}}}t")))
                    slide_shapes.append((norm_box, emu_box, z, txt))
                    z += 1
                shapes_by_slide[slide_idx] = slide_shapes
    except Exception:
        return 0

    pages_by_no = {
        int(p["page_no"]): (float(p.get("width") or 0), float(p.get("height") or 0))
        for p in (unified.get("pages") or [])
        if isinstance(p, dict) and p.get("page_no") is not None
    }

    updated = 0
    for blk in unified.get("blocks") or []:
        prov = blk.get("provenance") or {}
        pno = prov.get("page_no")
        if pno is None:
            continue
        slide_no = int(pno)
        shapes = shapes_by_slide.get(slide_no) or []
        bb = prov.get("bbox")
        pw, ph = pages_by_no.get(slide_no, (0.0, 0.0))

        if isinstance(bb, (list, tuple)) and len(bb) >= 4 and pw > 0 and ph > 0:
            norm = (
                _clamp01(float(bb[0]) / pw),
                _clamp01(float(bb[1]) / ph),
                _clamp01(float(bb[2]) / pw),
                _clamp01(float(bb[3]) / ph),
            )
            best_iou = 0.0
            best_shape = None
            for sh in shapes:
                iou = _box_iou(norm, sh[0])
                if iou > best_iou:
                    best_iou = iou
                    best_shape = sh
            if best_shape is not None and best_iou >= 0.45:
                emu_rect = best_shape[1]
                z_ord = best_shape[2]
            else:
                emu_rect = (
                    round(norm[0] * slide_cx),
                    round(norm[1] * slide_cy),
                    round(norm[2] * slide_cx),
                    round(norm[3] * slide_cy),
                )
                z_ord = best_shape[2] if best_shape is not None else 0
            loc = make_slide_location(slide_no, norm, emu_rect, z_ord)
            if loc is not None:
                prov["location"] = loc
                updated += 1
        elif shapes:
            # Clean Docling PPTX fallback: match block text to native shape
            b_cmp = _compact_cmp(blk.get("text") or (blk.get("payload") or {}).get("markdown") or "")[:40]
            matched = None
            if len(b_cmp) >= 4:
                for sh in shapes:
                    if b_cmp in sh[3] or (len(sh[3]) >= 4 and sh[3][:40] in b_cmp):
                        matched = sh
                        break
            if matched is not None:
                loc = make_slide_location(slide_no, matched[0], matched[1], matched[2])
                if loc is not None:
                    prov["location"] = loc
                    updated += 1
    return updated


def attach_docx_block_locations(unified: dict[str, Any], docx_path: str | Path) -> int:
    """Upgrade dirty DOCX blocks (from PDF/Paddle) to `DocxLocation` when matched to `word/document.xml` body blocks."""
    src = Path(docx_path)
    if not src.exists() or src.suffix.lower() != ".docx":
        return 0

    _W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body_items: list[tuple[int, str, str]] = []  # (block_idx, kind='p'|'tbl', compact_text)

    try:
        with zipfile.ZipFile(src, "r") as zf:
            if "word/document.xml" not in zf.namelist():
                return 0
            root = ET.fromstring(zf.read("word/document.xml"))
            body = root.find(f"{{{_W_NS}}}body")
            if body is None:
                return 0
            b_idx = 0
            for child in body:
                local = child.tag.split("}")[-1]
                if local not in ("p", "tbl"):
                    continue
                txt = _compact_cmp("".join(t.text or "" for t in child.iter(f"{{{_W_NS}}}t")))
                body_items.append((b_idx, local, txt))
                b_idx += 1
    except Exception:
        return 0

    if not body_items:
        return 0

    cursor = 0
    matched_count = 0
    for blk in unified.get("blocks") or []:
        btype = str(blk.get("type") or "")
        if btype in ("header", "footer", "comment", "note"):
            continue
        want_kind = "tbl" if btype == "table" else "p"
        raw_txt = blk.get("text") or ""
        if not raw_txt:
            payload = blk.get("payload") or {}
            raw_txt = payload.get("markdown") or re.sub(r"<[^>]+>", " ", payload.get("html") or "")
        needle = _compact_cmp(raw_txt)[:36]
        if len(needle) < 4:
            continue

        found_idx: int | None = None
        # Monotonic forward search first, then full-body fallback
        for pass_range in (range(cursor, len(body_items)), range(0, cursor)):
            for i in pass_range:
                bi, bkind, btxt = body_items[i]
                if bkind != want_kind or len(btxt) < 4:
                    continue
                if needle in btxt or btxt[:36] in needle:
                    found_idx = bi
                    cursor = i + 1
                    break
            if found_idx is not None:
                break

        if found_idx is not None:
            blk.setdefault("provenance", {})["location"] = make_docx_location(found_idx)
            matched_count += 1
    return matched_count


