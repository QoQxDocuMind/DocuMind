"""Excel A1 `SheetLocation` extraction for both clean (Docling) and dirty (Paddle/PDF) branches.

Schema matches `sepaal-agent`'s `SheetLocation`:
    {"kind": "sheet", "sheet": "<sheet_name>", "address": "A3:E11"}  # or single cell "B14"

Two complementary deterministic strategies:
  1. Clean branch (Docling): injects temporary `⟦@A1⟧` / `⟦@A1:B2⟧` cell markers into a
     temp `.xlsx` copy before Docling parsing; `unify/docling.py` strips every marker cleanly
     and aggregates the union A1 bounding range into `provenance["location"]`.
  2. Dirty branch (LibreOffice -> PDF -> PaddleOCR-VL): builds a 2-axis grid probe
     (`max_col + max_row` hyperlinks, avoiding O(rows * cols) annotation overload) to read
     exact PDF column X-intervals and row Y-intervals, shifts them through `pdf_split.py`
     slices, and projects each Paddle block's `bbox` into an exact A1 `SheetLocation`.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_SS_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_XDR_NS = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
_HYPERLINK_REL_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"

_PROBE_URI_PREFIX = "https://documind.local/"
_PROBE_COL_RE = re.compile(r"^https://documind\.local/col/(\d+)$")
_PROBE_ROW_RE = re.compile(r"^https://documind\.local/row/(\d+)$")

_CELL_REF_RE = re.compile(r"^([A-Z]{1,3})(\d{1,7})$")
_A1_RANGE_RE = re.compile(r"^([A-Z]{1,3})(\d{1,7})(?::([A-Z]{1,3})(\d{1,7}))?$")
CELL_MARKER_RE = re.compile(r"⟦@([A-Z]{1,3}\d{1,7}(?::[A-Z]{1,3}\d{1,7})?)⟧")


# ---------------------------------------------------------------------------
# A1 coordinate utilities & SheetLocation helpers
# ---------------------------------------------------------------------------


def col_letters_to_idx(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx


def col_idx_to_letters(idx: int) -> str:
    if idx < 1:
        raise ValueError(f"Column index must be >= 1, got {idx}")
    chars: list[str] = []
    n = idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def parse_a1_ref(ref: str) -> tuple[int, int] | None:
    m = _CELL_REF_RE.match(ref.strip().upper())
    if not m:
        return None
    return col_letters_to_idx(m.group(1)), int(m.group(2))


def parse_a1_range(addr: str) -> tuple[int, int, int, int] | None:
    """Return 1-based inclusive `(left, top, right, bottom)` for an A1 ref or range."""
    m = _A1_RANGE_RE.match(addr.strip().upper())
    if not m:
        return None
    c1, r1 = col_letters_to_idx(m.group(1)), int(m.group(2))
    if m.group(3) and m.group(4):
        c2, r2 = col_letters_to_idx(m.group(3)), int(m.group(4))
    else:
        c2, r2 = c1, r1
    return min(c1, c2), min(r1, r2), max(c1, c2), max(r1, r2)


def format_a1_range(left: int, top: int, right: int, bottom: int) -> str:
    first = f"{col_idx_to_letters(left)}{top}"
    last = f"{col_idx_to_letters(right)}{bottom}"
    return first if first == last else f"{first}:{last}"


def union_a1_addresses(addresses: list[str] | tuple[str, ...]) -> str | None:
    """Return the tightest 1-based inclusive A1 bounding range covering all `addresses`."""
    min_c = min_r = 10**9
    max_c = max_r = 0
    for addr in addresses:
        b = parse_a1_range(addr)
        if b is None:
            continue
        c0, r0, c1, r1 = b
        if c0 < min_c:
            min_c = c0
        if r0 < min_r:
            min_r = r0
        if c1 > max_c:
            max_c = c1
        if r1 > max_r:
            max_r = r1
    if max_c == 0 or max_r == 0:
        return None
    return format_a1_range(min_c, min_r, max_c, max_r)


def make_sheet_location(sheet: str, address: str) -> dict[str, str]:
    """Build a `sepaal-agent`-compatible `SheetLocation` dict."""
    return {
        "kind": "sheet",
        "sheet": sheet,
        "address": address,
    }


def merge_sheet_locations(
    loc1: dict[str, Any] | None,
    loc2: dict[str, Any] | None,
) -> dict[str, str] | None:
    """Union two `SheetLocation` dicts belonging to the same worksheet."""
    if not isinstance(loc1, dict) or not isinstance(loc2, dict):
        return loc1 if isinstance(loc1, dict) else (loc2 if isinstance(loc2, dict) else None)
    if loc1.get("kind") != "sheet" or loc2.get("kind") != "sheet":
        return loc1
    s1 = str(loc1.get("sheet") or "")
    s2 = str(loc2.get("sheet") or "")
    if not s1 or s1 != s2:
        return loc1
    a1 = str(loc1.get("address") or "")
    a2 = str(loc2.get("address") or "")
    merged = union_a1_addresses([a for a in (a1, a2) if a])
    return make_sheet_location(s1, merged) if merged else loc1


def extract_cell_markers(text: str) -> tuple[str, list[str]]:
    """Strip all `⟦@A1⟧` / `⟦@A1:B2⟧` markers from `text` and return `(clean_text, refs)`."""
    if not text or "⟦@" not in text:
        return text, []
    refs = CELL_MARKER_RE.findall(text)
    if not refs:
        return text, []
    cleaned = CELL_MARKER_RE.sub("", text)
    return cleaned, refs


# ---------------------------------------------------------------------------
# Clean branch (Docling): temporary `⟦@A1⟧` marker injection
# ---------------------------------------------------------------------------


def _load_shared_strings(zin: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in zin.namelist():
        return []
    root = ET.fromstring(zin.read("xl/sharedStrings.xml"))
    out: list[str] = []
    for si in root.findall(f"{{{_SS_NS}}}si"):
        out.append("".join(t.text or "" for t in si.findall(f".//{{{_SS_NS}}}t")))
    return out


def _inject_xlsx_cell_markers(src: Path, dst: Path) -> bool:
    """Prepend `⟦@A1⟧` (or `⟦@A1:B2⟧` for merged anchor cells) to every non-empty cell."""
    ET.register_namespace("", _SS_NS)
    ET.register_namespace("r", _REL_NS)
    any_changed = False

    with zipfile.ZipFile(src, "r") as zin:
        shared_texts = _load_shared_strings(zin)
        with zipfile.ZipFile(dst, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                raw = zin.read(item.filename)
                if item.filename.startswith("xl/worksheets/sheet") and item.filename.endswith(".xml"):
                    ws_root = ET.fromstring(raw)
                    merge_anchor_map: dict[str, str] = {}
                    mc_el = ws_root.find(f"{{{_SS_NS}}}mergeCells")
                    if mc_el is not None:
                        for mc in mc_el.findall(f"{{{_SS_NS}}}mergeCell"):
                            ref = (mc.attrib.get("ref") or "").strip().upper()
                            if ":" in ref:
                                anchor = ref.split(":", 1)[0]
                                merge_anchor_map[anchor] = ref

                    ws_changed = False
                    for cell in ws_root.iter(f"{{{_SS_NS}}}c"):
                        cell_ref = (cell.attrib.get("r") or "").strip().upper()
                        if not cell_ref or parse_a1_ref(cell_ref) is None:
                            continue

                        ctype = cell.attrib.get("t", "")
                        val_text = ""
                        if ctype == "s":
                            v_el = cell.find(f"{{{_SS_NS}}}v")
                            if v_el is not None and (v_el.text or "").isdigit():
                                idx = int(v_el.text)
                                val_text = shared_texts[idx] if idx < len(shared_texts) else ""
                        elif ctype == "inlineStr":
                            is_el = cell.find(f"{{{_SS_NS}}}is")
                            if is_el is not None:
                                val_text = "".join(t.text or "" for t in is_el.iter(f"{{{_SS_NS}}}t"))
                        else:
                            v_el = cell.find(f"{{{_SS_NS}}}v")
                            if v_el is not None and v_el.text is not None:
                                val_text = v_el.text

                        if not val_text.strip():
                            continue
                        if "⟦@" in val_text:
                            continue

                        marker_addr = merge_anchor_map.get(cell_ref, cell_ref)
                        new_val = f"⟦@{marker_addr}⟧{val_text}"

                        for tag in (f"{{{_SS_NS}}}v", f"{{{_SS_NS}}}f", f"{{{_SS_NS}}}is"):
                            for old in list(cell.findall(tag)):
                                cell.remove(old)
                        cell.attrib["t"] = "inlineStr"
                        is_el = ET.SubElement(cell, f"{{{_SS_NS}}}is")
                        t_el = ET.SubElement(is_el, f"{{{_SS_NS}}}t")
                        t_el.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
                        t_el.text = new_val
                        ws_changed = True

                    if ws_changed:
                        any_changed = True
                        raw = ET.tostring(ws_root, encoding="utf-8", xml_declaration=True)
                zout.writestr(item, raw)
    return any_changed


@contextmanager
def prepare_xlsx_with_cell_markers(src: Path) -> Iterator[Path]:
    """Yield a temporary `.xlsx` copy with `⟦@A1⟧` cell markers injected before Docling parsing."""
    if src.suffix.lower() != ".xlsx":
        yield src
        return

    tmp_dir = Path(tempfile.mkdtemp(prefix="xlsx_cell_loc_"))
    dst = tmp_dir / src.name
    try:
        changed = _inject_xlsx_cell_markers(src, dst)
        yield dst if changed else src
    except Exception:
        yield src
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Dirty branch (LibreOffice -> PDF -> PaddleOCR-VL): 2-axis grid mapping
# ---------------------------------------------------------------------------


@dataclass
class SheetPageGrid:
    """PDF-point column X-intervals and row Y-intervals for one smart-split PDF page."""

    sheet: str
    page_no: int
    page_width: float
    page_height: float
    col_x: dict[int, tuple[float, float]]
    row_y: dict[int, tuple[float, float]]


def _insert_hyperlinks_element(ws_root: ET.Element, hl_el: ET.Element) -> None:
    """Insert `<hyperlinks>` at the OOXML-valid position inside `<worksheet>`."""
    after_tags = {
        "sheetPr",
        "dimension",
        "sheetViews",
        "sheetFormatPr",
        "cols",
        "sheetData",
        "sheetCalcPr",
        "sheetProtection",
        "protectedRanges",
        "scenarios",
        "autoFilter",
        "sortState",
        "dataConsolidate",
        "customSheetViews",
        "mergeCells",
        "phoneticPr",
        "conditionalFormatting",
        "dataValidations",
    }
    insert_at = len(ws_root)
    for idx, child in enumerate(list(ws_root)):
        local = child.tag.split("}")[-1]
        if local in after_tags:
            insert_at = idx + 1
    ws_root.insert(insert_at, hl_el)


def _drawing_max_bounds(zin: zipfile.ZipFile | None, sheet_path: str | None) -> tuple[int, int]:
    """Return `(max_col, max_row)` covered by any native charts/pictures/shapes anchored on `sheet_path`."""
    if zin is None or not sheet_path:
        return 0, 0
    names = set(zin.namelist())
    sheet_name = Path(sheet_path).name
    rels_path = f"xl/worksheets/_rels/{sheet_name}.rels"
    if rels_path not in names:
        return 0, 0

    max_c = 0
    max_r = 0
    try:
        rels_root = ET.fromstring(zin.read(rels_path))
    except Exception:
        return 0, 0

    for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
        rtype = (rel.attrib.get("Type") or "").lower()
        target = (rel.attrib.get("Target") or "").strip()
        if not rtype.endswith("/relationships/drawing") or not target:
            continue
        norm = target.lstrip("/")
        if norm.startswith("../"):
            norm = "xl/" + norm[3:]
        elif not norm.startswith("xl/"):
            norm = "xl/worksheets/" + norm
        if norm not in names:
            continue
        try:
            d_root = ET.fromstring(zin.read(norm))
        except Exception:
            continue

        for anc in d_root.findall(f"{{{_XDR_NS}}}twoCellAnchor"):
            frm = anc.find(f"{{{_XDR_NS}}}from")
            to = anc.find(f"{{{_XDR_NS}}}to")
            if frm is None or to is None:
                continue
            c0 = int(frm.findtext(f"{{{_XDR_NS}}}col") or "0") + 1
            r0 = int(frm.findtext(f"{{{_XDR_NS}}}row") or "0") + 1
            c1 = int(to.findtext(f"{{{_XDR_NS}}}col") or "0") + 1
            r1 = int(to.findtext(f"{{{_XDR_NS}}}row") or "0") + 1
            max_c = max(max_c, c0, c1)
            max_r = max(max_r, r0, r1)

        for anc in d_root.findall(f"{{{_XDR_NS}}}oneCellAnchor"):
            frm = anc.find(f"{{{_XDR_NS}}}from")
            ext = anc.find(f"{{{_XDR_NS}}}ext")
            if frm is None:
                continue
            c0 = int(frm.findtext(f"{{{_XDR_NS}}}col") or "0") + 1
            r0 = int(frm.findtext(f"{{{_XDR_NS}}}row") or "0") + 1
            cx = int(ext.attrib.get("cx") or "0") if ext is not None else 0
            cy = int(ext.attrib.get("cy") or "0") if ext is not None else 0
            span_c = max(1, math.ceil(cx / 609600.0)) + 1
            span_r = max(1, math.ceil(cy / 190500.0)) + 1
            max_c = max(max_c, c0 + span_c - 1)
            max_r = max(max_r, r0 + span_r - 1)
    return max_c, max_r


def _sheet_used_bounds_and_hidden(
    ws_root: ET.Element,
    *,
    zin: zipfile.ZipFile | None = None,
    sheet_path: str | None = None,
) -> tuple[int, int, set[int], set[int], dict[int, int]]:
    """Return `(max_col, max_row, hidden_cols, hidden_rows, row_anchor_col)` for a worksheet."""
    hidden_cols: set[int] = set()
    cols_el = ws_root.find(f"{{{_SS_NS}}}cols")
    if cols_el is not None:
        for col in cols_el.findall(f"{{{_SS_NS}}}col"):
            if col.attrib.get("hidden") in ("1", "true"):
                cmin = int(col.attrib.get("min") or "1")
                cmax = int(col.attrib.get("max") or str(cmin))
                if cmax - cmin <= 2000:
                    hidden_cols.update(range(cmin, cmax + 1))

    max_col = 0
    max_row = 0

    vert_merged_cells: set[tuple[int, int]] = set()
    mc_el = ws_root.find(f"{{{_SS_NS}}}mergeCells")
    if mc_el is not None:
        for mc in mc_el.findall(f"{{{_SS_NS}}}mergeCell"):
            b = parse_a1_range(mc.attrib.get("ref") or "")
            if b is not None:
                c0, r0, c1, r1 = b
                max_col = max(max_col, c1)
                max_row = max(max_row, r1)
                if r1 > r0:
                    for rr in range(r0, r1 + 1):
                        for cc in range(c0, c1 + 1):
                            vert_merged_cells.add((cc, rr))

    hidden_rows: set[int] = set()
    row_anchor_col: dict[int, int] = {}
    sd = ws_root.find(f"{{{_SS_NS}}}sheetData")
    if sd is not None:
        for row in sd.findall(f"{{{_SS_NS}}}row"):
            r_str = row.attrib.get("r")
            if not (r_str and r_str.isdigit()):
                continue
            r_idx = int(r_str)
            max_row = max(max_row, r_idx)
            if row.attrib.get("hidden") in ("1", "true"):
                hidden_rows.add(r_idx)
                continue
            for cell in row.findall(f"{{{_SS_NS}}}c"):
                parsed = parse_a1_ref(cell.attrib.get("r") or "")
                if parsed is None:
                    continue
                c_idx, _ = parsed
                max_col = max(max_col, c_idx)
                if c_idx in hidden_cols:
                    continue
                has_val = (
                    cell.find(f"{{{_SS_NS}}}v") is not None
                    or cell.find(f"{{{_SS_NS}}}is") is not None
                )
                if has_val and (c_idx, r_idx) not in vert_merged_cells and r_idx not in row_anchor_col:
                    row_anchor_col[r_idx] = c_idx

    # Include bounds of native charts, pictures, and shapes anchored beyond the last text cell
    d_col, d_row = _drawing_max_bounds(zin, sheet_path)
    max_col = max(max_col, d_col)
    max_row = max(max_row, d_row)

    # Only fall back to `<dimension>` if sheetData & mergeCells had no coordinates (avoids 1,048,576-row phantom dims)
    if max_col == 0 or max_row == 0:
        dim_el = ws_root.find(f"{{{_SS_NS}}}dimension")
        if dim_el is not None:
            b = parse_a1_range(dim_el.attrib.get("ref") or "")
            if b is not None:
                max_col = max(max_col, b[2])
                max_row = max(max_row, b[3])

    col_cap = max(50, int(os.getenv("XLSX_PROBE_MAX_COLS", "500")))
    row_cap = max(500, int(os.getenv("XLSX_PROBE_MAX_ROWS", "20000")))
    return min(max(1, max_col), col_cap), min(max(1, max_row), row_cap), hidden_cols, hidden_rows, row_anchor_col


def prepare_probe_tall_xlsx(tall_xlsx: Path, probe_xlsx: Path) -> None:
    """Create a 2-axis hyperlink probe copy of an already-prepared `tall_xlsx`.

    Adds at most `max_col + max_row` external hyperlinks (`https://documind.local/col/<c>` on
    row `max_row + 1` and `https://documind.local/row/<r>` on one non-merged cell per visible
    row) without adding columns or altering wrapped text heights, so LibreOffice keeps the
    exact same `fitToWidth=1` scale factor as `tall_xlsx`.
    """
    ET.register_namespace("", _SS_NS)
    ET.register_namespace("r", _REL_NS)

    with zipfile.ZipFile(tall_xlsx, "r") as zin:
        names = set(zin.namelist())
        updated_files: dict[str, bytes] = {}

        for sheet_path in sorted(
            n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")
        ):
            ws_root = ET.fromstring(zin.read(sheet_path))
            sd = ws_root.find(f"{{{_SS_NS}}}sheetData")
            if sd is None:
                continue

            max_col, max_row, hidden_cols, hidden_rows, row_anchor_col = _sheet_used_bounds_and_hidden(
                ws_root, zin=zin, sheet_path=sheet_path
            )
            visible_cols = [c for c in range(1, max_col + 1) if c not in hidden_cols]
            visible_rows = [r for r in range(1, max_row + 1) if r not in hidden_rows]
            if not visible_cols or not visible_rows:
                continue

            # Index existing rows and cells
            rows_by_num: dict[int, ET.Element] = {}
            cells_by_ref: dict[str, ET.Element] = {}
            for row_el in sd.findall(f"{{{_SS_NS}}}row"):
                r_str = row_el.attrib.get("r")
                if r_str and r_str.isdigit():
                    rows_by_num[int(r_str)] = row_el
                    for c_el in row_el.findall(f"{{{_SS_NS}}}c"):
                        cref = (c_el.attrib.get("r") or "").strip().upper()
                        if cref:
                            cells_by_ref[cref] = c_el

            # Prepare sheet rels
            sheet_file = Path(sheet_path).name
            rels_path = f"xl/worksheets/_rels/{sheet_file}.rels"
            if rels_path in names:
                rels_root = ET.fromstring(zin.read(rels_path))
            else:
                rels_root = ET.Element(f"{{{_PKG_REL_NS}}}Relationships")

            used_rids = {el.attrib.get("Id", "") for el in rels_root}
            next_rid_num = 9000

            def _alloc_rel(target_uri: str) -> str:
                nonlocal next_rid_num
                while f"rIdDM{next_rid_num}" in used_rids:
                    next_rid_num += 1
                rid = f"rIdDM{next_rid_num}"
                used_rids.add(rid)
                next_rid_num += 1
                ET.SubElement(
                    rels_root,
                    f"{{{_PKG_REL_NS}}}Relationship",
                    {
                        "Id": rid,
                        "Type": _HYPERLINK_REL_TYPE,
                        "Target": target_uri,
                        "TargetMode": "External",
                    },
                )
                return rid

            # Strip any pre-existing hyperlinks on the probe copy so probe URIs never collide
            old_hl = ws_root.find(f"{{{_SS_NS}}}hyperlinks")
            if old_hl is not None:
                ws_root.remove(old_hl)
            hl_el = ET.Element(f"{{{_SS_NS}}}hyperlinks")

            def _ensure_cell_nonempty(c_idx: int, r_idx: int) -> str:
                ref = f"{col_idx_to_letters(c_idx)}{r_idx}"
                row_el = rows_by_num.get(r_idx)
                if row_el is None:
                    row_el = ET.SubElement(sd, f"{{{_SS_NS}}}row", {"r": str(r_idx)})
                    rows_by_num[r_idx] = row_el
                c_el = cells_by_ref.get(ref)
                if c_el is None:
                    c_el = ET.SubElement(row_el, f"{{{_SS_NS}}}c", {"r": ref, "t": "inlineStr"})
                    is_el = ET.SubElement(c_el, f"{{{_SS_NS}}}is")
                    t_el = ET.SubElement(is_el, f"{{{_SS_NS}}}t")
                    t_el.text = "."
                    cells_by_ref[ref] = c_el
                elif c_el.find(f"{{{_SS_NS}}}v") is None and c_el.find(f"{{{_SS_NS}}}is") is None:
                    c_el.attrib["t"] = "inlineStr"
                    is_el = ET.SubElement(c_el, f"{{{_SS_NS}}}is")
                    t_el = ET.SubElement(is_el, f"{{{_SS_NS}}}t")
                    t_el.text = "."
                return ref

            # 1. Row-axis probes (1 hyperlink per visible row, keeping total column count unchanged)
            fallback_col = visible_cols[0]
            for r_idx in visible_rows:
                c_idx = row_anchor_col.get(r_idx, fallback_col)
                ref = _ensure_cell_nonempty(c_idx, r_idx)
                rid = _alloc_rel(f"{_PROBE_URI_PREFIX}row/{r_idx}")
                ET.SubElement(hl_el, f"{{{_SS_NS}}}hyperlink", {"ref": ref, f"{{{_REL_NS}}}id": rid})

            # 2. Column-axis probes on synthetic row `max_row + 1` (zero impact on fitToWidth=1)
            probe_row = max_row + 1
            for c_idx in visible_cols:
                ref = _ensure_cell_nonempty(c_idx, probe_row)
                rid = _alloc_rel(f"{_PROBE_URI_PREFIX}col/{c_idx}")
                ET.SubElement(hl_el, f"{{{_SS_NS}}}hyperlink", {"ref": ref, f"{{{_REL_NS}}}id": rid})

            # Keep `<row>` elements ordered by row index
            ordered_rows = [rows_by_num[k] for k in sorted(rows_by_num)]
            for child in list(sd):
                sd.remove(child)
            for row_el in ordered_rows:
                sd.append(row_el)

            _insert_hyperlinks_element(ws_root, hl_el)

            ET.register_namespace("", _SS_NS)
            ET.register_namespace("r", _REL_NS)
            updated_files[sheet_path] = ET.tostring(ws_root, encoding="utf-8", xml_declaration=True)

            ET.register_namespace("", _PKG_REL_NS)
            updated_files[rels_path] = ET.tostring(rels_root, encoding="utf-8", xml_declaration=True)

        with zipfile.ZipFile(probe_xlsx, "w", compression=zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                if item.filename in updated_files:
                    zout.writestr(item.filename, updated_files.pop(item.filename))
                else:
                    zout.writestr(item, zin.read(item.filename))
            for new_path, new_bytes in updated_files.items():
                zout.writestr(new_path, new_bytes)


def extract_tall_page_axes(probe_page) -> tuple[dict[int, tuple[float, float]], dict[int, tuple[float, float]]]:
    """Read `col -> (x0, x1)` and `row -> (y0, y1)` intervals from a LibreOffice probe PDF page."""
    col_rects: dict[int, tuple[float, float]] = {}
    row_rects: dict[int, tuple[float, float]] = {}

    for link in probe_page.get_links() or ():
        uri = str(link.get("uri") or "")
        rect = link.get("from")
        if not uri or rect is None:
            continue
        m_c = _PROBE_COL_RE.match(uri)
        if m_c:
            c_idx = int(m_c.group(1))
            col_rects[c_idx] = (float(rect.x0), float(rect.x1))
            continue
        m_r = _PROBE_ROW_RE.match(uri)
        if m_r:
            r_idx = int(m_r.group(1))
            row_rects[r_idx] = (float(rect.y0), float(rect.y1))

    # Expand narrow text-run link rects into contiguous full column/row intervals
    col_intervals: dict[int, tuple[float, float]] = {}
    sorted_cols = sorted(col_rects)
    for i, c_idx in enumerate(sorted_cols):
        x0, x1 = col_rects[c_idx]
        if i + 1 < len(sorted_cols):
            nxt_x0 = col_rects[sorted_cols[i + 1]][0]
            if nxt_x0 > x0:
                x1 = max(x1, nxt_x0)
        elif i > 0:
            prev_w = col_intervals[sorted_cols[i - 1]][1] - col_intervals[sorted_cols[i - 1]][0]
            x1 = max(x1, x0 + max(prev_w, 24.0))
        col_intervals[c_idx] = (x0, x1)

    row_intervals: dict[int, tuple[float, float]] = {}
    sorted_rows = sorted(row_rects)
    for i, r_idx in enumerate(sorted_rows):
        y0, y1 = row_rects[r_idx]
        if i + 1 < len(sorted_rows):
            nxt_y0 = row_rects[sorted_rows[i + 1]][0]
            if nxt_y0 > y0:
                y1 = max(y1, nxt_y0)
        elif i > 0:
            prev_h = row_intervals[sorted_rows[i - 1]][1] - row_intervals[sorted_rows[i - 1]][0]
            y1 = max(y1, y0 + max(prev_h, 12.0))
        row_intervals[r_idx] = (y0, y1)

    return col_intervals, row_intervals


def slice_sheet_axes(
    sheet: str,
    col_x: dict[int, tuple[float, float]],
    row_y: dict[int, tuple[float, float]],
    slices: list[tuple[float, float]],
    start_page: int,
    content_w: float,
) -> list[SheetPageGrid]:
    """Shift tall-page row Y-intervals into each smart-split slice page `[0, slice_h]`."""
    grids: list[SheetPageGrid] = []
    for idx, (sy0, sy1) in enumerate(slices):
        slice_h = sy1 - sy0
        page_rows: dict[int, tuple[float, float]] = {}
        for r_idx, (ry0, ry1) in row_y.items():
            if ry1 <= sy0 or ry0 >= sy1:
                continue
            page_rows[r_idx] = (max(0.0, ry0 - sy0), min(slice_h, ry1 - sy0))
        grids.append(
            SheetPageGrid(
                sheet=sheet,
                page_no=start_page + idx,
                page_width=content_w,
                page_height=slice_h,
                col_x=dict(col_x),
                row_y=page_rows,
            )
        )
    return grids


def project_bbox_to_sheet_location(
    bbox: list[float] | tuple[float, ...] | None,
    grid: SheetPageGrid,
    *,
    paddle_page_w: float | None = None,
    paddle_page_h: float | None = None,
) -> dict[str, str] | None:
    """Project a Paddle block `bbox` (in Paddle pixel space) onto `grid` (in PDF points)."""
    if not bbox or len(bbox) < 4 or not grid.col_x or not grid.row_y:
        return None

    sx = (grid.page_width / float(paddle_page_w)) if (paddle_page_w and float(paddle_page_w) > 0) else 1.0
    sy = (grid.page_height / float(paddle_page_h)) if (paddle_page_h and float(paddle_page_h) > 0) else 1.0

    bx0 = float(bbox[0]) * sx
    by0 = float(bbox[1]) * sy
    bx1 = float(bbox[2]) * sx
    by1 = float(bbox[3]) * sy
    if bx1 <= bx0 or by1 <= by0:
        return None

    # Require meaningful overlap (at least 15% of cell width/height or 2pt) to avoid border bleed
    hit_cols: list[int] = []
    for c_idx, (cx0, cx1) in grid.col_x.items():
        ov = min(bx1, cx1) - max(bx0, cx0)
        cw = max(1.0, cx1 - cx0)
        if ov >= min(2.0, 0.25 * cw) and ov / cw >= 0.12:
            hit_cols.append(c_idx)
    if not hit_cols:
        cx_mid = 0.5 * (bx0 + bx1)
        nearest_c = min(grid.col_x, key=lambda c: abs(0.5 * (grid.col_x[c][0] + grid.col_x[c][1]) - cx_mid))
        hit_cols = [nearest_c]

    hit_rows: list[int] = []
    for r_idx, (ry0, ry1) in grid.row_y.items():
        ov = min(by1, ry1) - max(by0, ry0)
        rh = max(1.0, ry1 - ry0)
        if ov >= min(1.5, 0.25 * rh) and ov / rh >= 0.12:
            hit_rows.append(r_idx)
    if not hit_rows:
        cy_mid = 0.5 * (by0 + by1)
        nearest_r = min(grid.row_y, key=lambda r: abs(0.5 * (grid.row_y[r][0] + grid.row_y[r][1]) - cy_mid))
        hit_rows = [nearest_r]

    addr = format_a1_range(min(hit_cols), min(hit_rows), max(hit_cols), max(hit_rows))
    return make_sheet_location(grid.sheet, addr)


# ---------------------------------------------------------------------------
# XML boundary snap for dirty-branch SheetLocation (±1 row/col OCR bleed fix)
# ---------------------------------------------------------------------------


@dataclass
class SheetOccupancy:
    """Lightweight cell occupancy & border map for snapping OCR-projected A1 ranges."""

    non_empty_cells: set[tuple[int, int]]
    bordered_cells: set[tuple[int, int]]


def _load_bordered_xf_ids(zin: zipfile.ZipFile) -> set[int]:
    if "xl/styles.xml" not in zin.namelist():
        return set()
    root = ET.fromstring(zin.read("xl/styles.xml"))
    bordered_ids: set[int] = set()
    borders_el = root.find(f"{{{_SS_NS}}}borders")
    if borders_el is not None:
        for idx, bdr in enumerate(borders_el.findall(f"{{{_SS_NS}}}border")):
            if idx == 0:
                continue
            active_sides = 0
            for side in ("left", "right", "top", "bottom"):
                s_el = bdr.find(f"{{{_SS_NS}}}{side}")
                if s_el is not None and (s_el.attrib.get("style") or "").lower() not in ("", "none"):
                    active_sides += 1
            if active_sides >= 2:
                bordered_ids.add(idx)

    bordered_xfs: set[int] = set()
    xfs_el = root.find(f"{{{_SS_NS}}}cellXfs")
    if xfs_el is not None:
        for idx, xf in enumerate(xfs_el.findall(f"{{{_SS_NS}}}xf")):
            bid = int(xf.attrib.get("borderId") or "0")
            if bid in bordered_ids:
                bordered_xfs.add(idx)
    return bordered_xfs


def load_xlsx_sheet_occupancy_from_zip(zin: zipfile.ZipFile) -> dict[str, SheetOccupancy]:
    """Load per-sheet non-empty (with merged-cell expansion) and bordered cell coordinates from an open ZIP."""
    out: dict[str, SheetOccupancy] = {}
    try:
        names = set(zin.namelist())
        if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
            return {}

        bordered_xfs = _load_bordered_xf_ids(zin)
        shared_strings = _load_shared_strings(zin)

        rels_root = ET.fromstring(zin.read("xl/_rels/workbook.xml.rels"))
        rid_to_path: dict[str, str] = {}
        for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
            rid = rel.attrib.get("Id") or ""
            target = (rel.attrib.get("Target") or "").lstrip("/")
            if rid and target:
                rid_to_path[rid] = target if target.startswith("xl/") else f"xl/{target}"

        wb_root = ET.fromstring(zin.read("xl/workbook.xml"))
        for sh in wb_root.findall(f".//{{{_SS_NS}}}sheet"):
            sname = sh.attrib.get("name") or ""
            rid = sh.attrib.get(f"{{{_REL_NS}}}id") or ""
            ws_path = rid_to_path.get(rid, "")
            if not sname or ws_path not in names:
                continue

            ws_root = ET.fromstring(zin.read(ws_path))
            non_empty: set[tuple[int, int]] = set()
            bordered: set[tuple[int, int]] = set()

            sd = ws_root.find(f"{{{_SS_NS}}}sheetData")
            if sd is not None:
                for cell in sd.iter(f"{{{_SS_NS}}}c"):
                    parsed = parse_a1_ref(cell.attrib.get("r") or "")
                    if parsed is None:
                        continue
                    xf_id = int(cell.attrib.get("s") or "0")
                    if xf_id in bordered_xfs:
                        bordered.add(parsed)
                    ctype = cell.attrib.get("t") or ""
                    val_text = ""
                    if ctype == "s":
                        v_el = cell.find(f"{{{_SS_NS}}}v")
                        if v_el is not None and (v_el.text or "").isdigit():
                            si = int(v_el.text)
                            val_text = shared_strings[si] if si < len(shared_strings) else ""
                    elif ctype == "inlineStr":
                        is_el = cell.find(f"{{{_SS_NS}}}is")
                        if is_el is not None:
                            val_text = "".join(t.text or "" for t in is_el.iter(f"{{{_SS_NS}}}t"))
                    else:
                        v_el = cell.find(f"{{{_SS_NS}}}v")
                        if v_el is not None and v_el.text is not None:
                            val_text = v_el.text
                    if val_text.strip() or cell.find(f"{{{_SS_NS}}}f") is not None:
                        non_empty.add(parsed)

            mc_el = ws_root.find(f"{{{_SS_NS}}}mergeCells")
            if mc_el is not None:
                for mc in mc_el.findall(f"{{{_SS_NS}}}mergeCell"):
                    b = parse_a1_range(mc.attrib.get("ref") or "")
                    if b is None:
                        continue
                    c0, r0, c1, r1 = b
                    anchor = (c0, r0)
                    if anchor in non_empty:
                        for rr in range(r0, r1 + 1):
                            for cc in range(c0, c1 + 1):
                                non_empty.add((cc, rr))
                    if anchor in bordered:
                        for rr in range(r0, r1 + 1):
                            for cc in range(c0, c1 + 1):
                                bordered.add((cc, rr))

            out[sname] = SheetOccupancy(non_empty_cells=non_empty, bordered_cells=bordered)
    except Exception:
        return {}
    return out


def load_xlsx_sheet_occupancy(xlsx_path: str | Path) -> dict[str, SheetOccupancy]:
    """Load per-sheet non-empty and bordered cell coordinates from an `.xlsx` file."""
    src = Path(xlsx_path)
    if not src.exists() or src.suffix.lower() != ".xlsx":
        return {}
    try:
        with zipfile.ZipFile(src, "r") as zin:
            return load_xlsx_sheet_occupancy_from_zip(zin)
    except Exception:
        return {}


def trim_table_sheet_location(
    loc: dict[str, str] | None,
    occ: SheetOccupancy | None,
) -> dict[str, str] | None:
    """Tighten a table `SheetLocation` by trimming completely empty outer columns (left/right) and
    outer rows (top/bottom) based strictly on `occ.non_empty_cells` (merged cells already expanded).

    If no non-empty cells exist inside the range (e.g. a raster picture of a table), returns `loc` unchanged.
    """
    if not loc or occ is None or loc.get("kind") != "sheet":
        return loc
    bounds = parse_a1_range(loc.get("address") or "")
    if bounds is None:
        return loc
    left, top, right, bottom = bounds
    non_empty = occ.non_empty_cells
    if not non_empty:
        return loc

    min_c: int | None = None
    max_c: int | None = None
    min_r: int | None = None
    max_r: int | None = None
    for c, r in non_empty:
        if left <= c <= right and top <= r <= bottom:
            if min_c is None or c < min_c:
                min_c = c
            if max_c is None or c > max_c:
                max_c = c
            if min_r is None or r < min_r:
                min_r = r
            if max_r is None or r > max_r:
                max_r = r

    if min_c is None or max_c is None or min_r is None or max_r is None:
        return loc
    return make_sheet_location(loc["sheet"], format_a1_range(min_c, min_r, max_c, max_r))


def snap_sheet_location_to_xml(
    loc: dict[str, str] | None,
    occ: SheetOccupancy | None,
    *,
    block_type: str,
) -> dict[str, str] | None:
    """Snap an OCR-projected `SheetLocation` to tight XML cell/border bounds (±1 row/col fix)."""
    if not loc or occ is None or loc.get("kind") != "sheet":
        return loc
    # Floating visuals (figures, charts, diagrams, formulas) often sit over empty cells
    if block_type in ("figure", "formula"):
        return loc

    bounds = parse_a1_range(loc.get("address") or "")
    if bounds is None:
        return loc
    left, top, right, bottom = bounds
    occupied = occ.non_empty_cells | occ.bordered_cells

    def _row_has(r: int, cells: set[tuple[int, int]]) -> bool:
        return any((c, r) in cells for c in range(left, right + 1))

    def _col_has(c: int, cells: set[tuple[int, int]]) -> bool:
        return any((c, r) in cells for r in range(top, bottom + 1))

    # 1. Trim completely empty outer rows & columns (never collapse below 1x1)
    while top < bottom and not _row_has(top, occupied):
        top += 1
    while bottom > top and not _row_has(bottom, occupied):
        bottom -= 1
    while left < right and not _col_has(left, occupied):
        left += 1
    while right > left and not _col_has(right, occupied):
        right -= 1

    # 2. For tables, shed adjacent non-bordered title/spacer rows at top or bottom edges
    if block_type == "table":
        while top < bottom and not _row_has(top, occ.bordered_cells) and _row_has(top + 1, occ.bordered_cells):
            top += 1
        while bottom > top and not _row_has(bottom, occ.bordered_cells) and _row_has(bottom - 1, occ.bordered_cells):
            bottom -= 1
        while left < right and not _col_has(left, occ.bordered_cells) and _col_has(left + 1, occ.bordered_cells):
            left += 1
        while right > left and not _col_has(right, occ.bordered_cells) and _col_has(right - 1, occ.bordered_cells):
            right -= 1

    return make_sheet_location(loc["sheet"], format_a1_range(left, top, right, bottom))
