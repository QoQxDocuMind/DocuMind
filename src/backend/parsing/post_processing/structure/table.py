"""Multi-page table merging across adjacent PDF pages."""

from __future__ import annotations

import re
from typing import Any

from backend.parsing.post_processing.annotate.xlsx.location import merge_sheet_locations

_TR_RE = re.compile(r"<tr\b[^>]*>.*?</tr>", re.IGNORECASE | re.DOTALL)
_CELL_RE = re.compile(r"<t[hd]\b([^>]*)>", re.IGNORECASE)
_COLSPAN_RE = re.compile(r'colspan\s*=\s*["\']?(\d+)', re.IGNORECASE)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")


def _html_table_col_count(html_s: str) -> int:
    m_tr = _TR_RE.search(html_s)
    if not m_tr:
        return 0
    cols = 0
    for m_c in _CELL_RE.finditer(m_tr.group(0)):
        m_cs = _COLSPAN_RE.search(m_c.group(1) or "")
        cols += int(m_cs.group(1)) if m_cs else 1
    return cols


def _norm_tr_text(tr_html: str) -> str:
    return re.sub(r"\s+", " ", _TAG_STRIP_RE.sub(" ", tr_html)).strip()


def _x_overlap_ratio(b1: list[Any] | tuple[Any, ...], b2: list[Any] | tuple[Any, ...]) -> float:
    x0 = max(float(b1[0]), float(b2[0]))
    x1 = min(float(b1[2]), float(b2[2]))
    inter = max(0.0, x1 - x0)
    w_min = min(max(1e-6, float(b1[2]) - float(b1[0])), max(1e-6, float(b2[2]) - float(b2[0])))
    return inter / w_min


def _append_html_rows(h1: str, trs2: list[str]) -> str:
    joined = "".join(trs2)
    if re.search(r"</tbody>\s*</table>\s*$", h1, flags=re.IGNORECASE):
        return re.sub(r"</tbody>\s*</table>\s*$", f"{joined}</tbody></table>", h1, flags=re.IGNORECASE)
    return re.sub(r"</table>\s*$", f"{joined}</table>", h1, flags=re.IGNORECASE)


def merge_multipage_tables(
    blocks: list[dict[str, Any]],
    pages_meta: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Merge consecutive `table` blocks split across adjacent PDF pages with matching columns & geometry."""
    page_heights: dict[int, float] = {}
    for pm in pages_meta or []:
        pno = pm.get("page_no")
        ph = pm.get("height")
        if pno is not None and ph:
            page_heights[int(pno)] = float(ph)

    out: list[dict[str, Any]] = []
    skip_indices: set[int] = set()
    n = len(blocks)

    for i in range(n):
        if i in skip_indices:
            continue
        cur = blocks[i]
        if cur.get("type") != "table":
            out.append(cur)
            continue

        search_from = i
        last_bbox = (cur.get("provenance") or {}).get("bbox")
        while True:
            cur_prov = cur.get("provenance") or {}
            cur_page = cur_prov.get("page_end") or cur_prov.get("page_no")
            if not isinstance(cur_page, int):
                break
            nxt_idx = None
            for k in range(search_from + 1, n):
                if k in skip_indices:
                    continue
                if blocks[k].get("type") in ("header", "footer"):
                    continue
                if blocks[k].get("type") == "table":
                    nxt_idx = k
                break
            if nxt_idx is None:
                break

            nxt = blocks[nxt_idx]
            nxt_prov = nxt.get("provenance") or {}
            nxt_page = nxt_prov.get("page_no")
            if nxt_page != cur_page + 1:
                break
            p1, p2 = cur.get("payload") or {}, nxt.get("payload") or {}
            if (p2.get("caption") or "").strip():
                break

            nxt_bbox = nxt_prov.get("bbox")
            if (
                isinstance(last_bbox, (list, tuple))
                and len(last_bbox) >= 4
                and isinstance(nxt_bbox, (list, tuple))
                and len(nxt_bbox) >= 4
            ):
                if _x_overlap_ratio(last_bbox, nxt_bbox) < 0.65:
                    break
                ph1 = page_heights.get(cur_page)
                ph2 = page_heights.get(nxt_page)
                if ph1 and ph2 and (float(last_bbox[3]) < 0.55 * ph1 or float(nxt_bbox[1]) > 0.40 * ph2):
                    break

            def _record_extra_bbox() -> None:
                if isinstance(nxt_bbox, (list, tuple)) and len(nxt_bbox) >= 4:
                    extras = cur_prov.setdefault("extra_bboxes", [])
                    extras.append({"page_no": nxt_page, "bbox": list(nxt_bbox)})
                for eb in nxt_prov.get("extra_bboxes") or []:
                    cur_prov.setdefault("extra_bboxes", []).append(eb)
                merged_loc = merge_sheet_locations(cur_prov.get("location"), nxt_prov.get("location"))
                if merged_loc is not None:
                    cur_prov["location"] = merged_loc

            h1, h2 = (p1.get("html") or "").strip(), (p2.get("html") or "").strip()
            m1, m2 = (p1.get("markdown") or "").strip(), (p2.get("markdown") or "").strip()
            if h1 and h2:
                c1, c2 = _html_table_col_count(h1), _html_table_col_count(h2)
                if c1 <= 0 or c1 != c2:
                    break
                trs1 = _TR_RE.findall(h1)
                trs2 = _TR_RE.findall(h2)
                if not trs1 or not trs2:
                    break
                if _norm_tr_text(trs1[0]) == _norm_tr_text(trs2[0]):
                    trs2 = trs2[1:]
                if trs2:
                    p1["html"] = _append_html_rows(h1, trs2)
                p1["has_merged_cells"] = bool(p1.get("has_merged_cells") or p2.get("has_merged_cells"))
                cur_prov["page_end"] = nxt_prov.get("page_end") or nxt_page
                _record_extra_bbox()
                last_bbox = nxt_bbox
                skip_indices.add(nxt_idx)
                search_from = nxt_idx
            elif m1 and m2:
                rows1 = [ln for ln in m1.splitlines() if ln.strip()]
                rows2 = [ln for ln in m2.splitlines() if ln.strip()]
                if not rows1 or not rows2:
                    break
                c1 = rows1[0].count("|")
                c2 = rows2[0].count("|")
                if c1 < 2 or c1 != c2:
                    break
                if rows2[0].strip() == rows1[0].strip() and len(rows2) >= 2 and "---" in rows2[1]:
                    rows2 = rows2[2:]
                p1["markdown"] = "\n".join(rows1 + rows2)
                cur_prov["page_end"] = nxt_prov.get("page_end") or nxt_page
                _record_extra_bbox()
                last_bbox = nxt_bbox
                skip_indices.add(nxt_idx)
                search_from = nxt_idx
            else:
                break
        out.append(cur)
    return out
