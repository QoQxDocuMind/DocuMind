"""XLSX Threaded Comments & Legacy Cell Notes extraction (with empty-cell Col/Row context & dedup)."""

from __future__ import annotations

import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from backend.parsing.post_processing.annotate.notes.linker import (
    find_text_rect_in_pdf,
    match_block_by_bbox,
    scale_pdf_rect_to_page,
)
from backend.parsing.post_processing.annotate.notes.schema import (
    CommentItem,
    CommentReply,
    clean_ws,
    compact_text,
    searchable_block_text,
)
from backend.parsing.post_processing.annotate.xlsx.location import parse_a1_range, parse_a1_ref

_SS_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_CELL_REF_RE = re.compile(r"^([A-Z]+)(\d+)$", re.IGNORECASE)
_THREADED_MIRROR_PREFIX = "[threaded comment]"


def _tag_local(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _resolve_rels(zf: zipfile.ZipFile, part_path: str) -> dict[str, tuple[str, str]]:
    parent = posixpath.dirname(part_path)
    base = posixpath.basename(part_path)
    rels_path = posixpath.join(parent, "_rels", f"{base}.rels") if parent else f"_rels/{base}.rels"
    if rels_path not in zf.namelist():
        return {}
    try:
        root = ET.fromstring(zf.read(rels_path))
    except ET.ParseError:
        return {}
    out: dict[str, tuple[str, str]] = {}
    for rel in root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
        rid = rel.attrib.get("Id", "")
        rtype = rel.attrib.get("Type", "")
        target = rel.attrib.get("Target", "")
        if not rid or not target or rel.attrib.get("TargetMode") == "External":
            continue
        norm_t = posixpath.normpath(posixpath.join(parent, target)) if not target.startswith("/") else target.lstrip("/")
        out[rid] = (rtype, norm_t)
    return out


def _col_to_num(col: str) -> int:
    n = 0
    for ch in col.upper():
        n = n * 26 + (ord(ch) - ord("A") + 1)
    return n


def _parse_cell_ref(ref: str) -> tuple[str, int, int] | None:
    m = _CELL_REF_RE.match((ref or "").strip())
    if not m:
        return None
    col_s, row_s = m.group(1).upper(), int(m.group(2))
    return col_s, _col_to_num(col_s), row_s


def _load_shared_strings(zf: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    try:
        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    except ET.ParseError:
        return []
    out: list[str] = []
    for si in root.findall(f"{{{_SS_NS}}}si"):
        parts = [t.text for t in si.iter() if _tag_local(t.tag) == "t" and t.text]
        out.append(clean_ws("".join(parts)))
    return out


def _load_persons(zf: zipfile.ZipFile) -> dict[str, str]:
    persons: dict[str, str] = {}
    for name in zf.namelist():
        if name.startswith("xl/persons/") and name.endswith(".xml"):
            try:
                root = ET.fromstring(zf.read(name))
            except ET.ParseError:
                continue
            for el in root:
                if _tag_local(el.tag) == "person":
                    pid = el.attrib.get("id", "")
                    dname = (el.attrib.get("displayName") or "").strip()
                    if pid and dname:
                        persons[pid] = dname
    return persons


def _load_sheet_cells(zf: zipfile.ZipFile, sheet_path: str, shared: list[str]) -> dict[str, str]:
    """Read `{cell_ref: display_text}` from a worksheet XML."""
    try:
        root = ET.fromstring(zf.read(sheet_path))
    except ET.ParseError:
        return {}
    cells: dict[str, str] = {}
    for c in root.iter(f"{{{_SS_NS}}}c"):
        ref = (c.attrib.get("r") or "").upper()
        if not ref:
            continue
        ctype = c.attrib.get("t", "")
        val = ""
        if ctype == "s":
            v_el = c.find(f"{{{_SS_NS}}}v")
            if v_el is not None and v_el.text and v_el.text.isdigit():
                idx = int(v_el.text)
                if 0 <= idx < len(shared):
                    val = shared[idx]
        elif ctype == "inlineStr":
            parts = [t.text for t in c.iter() if _tag_local(t.tag) == "t" and t.text]
            val = clean_ws("".join(parts))
        else:
            v_el = c.find(f"{{{_SS_NS}}}v")
            if v_el is not None and v_el.text:
                val = clean_ws(v_el.text)
        if val:
            cells[ref] = val
    return cells


def _cell_context(ref: str, cells: dict[str, str]) -> tuple[str, str, str, int | None]:
    """Return `(cell_val, col_header, row_label, row_idx)` for `ref` (works even when `ref` is empty)."""
    parsed = _parse_cell_ref(ref)
    if parsed is None:
        return cells.get(ref.upper(), ""), "", "", None
    col_s, col_n, row_idx = parsed
    cell_val = cells.get(f"{col_s}{row_idx}", "")

    col_header = ""
    for r in range(1, min(row_idx, 6)):
        v = cells.get(f"{col_s}{r}", "")
        if v:
            col_header = v
            break

    row_label = ""
    best_col = 10**9
    for k, v in cells.items():
        kp = _parse_cell_ref(k)
        if kp and kp[2] == row_idx and kp[1] < col_n and kp[1] < best_col:
            best_col = kp[1]
            row_label = v

    return cell_val, col_header, row_label, row_idx


def _extract_legacy_note_text(cm_el: ET.Element) -> str:
    """Extract text from an XLSX legacy `<comment>`, preserving `<rPr><strike/></rPr>` as `~~...~~`."""
    text_el = cm_el.find(f"{{{_SS_NS}}}text")
    if text_el is None:
        return "".join(t.text for t in cm_el.iter() if _tag_local(t.tag) == "t" and t.text).strip()

    runs = text_el.findall(f"{{{_SS_NS}}}r")
    if not runs:
        return "".join(t.text for t in text_el.iter() if _tag_local(t.tag) == "t" and t.text).strip()

    parts: list[str] = []
    for run in runs:
        t_el = run.find(f"{{{_SS_NS}}}t")
        rt = t_el.text if (t_el is not None and t_el.text) else ""
        if not rt:
            continue
        rpr = run.find(f"{{{_SS_NS}}}rPr")
        strike_el = rpr.find(f"{{{_SS_NS}}}strike") if rpr is not None else None
        is_struck = (
            strike_el is not None
            and (strike_el.attrib.get("val", "1").strip().lower() not in ("0", "false"))
        )
        parts.append(f"~~{rt}~~" if (is_struck and rt.strip()) else rt)
    return "".join(parts).strip()


def extract_xlsx_comments(xlsx_path: str | Path) -> list[CommentItem]:
    """Extract Threaded Comments & Legacy Cell Notes (deduplicating Excel 365 mirror notes) from `.xlsx`."""
    src = Path(xlsx_path)
    if not src.exists() or src.suffix.lower() != ".xlsx":
        return []

    items: list[CommentItem] = []
    try:
        with zipfile.ZipFile(src, "r") as zf:
            names = set(zf.namelist())
            if "xl/workbook.xml" not in names:
                return []
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            wb_rels = _resolve_rels(zf, "xl/workbook.xml")
            shared = _load_shared_strings(zf)
            persons = _load_persons(zf)

            sheets_el = wb_root.find(f"{{{_SS_NS}}}sheets")
            if sheets_el is None:
                return []

            for sh_el in sheets_el.findall(f"{{{_SS_NS}}}sheet"):
                sheet_name = (sh_el.attrib.get("name") or "").strip()
                rid = sh_el.attrib.get(f"{{{_R_NS}}}id", "")
                _, sheet_path = wb_rels.get(rid, ("", ""))
                if not sheet_path or sheet_path not in names:
                    continue

                srels = _resolve_rels(zf, sheet_path)
                threaded_targets = [
                    t for rtype, t in srels.values()
                    if "threadedcomment" in rtype.lower() and t in names
                ]
                legacy_targets = [
                    t for rtype, t in srels.values()
                    if "threadedcomment" not in rtype.lower() and rtype.lower().endswith("/comments") and t in names
                ]
                if not threaded_targets and not legacy_targets:
                    continue

                cells = _load_sheet_cells(zf, sheet_path, shared)
                threaded_refs: set[str] = set()

                # 1. Threaded Comments (Office 365 purple triangle)
                for tpath in threaded_targets:
                    try:
                        troot = ET.fromstring(zf.read(tpath))
                    except ET.ParseError:
                        continue
                    raw_tc: list[dict[str, Any]] = []
                    for el in troot:
                        if _tag_local(el.tag) != "threadedComment":
                            continue
                        cid = el.attrib.get("id", "")
                        ref = (el.attrib.get("ref") or "").upper()
                        pid = el.attrib.get("personId", "")
                        author = persons.get(pid, pid)
                        date = el.attrib.get("dT", "")
                        parent_id = el.attrib.get("parentId", "")
                        done = (el.attrib.get("done") or "0").strip().lower() in ("1", "true")
                        t_el = None
                        for ch in el:
                            if _tag_local(ch.tag) == "text":
                                t_el = ch
                                break
                        txt = clean_ws(t_el.text or "") if t_el is not None else ""
                        if not txt:
                            continue
                        raw_tc.append({
                            "id": cid,
                            "ref": ref,
                            "author": author,
                            "date": date,
                            "parent_id": parent_id,
                            "done": done,
                            "text": txt,
                        })

                    roots_by_id: dict[str, CommentItem] = {}
                    for ent in raw_tc:
                        if ent["parent_id"]:
                            continue
                        ref = ent["ref"]
                        if ref:
                            threaded_refs.add(ref)
                        cval, col_h, row_l, r_idx = _cell_context(ref, cells)
                        ctx_bits = [b for b in (col_h, row_l) if b]
                        ctx_str = f" ({' · '.join(ctx_bits)})" if ctx_bits else ""
                        anchor = f"{ref}{ctx_str}: {cval}" if cval else f"{ref}{ctx_str}"
                        ci = CommentItem(
                            comment_id=ent["id"] or f"{sheet_name}_{ref}",
                            author=ent["author"],
                            date=ent["date"],
                            text=ent["text"],
                            resolved=ent["done"],
                            kind="comment",
                            anchor_text=anchor.strip(),
                            host_text=" ".join(b for b in (cval, row_l, col_h) if b),
                            sheet_name=sheet_name,
                            cell_ref=ref,
                            row_idx=r_idx,
                            source_backend="xml_xlsx_comments",
                            source_label="xlsx_comment",
                            source_id=f"xlsx_{sheet_name}_{ref}",
                        )
                        roots_by_id[ent["id"]] = ci
                        items.append(ci)

                    for ent in raw_tc:
                        if not ent["parent_id"]:
                            continue
                        parent = roots_by_id.get(ent["parent_id"])
                        if parent is not None:
                            parent.replies.append(
                                CommentReply(author=ent["author"], date=ent["date"], text=ent["text"])
                            )
                            if ent["done"]:
                                parent.resolved = True

                # 2. Legacy Cell Notes (red triangle) — skip Office 365 `[Threaded comment]` mirrors!
                for lpath in legacy_targets:
                    try:
                        lroot = ET.fromstring(zf.read(lpath))
                    except ET.ParseError:
                        continue
                    authors: list[str] = []
                    auth_el = lroot.find(f"{{{_SS_NS}}}authors")
                    if auth_el is not None:
                        for a in auth_el.findall(f"{{{_SS_NS}}}author"):
                            authors.append((a.text or "").strip())

                    cm_list = lroot.find(f"{{{_SS_NS}}}commentList")
                    if cm_list is None:
                        continue
                    for cm in cm_list.findall(f"{{{_SS_NS}}}comment"):
                        ref = (cm.attrib.get("ref") or "").upper()
                        if ref and ref in threaded_refs:
                            continue
                        a_idx = int(cm.attrib.get("authorId", "0") or 0)
                        author = authors[a_idx] if 0 <= a_idx < len(authors) else ""
                        raw_txt = _extract_legacy_note_text(cm)
                        if not raw_txt or raw_txt.lower().startswith(_THREADED_MIRROR_PREFIX):
                            continue
                        cval, col_h, row_l, r_idx = _cell_context(ref, cells)
                        ctx_bits = [b for b in (col_h, row_l) if b]
                        ctx_str = f" ({' · '.join(ctx_bits)})" if ctx_bits else ""
                        anchor = f"{ref}{ctx_str}: {cval}" if cval else f"{ref}{ctx_str}"
                        items.append(
                            CommentItem(
                                comment_id=f"{sheet_name}_{ref}_note",
                                author=author,
                                date="",
                                text=clean_ws(raw_txt),
                                resolved=False,
                                kind="cell_note",
                                anchor_text=anchor.strip(),
                                host_text=" ".join(b for b in (cval, row_l, col_h) if b),
                                sheet_name=sheet_name,
                                cell_ref=ref,
                                row_idx=r_idx,
                                source_backend="xml_xlsx_comments",
                                source_label="xlsx_note",
                                source_id=f"xlsx_{sheet_name}_{ref}_note",
                            )
                        )
    except (OSError, zipfile.BadZipFile, ET.ParseError):
        return []

    return items


def _match_block_by_sheet_location(
    blocks: list[dict[str, Any]],
    sheet_name: str,
    cell_ref: str,
    *,
    host_text: str = "",
) -> tuple[int | None, int | None]:
    """Strictly match `(sheet_name, cell_ref)` to a block whose `provenance.location` contains it.

    Returns `(target_block_idx, sheet_page_no)`. Never guesses a nearest block outside `cell_ref`:
    if no block strictly contains `cell_ref`, returns `(None, sheet_page_no)` so the comment stays
    on the right sheet/page with its own exact A1 `SheetLocation` and `target_block_id=None`.
    """
    parsed = parse_a1_ref(cell_ref)
    if parsed is None or not sheet_name:
        return None, None
    col, row = parsed
    target_sheet_key = compact_text(sheet_name)
    host_cmp = compact_text(host_text.split(" ")[0]) if host_text.strip() else ""

    containing: list[tuple[tuple[int, int, int], int]] = []
    sheet_page: int | None = None

    for idx, blk in enumerate(blocks):
        btype = str(blk.get("type") or "")
        if btype == "comment":
            continue
        prov = blk.get("provenance") or {}
        hpath = blk.get("heading_path") or []
        blk_sheet = ""
        loc = prov.get("location")
        if isinstance(loc, dict) and loc.get("kind") == "sheet":
            blk_sheet = str(loc.get("sheet") or "")
        elif hpath:
            blk_sheet = str(hpath[0] or "")
        if compact_text(blk_sheet) != target_sheet_key:
            continue

        if sheet_page is None and prov.get("page_no") is not None:
            sheet_page = int(prov["page_no"])

        if prov.get("source_label") == "sheet":
            continue
        if not isinstance(loc, dict) or loc.get("kind") != "sheet":
            continue
        bounds = parse_a1_range(str(loc.get("address") or ""))
        if bounds is None:
            continue

        c0, r0, c1, r1 = bounds
        if not (c0 <= col <= c1 and r0 <= row <= r1):
            continue

        area = (c1 - c0 + 1) * (r1 - r0 + 1)
        # If the cell holds text present inside a containing table, prefer that table over an overlapping figure
        text_hit = 0 if (btype == "table" and len(host_cmp) >= 2 and host_cmp in compact_text(searchable_block_text(blk))) else 1
        type_prio = 0 if btype in ("table", "figure", "formula") else 1
        containing.append(((text_hit, area, type_prio), idx))

    if containing:
        containing.sort(key=lambda t: t[0])
        tgt_idx = containing[0][1]
        t_pno = (blocks[tgt_idx].get("provenance") or {}).get("page_no")
        return tgt_idx, (int(t_pno) if t_pno is not None else sheet_page)
    return None, sheet_page


def _lookup_cell_bbox_in_grids(
    sheet_name: str,
    cell_ref: str,
    sheet_page_grids: tuple[Any, ...],
    pages_by_no: dict[int, tuple[Any, Any]],
) -> tuple[int, list[float]] | None:
    """Resolve exact `(page_no, [x0, y0, x1, y1])` for `cell_ref` using the 2-axis hyperlink probe `SheetPageGrid`."""
    if not sheet_page_grids or not sheet_name or not cell_ref:
        return None
    parsed = parse_a1_ref(cell_ref)
    if parsed is None:
        return None
    col, row = parsed
    target_key = compact_text(sheet_name)

    for g in sheet_page_grids:
        if compact_text(str(getattr(g, "sheet", ""))) != target_key:
            continue
        col_x = getattr(g, "col_x", None) or {}
        row_y = getattr(g, "row_y", None) or {}
        if not col_x or not row_y:
            continue
        if row not in row_y:
            # Interpolate only if row lies within this page's probed vertical span
            r_keys = sorted(row_y)
            if row < r_keys[0] or row > r_keys[-1]:
                continue
            below = max(k for k in r_keys if k <= row)
            above = min(k for k in r_keys if k >= row)
            frac = (row - below) / max(1, above - below)
            y0 = row_y[below][0] + frac * (row_y[above][0] - row_y[below][0])
            y1 = row_y[below][1] + frac * (row_y[above][1] - row_y[below][1])
        else:
            y0, y1 = row_y[row]

        if col not in col_x:
            c_keys = sorted(col_x)
            if col < c_keys[0] or col > c_keys[-1]:
                continue
            left = max(k for k in c_keys if k <= col)
            right = min(k for k in c_keys if k >= col)
            frac = (col - left) / max(1, right - left)
            x0 = col_x[left][0] + frac * (col_x[right][0] - col_x[left][0])
            x1 = col_x[left][1] + frac * (col_x[right][1] - col_x[left][1])
        else:
            x0, x1 = col_x[col]

        pno = int(getattr(g, "page_no", 1))
        pdf_w = float(getattr(g, "page_width", 0.0) or 0.0)
        pdf_h = float(getattr(g, "page_height", 0.0) or 0.0)
        if pdf_w <= 0 or pdf_h <= 0:
            continue
        pw, ph = pages_by_no.get(pno, (pdf_w, pdf_h))
        scaled = scale_pdf_rect_to_page((float(x0), float(y0), float(x1), float(y1)), pdf_w, pdf_h, pw, ph)
        if scaled is not None:
            return pno, scaled
    return None


def _phrase_probes_from_anchor(anchor_text: str) -> list[str]:
    """Build full-phrase PDF search probes (cell value & row/col labels) without splitting into single words."""
    probes: list[str] = []
    if ": " in anchor_text:
        val_part = anchor_text.split(": ", 1)[1].strip()
        if len(val_part) >= 3:
            probes.append(val_part)
    if "(" in anchor_text and ")" in anchor_text:
        inner = anchor_text.split("(", 1)[1].split(")", 1)[0]
        for piece in reversed(inner.split("·")):
            pt = piece.strip()
            if len(pt) >= 3:
                probes.append(pt)
    return probes


def link_xlsx_comments(
    doc: dict[str, Any],
    xlsx_path: str | Path,
    *,
    pdf_path: str | Path | None = None,
    sheet_page_grids: tuple[Any, ...] = (),
) -> list[tuple[CommentItem, int | None, int | None, list[float] | None]]:
    """Extract and strictly link XLSX comments/notes via `provenance.location` (no nearest-block guessing)."""
    items = extract_xlsx_comments(xlsx_path)
    if not items:
        return []

    blocks: list[dict[str, Any]] = doc.get("blocks") or []
    pages_by_no = {
        int(p["page_no"]): (p.get("width"), p.get("height"))
        for p in (doc.get("pages") or [])
        if isinstance(p, dict) and p.get("page_no") is not None
    }

    pdf_p = Path(pdf_path).resolve() if pdf_path else None
    fitz_doc = None
    if pdf_p and pdf_p.is_file():
        try:
            import pymupdf

            fitz_doc = pymupdf.open(str(pdf_p))
        except Exception:
            fitz_doc = None

    results: list[tuple[CommentItem, int | None, int | None, list[float] | None]] = []
    try:
        for item in items:
            tgt_idx, res_page = _match_block_by_sheet_location(
                blocks,
                item.sheet_name,
                item.cell_ref,
                host_text=item.host_text,
            )
            res_bbox: list[float] | None = None

            # 1) Exact cell-level coordinate lookup from 2-axis hyperlink probe (dirty sheets)
            grid_hit = _lookup_cell_bbox_in_grids(item.sheet_name, item.cell_ref, sheet_page_grids, pages_by_no)
            if grid_hit is not None:
                res_page, res_bbox = grid_hit

            if tgt_idx is not None:
                t_prov = blocks[tgt_idx].get("provenance") or {}
                if res_page is None and t_prov.get("page_no") is not None:
                    res_page = int(t_prov["page_no"])
                if res_bbox is None and fitz_doc is not None and res_page is not None:
                    probes = _phrase_probes_from_anchor(item.anchor_text)
                    if probes:
                        found = find_text_rect_in_pdf(
                            fitz_doc,
                            probes,
                            restrict_pages=[res_page],
                        )
                        if found is not None:
                            f_pno, f_rect, pdf_w, pdf_h = found
                            pw, ph = pages_by_no.get(f_pno, (pdf_w, pdf_h))
                            res_bbox = scale_pdf_rect_to_page(f_rect, pdf_w, pdf_h, pw, ph)
                if res_bbox is None and isinstance(t_prov.get("bbox"), list):
                    res_bbox = list(t_prov["bbox"])

            results.append((item, tgt_idx, res_page, res_bbox))
    finally:
        if fitz_doc is not None:
            fitz_doc.close()

    return results
