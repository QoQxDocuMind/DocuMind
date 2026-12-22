"""Shared spatial (2D bbox / PyMuPDF bridge) and multi-tier text linking for `annotate/notes`."""

from __future__ import annotations

import math
import re
from difflib import SequenceMatcher
from typing import Any

from backend.parsing.parser.unify.utils import make_pdf_location
from backend.parsing.post_processing.annotate.notes.schema import (
    CommentItem,
    SpeakerNoteItem,
    build_comment_block,
    build_comment_figure_block,
    build_note_block,
    clean_ws,
    compact_text,
    searchable_block_text,
)

_SKIP_TARGET_TYPES = {"header", "footer", "comment", "note"}
_BLOCK_ID_NUM_RE = re.compile(r"^b_(\d+)$")


def _bbox_area(b: list[float] | tuple[float, ...]) -> float:
    return max(0.0, float(b[2]) - float(b[0])) * max(0.0, float(b[3]) - float(b[1]))


def _inter_area(a: list[float] | tuple[float, ...], b: list[float] | tuple[float, ...]) -> float:
    ix0 = max(float(a[0]), float(b[0]))
    iy0 = max(float(a[1]), float(b[1]))
    ix1 = min(float(a[2]), float(b[2]))
    iy1 = min(float(a[3]), float(b[3]))
    return max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)


def _rect_distance(a: list[float] | tuple[float, ...], b: list[float] | tuple[float, ...]) -> float:
    dx = max(float(a[0]) - float(b[2]), float(b[0]) - float(a[2]), 0.0)
    dy = max(float(a[1]) - float(b[3]), float(b[1]) - float(a[3]), 0.0)
    return math.hypot(dx, dy)


def scale_pdf_rect_to_page(
    pdf_rect: tuple[float, float, float, float],
    pdf_w: float,
    pdf_h: float,
    page_w: float | None,
    page_h: float | None,
) -> list[float]:
    """Scale a PDF-point rectangle `(x0, y0, x1, y1)` into the block's page coordinate space."""
    sx = (float(page_w) / pdf_w) if page_w and pdf_w > 0 else 1.0
    sy = (float(page_h) / pdf_h) if page_h and pdf_h > 0 else 1.0
    return [
        round(pdf_rect[0] * sx, 2),
        round(pdf_rect[1] * sy, 2),
        round(pdf_rect[2] * sx, 2),
        round(pdf_rect[3] * sy, 2),
    ]


def match_block_by_bbox(
    blocks: list[dict[str, Any]],
    page_no: int,
    target_bbox: list[float] | tuple[float, float, float, float],
    *,
    allowed_types: set[str] | None = None,
) -> int | None:
    """Return index of best strictly overlapping block on `page_no` (no nearest-block guessing)."""
    t_area = _bbox_area(target_bbox)
    best_ov: tuple[float, int] | None = None

    for idx, blk in enumerate(blocks):
        btype = blk.get("type", "")
        if btype in _SKIP_TARGET_TYPES:
            continue
        if allowed_types is not None and btype not in allowed_types:
            continue
        prov = blk.get("provenance") or {}
        if prov.get("page_no") != page_no:
            continue
        bb = prov.get("bbox")
        if not bb or len(bb) < 4:
            continue

        inter = _inter_area(target_bbox, bb)
        if inter > 0.0:
            denom = t_area if t_area > 0.0 else _bbox_area(bb)
            score = inter / denom if denom > 0.0 else inter
            if best_ov is None or score > best_ov[0]:
                best_ov = (score, idx)

    return best_ov[1] if best_ov is not None else None


def find_text_rect_in_pdf(
    fitz_doc: Any,
    probes: list[str],
    *,
    min_page: int = 1,
    restrict_pages: list[int] | None = None,
) -> tuple[int, tuple[float, float, float, float], float, float] | None:
    """Search digital PDF vector text layer via PyMuPDF for the first clean snippet match.

    Returns `(page_no, (x0, y0, x1, y1), pdf_w, pdf_h)` or None.
    """
    if fitz_doc is None or len(fitz_doc) == 0:
        return None

    all_pages = restrict_pages if restrict_pages is not None else list(range(1, len(fitz_doc) + 1))
    ordered_pages = [p for p in all_pages if p >= min_page] + [p for p in all_pages if p < min_page]

    snippets: list[str] = []
    for raw in probes:
        line = clean_ws((raw or "").splitlines()[0] if raw else "")
        if len(line) < 3:
            continue
        # Short single-line snippets avoid cross-line search_for misses
        if len(line) > 55:
            snippets.append(line[:55].rsplit(" ", 1)[0] if " " in line[:55] else line[:55])
        snippets.append(line[:35] if len(line) > 35 else line)

    seen_s: set[str] = set()
    unique_snippets: list[str] = []
    for s in snippets:
        s = s.strip()
        if len(s) >= 3 and s not in seen_s:
            seen_s.add(s)
            unique_snippets.append(s)

    for snippet in unique_snippets:
        for pno in ordered_pages:
            if pno < 1 or pno > len(fitz_doc):
                continue
            page = fitz_doc[pno - 1]
            rects = page.search_for(snippet)
            if rects:
                r = rects[0]
                return (pno, (float(r.x0), float(r.y0), float(r.x1), float(r.y1)), float(page.rect.width), float(page.rect.height))
    return None


def match_block_by_text(
    blocks: list[dict[str, Any]],
    *,
    host_text: str = "",
    anchor_text: str = "",
    prev_text: str = "",
    next_text: str = "",
    restrict_page: int | None = None,
    min_idx: int = 0,
    allowed_types: set[str] | None = None,
) -> int | None:
    """3-tier text matcher: (1) host_text + prev/next context, (2) anchor_text, (3) fuzzy >= 0.65."""
    compact_blocks: list[tuple[int, str]] = []
    for idx, blk in enumerate(blocks):
        btype = blk.get("type", "")
        if btype in _SKIP_TARGET_TYPES:
            continue
        if allowed_types is not None and btype not in allowed_types:
            continue
        if restrict_page is not None and (blk.get("provenance") or {}).get("page_no") != restrict_page:
            continue
        ct = compact_text(searchable_block_text(blk))
        if ct:
            compact_blocks.append((idx, ct))

    if not compact_blocks:
        return None

    c_host = compact_text(host_text)
    c_anchor = compact_text(anchor_text)
    c_prev = compact_text(prev_text)[:40]
    c_next = compact_text(next_text)[:40]

    def _neighbor_bonus(b_idx: int) -> float:
        bonus = 0.0
        if c_prev and len(c_prev) >= 6:
            for j in range(max(0, b_idx - 2), b_idx):
                if c_prev in compact_text(searchable_block_text(blocks[j])):
                    bonus += 0.35
                    break
        if c_next and len(c_next) >= 6:
            for j in range(b_idx + 1, min(len(blocks), b_idx + 3)):
                if c_next in compact_text(searchable_block_text(blocks[j])):
                    bonus += 0.35
                    break
        return bonus

    # Tier 1: host_text substring match (with prev/next neighbor tie-breaker + monotonic preference)
    if len(c_host) >= 4:
        needle = c_host[:60]
        hits: list[tuple[float, int]] = []
        for idx, ct in compact_blocks:
            if needle in ct or (len(ct) >= 8 and ct in c_host):
                score = 1.0 + _neighbor_bonus(idx) + (0.15 if idx >= min_idx else 0.0)
                hits.append((score, idx))
        if hits:
            hits.sort(key=lambda t: (-t[0], t[1]))
            return hits[0][1]

    # Tier 2: anchor_text substring match
    if len(c_anchor) >= 3:
        needle = c_anchor[:45]
        hits = []
        for idx, ct in compact_blocks:
            if needle in ct:
                score = 1.0 + _neighbor_bonus(idx) + (0.15 if idx >= min_idx else 0.0)
                hits.append((score, idx))
        if hits:
            hits.sort(key=lambda t: (-t[0], t[1]))
            return hits[0][1]

    # Tier 3: fuzzy SequenceMatcher >= 0.65
    probe = c_host[:80] if len(c_host) >= 8 else c_anchor[:80]
    if len(probe) >= 6:
        best_fuzzy: tuple[float, int] | None = None
        for idx, ct in compact_blocks:
            ratio = SequenceMatcher(None, probe, ct[: max(len(probe) * 2, 120)]).ratio()
            if ratio >= 0.65:
                score = ratio + _neighbor_bonus(idx) + (0.05 if idx >= min_idx else 0.0)
                if best_fuzzy is None or score > best_fuzzy[0]:
                    best_fuzzy = (score, idx)
        if best_fuzzy is not None:
            return best_fuzzy[1]

    return None


def _next_block_num(blocks: list[dict[str, Any]]) -> int:
    max_n = 0
    for blk in blocks:
        m = _BLOCK_ID_NUM_RE.match(str(blk.get("id") or ""))
        if m:
            max_n = max(max_n, int(m.group(1)))
    return max(max_n, len(blocks)) + 1


def insert_linked_notes(
    doc: dict[str, Any],
    linked_comments: list[tuple[CommentItem, int | None, int | None, list[float] | None]],
    speaker_notes: list[SpeakerNoteItem],
) -> tuple[int, int]:
    """Insert linked `comment` and `note` blocks into `doc["blocks"]` without renumbering existing block IDs.

    `linked_comments` entries are `(item, target_block_idx, resolved_page_no, resolved_bbox)`.
    Returns `(comments_added, notes_added)`.
    """
    blocks: list[dict[str, Any]] = list(doc.get("blocks") or [])
    next_id_num = _next_block_num(blocks)

    page_last_idx: dict[int, int] = {}
    page_last_heading: dict[int, list[str]] = {}
    sheet_last_idx: dict[str, int] = {}
    for i, blk in enumerate(blocks):
        hp = blk.get("heading_path") or []
        if hp:
            sheet_last_idx[str(hp[0])] = i
        pno = (blk.get("provenance") or {}).get("page_no")
        if pno is not None:
            pno_i = int(pno)
            page_last_idx[pno_i] = i
            if hp:
                page_last_heading[pno_i] = list(hp)

    # Map original block index -> list of new blocks to insert right after it; None -> append at end
    inserts_after: dict[int | None, list[dict[str, Any]]] = {}

    page_dims: dict[int, tuple[float, float]] = {
        int(p["page_no"]): (float(p["width"]), float(p["height"]))
        for p in (doc.get("pages") or [])
        if isinstance(p, dict) and p.get("page_no") is not None and p.get("width") and p.get("height")
    }

    comments_added = 0
    for item, tgt_idx, page_no, bbox in linked_comments:
        bid = f"b_{next_id_num:04d}"
        next_id_num += 1

        target_bid: str | None = None
        hpath: list[str] = []
        insert_pos: int | None = None
        tgt_loc: dict[str, Any] | None = None

        if tgt_idx is not None and 0 <= tgt_idx < len(blocks):
            tgt_blk = blocks[tgt_idx]
            target_bid = tgt_blk.get("id")
            hpath = list(tgt_blk.get("heading_path") or [])
            tgt_prov = tgt_blk.get("provenance") or {}
            if isinstance(tgt_prov.get("location"), dict):
                tgt_loc = dict(tgt_prov["location"])
            if page_no is None:
                page_no = tgt_prov.get("page_no")
            if bbox is None:
                tbb = tgt_prov.get("bbox")
                if tbb:
                    bbox = list(tbb)
            if target_bid:
                t_payload = tgt_blk.setdefault("payload", {})
                cids = t_payload.setdefault("comment_ids", [])
                if bid not in cids:
                    cids.append(bid)
            insert_pos = tgt_idx
        elif item.sheet_name and item.sheet_name in sheet_last_idx:
            insert_pos = sheet_last_idx[item.sheet_name]
            hpath = [item.sheet_name]
        elif page_no is not None and page_no in page_last_idx:
            insert_pos = page_last_idx[page_no]
            hpath = page_last_heading.get(page_no, [])
        else:
            insert_pos = None
            if item.sheet_name:
                hpath = [item.sheet_name]

        cblk = build_comment_block(
            item,
            block_id=bid,
            target_block_id=target_bid,
            page_no=page_no,
            bbox=bbox,
            heading_path=hpath,
        )
        cprov = cblk.setdefault("provenance", {})
        if "location" not in cprov:
            if item.source_backend == "pdf_annots" and page_no is not None and bbox and int(page_no) in page_dims:
                pw, ph = page_dims[int(page_no)]
                ploc = make_pdf_location(int(page_no), bbox, pw, ph, unit="pixels")
                if ploc is not None:
                    cprov["location"] = ploc
            elif tgt_loc is not None:
                cprov["location"] = tgt_loc
            elif page_no is not None and bbox and int(page_no) in page_dims:
                pw, ph = page_dims[int(page_no)]
                ploc = make_pdf_location(int(page_no), bbox, pw, ph, unit="pixels")
                if ploc is not None:
                    cprov["location"] = ploc
        inserts_after.setdefault(insert_pos, []).append(cblk)
        comments_added += 1

        for img_seq, img_rel in enumerate(item.image_paths, start=1):
            fig_bid = f"b_{next_id_num:04d}"
            next_id_num += 1
            fblk = build_comment_figure_block(
                img_rel,
                block_id=fig_bid,
                parent_comment_id=bid,
                page_no=page_no,
                bbox=bbox,
                heading_path=hpath,
                source_id=f"{item.source_id or bid}_img_{img_seq}",
            )
            inserts_after.setdefault(insert_pos, []).append(fblk)

    notes_added = 0
    for sn in speaker_notes:
        if not sn.text.strip():
            continue
        bid = f"b_{next_id_num:04d}"
        next_id_num += 1
        hpath = page_last_heading.get(sn.page_no, [])
        nblk = build_note_block(sn, block_id=bid, heading_path=hpath)
        insert_pos = page_last_idx.get(sn.page_no)
        inserts_after.setdefault(insert_pos, []).append(nblk)
        notes_added += 1

    if not comments_added and not notes_added:
        return 0, 0

    new_blocks: list[dict[str, Any]] = []
    for i, blk in enumerate(blocks):
        new_blocks.append(blk)
        if i in inserts_after:
            new_blocks.extend(inserts_after[i])
    if None in inserts_after:
        new_blocks.extend(inserts_after[None])

    for order_idx, blk in enumerate(new_blocks, start=1):
        blk["order"] = order_idx

    doc["blocks"] = new_blocks
    return comments_added, notes_added
