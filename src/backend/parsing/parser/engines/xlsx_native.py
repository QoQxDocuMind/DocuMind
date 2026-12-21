"""Custom OOXML `.xlsx` table & text parser (pure stdlib `zipfile` + `ElementTree`).

Opens the `.xlsx` ZIP archive **once** via `XlsxContext` and extracts:
  - Formatted cell values (`sharedStrings` with run-level `<strike/>`, `numFmt` for `%`/dates/numbers/currency).
  - Declared Excel tables (`xl/tables/table*.xml`), bordered table regions, and unbordered connected-component tables.
  - Automatic sparse empty-column / empty-row compression while preserving exact `rowspan` / `colspan`.
  - Standalone headings & paragraphs outside tables.
  - 100%-exact `SheetLocation` A1 addresses for every block, directly in Unified Schema v1.0.0.
"""

from __future__ import annotations

import datetime as _dt
import html as _html
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from backend.parsing.parser.unify.utils import SCHEMA_VERSION
from backend.parsing.post_processing.annotate.xlsx.location import make_sheet_location, parse_a1_ref

_SS_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_XDR_NS = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"

# Standard Excel built-in number format codes (ECMA-376 §18.8.30)
_BUILTIN_NUM_FMTS: dict[int, str] = {
    0: "General",
    1: "0",
    2: "0.00",
    3: "#,##0",
    4: "#,##0.00",
    9: "0%",
    10: "0.00%",
    11: "0.00E+00",
    14: "yyyy-mm-dd",
    15: "d-mmm-yy",
    16: "d-mmm",
    17: "mmm-yy",
    18: "h:mm AM/PM",
    19: "h:mm:ss AM/PM",
    20: "h:mm",
    21: "h:mm:ss",
    22: "yyyy-mm-dd h:mm",
    37: "#,##0 ;(#,##0)",
    38: "#,##0 ;[Red](#,##0)",
    39: "#,##0.00;(#,##0.00)",
    40: "#,##0.00;[Red](#,##0.00)",
    45: "mm:ss",
    46: "[h]:mm:ss",
    47: "mmss.0",
    48: "##0.0E+0",
    49: "@",
}

_DATE_TOKEN_RE = re.compile(r"(?i)(?:yyyy|yy|mm|dd|hh|ss|am/pm)")
_EXCEL_EPOCH_1900 = _dt.datetime(1899, 12, 30)
_EXCEL_EPOCH_1904 = _dt.datetime(1904, 1, 1)


def _col_letter(col_1based: int) -> str:
    n = max(1, col_1based)
    chars: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(ord("A") + rem))
    return "".join(reversed(chars))


def _a1_range(c0: int, r0: int, c1: int, r1: int) -> str:
    if c0 == c1 and r0 == r1:
        return f"{_col_letter(c0)}{r0}"
    return f"{_col_letter(c0)}{r0}:{_col_letter(c1)}{r1}"


def _clean_float_str(val: float, decimals: int | None = None, *, thousands: bool = False) -> str:
    if decimals is not None:
        fmt = f"{{:,.{decimals}f}}" if thousands else f"{{:.{decimals}f}}"
        return fmt.format(val)
    # Clean IEEE-754 float noise (e.g. 0.30000000000000004 -> 0.3)
    if abs(val - round(val)) < 1e-11 and abs(val) < 1e15:
        s = f"{int(round(val)):,}" if thousands else str(int(round(val)))
        return s
    s = f"{val:.10g}"
    if "e" not in s and "E" not in s:
        if thousands and "." in s:
            ip, fp = s.split(".", 1)
            return f"{int(ip):,}.{fp}"
        if thousands:
            return f"{int(s):,}"
    return s


def _format_numeric_value(raw: str, num_fmt: str, *, date_1904: bool = False) -> str:
    try:
        val = float(raw)
    except ValueError:
        return raw

    if not num_fmt or num_fmt == "General" or num_fmt == "@":
        return _clean_float_str(val)

    # Strip quoted literals and color/locale tags for format inspection
    primary = num_fmt.split(";")[0]
    cleaned = re.sub(r'"[^"]*"', "", primary)
    cleaned = re.sub(r"\[[^\]]*\]", "", cleaned).strip()

    # Percentage format
    if "%" in cleaned:
        pct = val * 100.0
        m_dec = re.search(r"\.(0+)", cleaned)
        dec = len(m_dec.group(1)) if m_dec else (0 if "0%" in cleaned else None)
        return f"{_clean_float_str(pct, dec)}%"

    # Date/time serial number
    if _DATE_TOKEN_RE.search(cleaned) and 0 <= val <= 2958465:
        try:
            epoch = _EXCEL_EPOCH_1904 if date_1904 else _EXCEL_EPOCH_1900
            dt = epoch + _dt.timedelta(days=val)
            has_date = any(tok in cleaned.lower() for tok in ("y", "d"))
            has_time = any(tok in cleaned.lower() for tok in ("h", "s"))
            if has_date and has_time:
                return dt.strftime("%Y-%m-%d %H:%M")
            if has_date:
                return dt.strftime("%Y-%m-%d")
            if has_time:
                return dt.strftime("%H:%M:%S")
        except Exception:
            pass

    # Scientific notation
    if "E+" in cleaned or "e+" in cleaned:
        m_dec = re.search(r"\.(0+)", cleaned)
        dec = len(m_dec.group(1)) if m_dec else 2
        return f"{val:.{dec}E}"

    # Fixed decimal / thousands / currency
    thousands = "," in cleaned
    m_dec = re.search(r"\.(0+)", cleaned)
    dec = len(m_dec.group(1)) if m_dec else (0 if re.search(r"[#0]$", cleaned) else None)
    num_s = _clean_float_str(val, dec, thousands=thousands)

    # Preserve leading currency symbol ($, ¥, €, £, ₫)
    m_cur = re.search(r"([$¥€£₫])", primary)
    if m_cur:
        sym = m_cur.group(1)
        if num_s.startswith("-"):
            return f"-{sym}{num_s[1:]}"
        return f"{sym}{num_s}"
    return num_s


@dataclass(frozen=True)
class StyleInfo:
    num_fmt: str = "General"
    bold: bool = False
    italic: bool = False
    strike: bool = False
    has_border: bool = False
    border_top: bool = False
    border_bottom: bool = False
    border_left: bool = False
    border_right: bool = False
    has_fill: bool = False


@dataclass
class CellData:
    col: int
    row: int
    text: str
    style: StyleInfo = field(default_factory=StyleInfo)
    is_formula: bool = False


@dataclass(frozen=True)
class SheetMeta:
    name: str
    xml_path: str
    state: str
    is_chartsheet: bool = False


@dataclass
class SheetGrid:
    meta: SheetMeta
    cells: dict[tuple[int, int], CellData] = field(default_factory=dict)
    styled_empty: set[tuple[int, int]] = field(default_factory=set)
    merges: list[tuple[int, int, int, int]] = field(default_factory=list)
    merge_by_anchor: dict[tuple[int, int], tuple[int, int, int, int]] = field(default_factory=dict)
    merge_owner: dict[tuple[int, int], tuple[int, int]] = field(default_factory=dict)
    declared_tables: list[tuple[int, int, int, int, str]] = field(default_factory=list)
    drawing_anchors: list[tuple[str, int, int, int, int]] = field(default_factory=list)


class XlsxContext:
    """Single-open OOXML workbook context shared across inspection, custom table parsing, and layout stripping."""

    def __init__(self, src_path: str | Path) -> None:
        self.src_path = Path(src_path).resolve()
        self.date_1904: bool = False
        self.sheets_meta: list[SheetMeta] = []
        self.shared_strings: list[str] = []
        self.styles: list[StyleInfo] = [StyleInfo()]
        self._sheet_cache: dict[str, SheetGrid] = {}
        self._load_workbook_core()

    def _load_workbook_core(self) -> None:
        with zipfile.ZipFile(self.src_path, "r") as zf:
            names = set(zf.namelist())
            if "xl/workbook.xml" not in names:
                return

            rid_to_path: dict[str, str] = {}
            if "xl/_rels/workbook.xml.rels" in names:
                try:
                    rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
                    for rel in rels_root.findall(f"{{{_PKG_NS}}}Relationship"):
                        rid = rel.attrib.get("Id") or ""
                        tgt = (rel.attrib.get("Target") or "").strip()
                        if rid and tgt:
                            full = (
                                tgt.lstrip("/")
                                if tgt.startswith("/")
                                else posixpath.normpath(posixpath.join("xl", tgt)).lstrip("/")
                            )
                            rid_to_path[rid] = full
                except ET.ParseError:
                    pass

            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            wb_pr = wb_root.find(f"{{{_SS_NS}}}workbookPr")
            if wb_pr is not None and (wb_pr.attrib.get("date1904") or "").lower() in ("1", "true"):
                self.date_1904 = True

            for sh in wb_root.findall(f".//{{{_SS_NS}}}sheet"):
                sname = sh.attrib.get("name") or ""
                rid = sh.attrib.get(f"{{{_REL_NS}}}id") or ""
                state = sh.attrib.get("state") or "visible"
                spath = rid_to_path.get(rid, "")
                if sname:
                    self.sheets_meta.append(
                        SheetMeta(
                            name=sname,
                            xml_path=spath,
                            state=state,
                            is_chartsheet="chartsheets/" in spath,
                        )
                    )

            if "xl/sharedStrings.xml" in names:
                self._parse_shared_strings(zf.read("xl/sharedStrings.xml"))
            if "xl/styles.xml" in names:
                self._parse_styles(zf.read("xl/styles.xml"))

    def _parse_shared_strings(self, data: bytes) -> None:
        try:
            root = ET.fromstring(data)
        except ET.ParseError:
            return
        out: list[str] = []
        for si in root.findall(f"{{{_SS_NS}}}si"):
            runs = si.findall(f"{{{_SS_NS}}}r")
            if runs:
                parts: list[str] = []
                for r in runs:
                    t_el = r.find(f"{{{_SS_NS}}}t")
                    txt = t_el.text or "" if t_el is not None else ""
                    if not txt:
                        continue
                    rpr = r.find(f"{{{_SS_NS}}}rPr")
                    strike = False
                    if rpr is not None:
                        st = rpr.find(f"{{{_SS_NS}}}strike")
                        if st is not None and (st.attrib.get("val") or "1").lower() not in ("0", "false"):
                            strike = True
                    parts.append(f"~~{txt}~~" if strike and txt.strip() else txt)
                out.append("".join(parts))
            else:
                out.append("".join(t.text or "" for t in si.findall(f".//{{{_SS_NS}}}t")))
        self.shared_strings = out

    def _parse_styles(self, data: bytes) -> None:
        try:
            root = ET.fromstring(data)
        except ET.ParseError:
            return

        num_fmts = dict(_BUILTIN_NUM_FMTS)
        nf_el = root.find(f"{{{_SS_NS}}}numFmts")
        if nf_el is not None:
            for nf in nf_el.findall(f"{{{_SS_NS}}}numFmt"):
                try:
                    fid = int(nf.attrib.get("numFmtId") or "-1")
                    code = nf.attrib.get("formatCode") or ""
                    if fid >= 0:
                        num_fmts[fid] = code
                except ValueError:
                    pass

        fonts: list[tuple[bool, bool, bool]] = []
        fonts_el = root.find(f"{{{_SS_NS}}}fonts")
        if fonts_el is not None:
            for f_el in fonts_el.findall(f"{{{_SS_NS}}}font"):
                b_el = f_el.find(f"{{{_SS_NS}}}b")
                i_el = f_el.find(f"{{{_SS_NS}}}i")
                s_el = f_el.find(f"{{{_SS_NS}}}strike")
                bold = b_el is not None and (b_el.attrib.get("val") or "1").lower() not in ("0", "false")
                italic = i_el is not None and (i_el.attrib.get("val") or "1").lower() not in ("0", "false")
                strike = s_el is not None and (s_el.attrib.get("val") or "1").lower() not in ("0", "false")
                fonts.append((bold, italic, strike))

        fills: list[bool] = []
        fills_el = root.find(f"{{{_SS_NS}}}fills")
        if fills_el is not None:
            for idx, fill in enumerate(fills_el.findall(f"{{{_SS_NS}}}fill")):
                vis = False
                if idx not in (0, 1):
                    pf = fill.find(f"{{{_SS_NS}}}patternFill")
                    if pf is not None:
                        ptype = (pf.attrib.get("patternType") or "none").lower()
                        if ptype not in ("none", "gray125"):
                            fg = pf.find(f"{{{_SS_NS}}}fgColor")
                            rgb = (fg.attrib.get("rgb") or "").upper() if fg is not None else ""
                            if rgb not in ("FFFFFFFF", "00FFFFFF"):
                                vis = True
                    elif fill.find(f"{{{_SS_NS}}}gradientFill") is not None:
                        vis = True
                fills.append(vis)

        borders: list[tuple[bool, bool, bool, bool, bool]] = []
        borders_el = root.find(f"{{{_SS_NS}}}borders")
        if borders_el is not None:
            for bdr in borders_el.findall(f"{{{_SS_NS}}}border"):
                sides: list[bool] = []
                for side in ("top", "bottom", "left", "right"):
                    s_el = bdr.find(f"{{{_SS_NS}}}{side}")
                    sides.append(s_el is not None and (s_el.attrib.get("style") or "").lower() not in ("", "none"))
                diag_flag = (bdr.attrib.get("diagonalUp") or "").lower() in ("1", "true") or (
                    bdr.attrib.get("diagonalDown") or ""
                ).lower() in ("1", "true")
                diag_el = bdr.find(f"{{{_SS_NS}}}diagonal")
                diag_strike = diag_flag and diag_el is not None and (
                    diag_el.attrib.get("style") or ""
                ).lower() not in ("", "none")
                borders.append((sides[0], sides[1], sides[2], sides[3], diag_strike))

        xfs: list[StyleInfo] = []
        xfs_el = root.find(f"{{{_SS_NS}}}cellXfs")
        if xfs_el is not None:
            for xf in xfs_el.findall(f"{{{_SS_NS}}}xf"):
                nf_id = int(xf.attrib.get("numFmtId") or "0")
                f_id = int(xf.attrib.get("fontId") or "0")
                fl_id = int(xf.attrib.get("fillId") or "0")
                bd_id = int(xf.attrib.get("borderId") or "0")
                bold, italic, strike = fonts[f_id] if 0 <= f_id < len(fonts) else (False, False, False)
                has_fill = fills[fl_id] if 0 <= fl_id < len(fills) else False
                bt, bb, bl, br, diag_strike = (
                    borders[bd_id] if 0 <= bd_id < len(borders) else (False, False, False, False, False)
                )
                xfs.append(
                    StyleInfo(
                        num_fmt=num_fmts.get(nf_id, "General"),
                        bold=bold,
                        italic=italic,
                        strike=strike or diag_strike,
                        has_border=bt or bb or bl or br,
                        border_top=bt,
                        border_bottom=bb,
                        border_left=bl,
                        border_right=br,
                        has_fill=has_fill,
                    )
                )
        if xfs:
            self.styles = xfs

    def load_sheet(self, sheet_name: str) -> SheetGrid | None:
        if sheet_name in self._sheet_cache:
            return self._sheet_cache[sheet_name]
        meta = next((m for m in self.sheets_meta if m.name == sheet_name), None)
        if meta is None:
            return None
        grid = SheetGrid(meta=meta)
        self._sheet_cache[sheet_name] = grid
        if not meta.xml_path or meta.is_chartsheet:
            return grid

        with zipfile.ZipFile(self.src_path, "r") as zf:
            names = set(zf.namelist())
            if meta.xml_path not in names:
                return grid
            try:
                ws_root = ET.fromstring(zf.read(meta.xml_path))
            except ET.ParseError:
                return grid

            # 1) Merge cells
            mc_el = ws_root.find(f"{{{_SS_NS}}}mergeCells")
            if mc_el is not None:
                for mc in mc_el.findall(f"{{{_SS_NS}}}mergeCell"):
                    ref = (mc.attrib.get("ref") or "").strip()
                    if ":" not in ref:
                        continue
                    a_s, b_s = ref.split(":", 1)
                    a, b = parse_a1_ref(a_s), parse_a1_ref(b_s)
                    if a and b:
                        c0, c1 = min(a[0], b[0]), max(a[0], b[0])
                        r0, r1 = min(a[1], b[1]), max(a[1], b[1])
                        grid.merges.append((c0, r0, c1, r1))
                        grid.merge_by_anchor[(c0, r0)] = (c0, r0, c1, r1)
                        # Cap extreme full-sheet merges for owner indexing
                        if (c1 - c0 + 1) * (r1 - r0 + 1) <= 5000:
                            for cc in range(c0, c1 + 1):
                                for rr in range(r0, r1 + 1):
                                    grid.merge_owner[(cc, rr)] = (c0, r0)

            # 2) Cells
            sd = ws_root.find(f"{{{_SS_NS}}}sheetData")
            if sd is not None:
                for row_el in sd.findall(f"{{{_SS_NS}}}row"):
                    for c_el in row_el.findall(f"{{{_SS_NS}}}c"):
                        ref = parse_a1_ref(c_el.attrib.get("r") or "")
                        if ref is None:
                            continue
                        col, row = ref
                        s_idx = int(c_el.attrib.get("s") or "0")
                        st = self.styles[s_idx] if 0 <= s_idx < len(self.styles) else StyleInfo()
                        ctype = c_el.attrib.get("t") or ""
                        v_el = c_el.find(f"{{{_SS_NS}}}v")
                        is_el = c_el.find(f"{{{_SS_NS}}}is")
                        f_el = c_el.find(f"{{{_SS_NS}}}f")

                        text = ""
                        if ctype == "s" and v_el is not None and (v_el.text or "").isdigit():
                            si = int(v_el.text or "0")
                            if 0 <= si < len(self.shared_strings):
                                text = self.shared_strings[si]
                        elif ctype == "inlineStr" and is_el is not None:
                            text = "".join(t.text or "" for t in is_el.findall(f".//{{{_SS_NS}}}t"))
                        elif ctype == "b" and v_el is not None:
                            text = "TRUE" if (v_el.text or "").strip() == "1" else "FALSE"
                        elif ctype in ("str", "e") and v_el is not None:
                            text = (v_el.text or "").strip()
                        elif v_el is not None and (v_el.text or "").strip():
                            text = _format_numeric_value(
                                (v_el.text or "").strip(), st.num_fmt, date_1904=self.date_1904
                            )

                        text = text.strip()
                        if text and st.strike and "~~" not in text:
                            text = f"~~{text}~~"

                        if text:
                            grid.cells[(col, row)] = CellData(
                                col=col,
                                row=row,
                                text=text,
                                style=st,
                                is_formula=f_el is not None,
                            )
                        elif st.has_border:
                            grid.styled_empty.add((col, row))

            # 3) Declared Excel Tables (`xl/tables/table*.xml`) & Drawing anchors
            rels_p = posixpath.join(
                posixpath.dirname(meta.xml_path), "_rels", f"{posixpath.basename(meta.xml_path)}.rels"
            )
            if rels_p in names:
                try:
                    rels_root = ET.fromstring(zf.read(rels_p))
                    for rel in rels_root.findall(f"{{{_PKG_NS}}}Relationship"):
                        rt = (rel.attrib.get("Type") or "").lower()
                        tgt = (rel.attrib.get("Target") or "").strip()
                        if not tgt:
                            continue
                        full_t = (
                            tgt.lstrip("/")
                            if tgt.startswith("/")
                            else posixpath.normpath(posixpath.join(posixpath.dirname(meta.xml_path), tgt)).lstrip("/")
                        )
                        if full_t not in names:
                            continue
                        if rt.endswith("/relationships/table"):
                            try:
                                troot = ET.fromstring(zf.read(full_t))
                                tref = (troot.attrib.get("ref") or "").strip()
                                tname = (troot.attrib.get("displayName") or troot.attrib.get("name") or "").strip()
                                if ":" in tref:
                                    a_s, b_s = tref.split(":", 1)
                                    a, b = parse_a1_ref(a_s), parse_a1_ref(b_s)
                                    if a and b:
                                        grid.declared_tables.append(
                                            (min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1]), tname)
                                        )
                            except ET.ParseError:
                                pass
                        elif rt.endswith("/relationships/drawing"):
                            try:
                                droot = ET.fromstring(zf.read(full_t))
                                for anc in droot.findall(f"{{{_XDR_NS}}}twoCellAnchor"):
                                    fr, to = anc.find(f"{{{_XDR_NS}}}from"), anc.find(f"{{{_XDR_NS}}}to")
                                    if fr is None or to is None:
                                        continue
                                    c0 = int(fr.findtext(f"{{{_XDR_NS}}}col") or "0") + 1
                                    r0 = int(fr.findtext(f"{{{_XDR_NS}}}row") or "0") + 1
                                    c1 = int(to.findtext(f"{{{_XDR_NS}}}col") or "0") + 1
                                    r1 = int(to.findtext(f"{{{_XDR_NS}}}row") or "0") + 1
                                    kind = (
                                        "pic"
                                        if anc.find(f"{{{_XDR_NS}}}pic") is not None
                                        else ("chart" if anc.find(f"{{{_XDR_NS}}}graphicFrame") is not None else "shape")
                                    )
                                    grid.drawing_anchors.append((kind, min(c0, c1), min(r0, r1), max(c0, c1), max(r0, r1)))
                            except ET.ParseError:
                                pass
                except ET.ParseError:
                    pass
        return grid


def _rects_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    return not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])


def _connected_components(
    points: set[tuple[int, int]],
    merge_by_anchor: dict[tuple[int, int], tuple[int, int, int, int]],
    merge_owner: dict[tuple[int, int], tuple[int, int]],
) -> list[tuple[int, int, int, int]]:
    """Find 4-connected bounding boxes in `points`, bridging across merged cells."""
    visited: set[tuple[int, int]] = set()
    boxes: list[tuple[int, int, int, int]] = []

    for start in sorted(points, key=lambda p: (p[1], p[0])):
        if start in visited:
            continue
        q: deque[tuple[int, int]] = deque([start])
        visited.add(start)
        c0 = c1 = start[0]
        r0 = r1 = start[1]

        while q:
            c, r = q.popleft()
            if c < c0:
                c0 = c
            if c > c1:
                c1 = c
            if r < r0:
                r0 = r
            if r > r1:
                r1 = r

            # Expand across merged cell if part of one
            owner = merge_owner.get((c, r))
            if owner is not None and owner in merge_by_anchor:
                mc0, mr0, mc1, mr1 = merge_by_anchor[owner]
                c0, r0 = min(c0, mc0), min(r0, mr0)
                c1, r1 = max(c1, mc1), max(r1, mr1)
                # Enqueue boundary neighbors of the merged block
                for mc in range(mc0, mc1 + 1):
                    for nr in (mr0 - 1, mr1 + 1):
                        if (mc, nr) in points and (mc, nr) not in visited:
                            visited.add((mc, nr))
                            q.append((mc, nr))
                for mr in range(mr0, mr1 + 1):
                    for nc in (mc0 - 1, mc1 + 1):
                        if (nc, mr) in points and (nc, mr) not in visited:
                            visited.add((nc, mr))
                            q.append((nc, mr))

            for nc, nr in ((c + 1, r), (c - 1, r), (c, r + 1), (c, r - 1)):
                if (nc, nr) in points and (nc, nr) not in visited:
                    visited.add((nc, nr))
                    q.append((nc, nr))

        boxes.append((c0, r0, c1, r1))
    return boxes


def _split_table_on_blank_gaps(
    grid: SheetGrid,
    c0: int,
    r0: int,
    c1: int,
    r1: int,
    claimed: set[tuple[int, int]],
    *,
    depth: int = 0,
) -> list[tuple[int, int, int, int]]:
    """Recursively split a candidate table `(c0, r0, c1, r1)` along 100%-empty rows (not crossed by merges)
    and wide empty column gaps (>=2 cols or overlapping a drawing anchor), preventing mega-table over-merging.
    """
    inner = [pt for pt in grid.cells if pt not in claimed and c0 <= pt[0] <= c1 and r0 <= pt[1] <= r1]
    if len(inner) < 4:
        return []
    u_cols = {p[0] for p in inner}
    u_rows = {p[1] for p in inner}
    if len(u_cols) < 2 or len(u_rows) < 2:
        return []

    tc0, tc1 = min(u_cols), max(u_cols)
    tr0, tr1 = min(u_rows), max(u_rows)
    for mc0, mr0, mc1, mr1 in grid.merges:
        if (mc0, mr0) in grid.cells and tc0 <= mc0 <= tc1 and tr0 <= mr0 <= tr1:
            tc1 = max(tc1, mc1)
            tr1 = max(tr1, mr1)

    if depth >= 6:
        return [(tc0, tr0, tc1, tr1)]

    # 1) Split on any 100%-empty interior row not spanned by a vertical merge
    for r in range(tr0 + 1, tr1):
        if r in u_rows:
            continue
        if any(
            mr0 <= r <= mr1 and not (mc1 < tc0 or mc0 > tc1)
            for mc0, mr0, mc1, mr1 in grid.merges
            if mr1 > mr0
        ):
            continue
        return (
            _split_table_on_blank_gaps(grid, tc0, tr0, tc1, r - 1, claimed, depth=depth + 1)
            + _split_table_on_blank_gaps(grid, tc0, r + 1, tc1, tr1, claimed, depth=depth + 1)
        )

    # 2) Split on empty column gaps (>=2 consecutive empty cols, or >=1 empty col overlapping a drawing anchor)
    draw_cols: set[int] = set()
    for _kind, dc0, dr0, dc1, dr1 in grid.drawing_anchors:
        if not (dr1 < tr0 or dr0 > tr1):
            draw_cols.update(range(dc0, dc1 + 1))

    gap_start: int | None = None
    for c in range(tc0 + 1, tc1 + 1):
        is_empty_col = c not in u_cols and not any(
            mc0 <= c <= mc1 and not (mr1 < tr0 or mr0 > tr1)
            for mc0, mr0, mc1, mr1 in grid.merges
            if mc1 > mc0
        )
        if is_empty_col and c < tc1:
            if gap_start is None:
                gap_start = c
        else:
            if gap_start is not None:
                gap_end = c - 1
                gap_len = gap_end - gap_start + 1
                has_draw = any(gc in draw_cols for gc in range(gap_start, gap_end + 1))
                if gap_len >= 2 or has_draw:
                    return (
                        _split_table_on_blank_gaps(grid, tc0, tr0, gap_start - 1, tr1, claimed, depth=depth + 1)
                        + _split_table_on_blank_gaps(grid, gap_end + 1, tr0, tc1, tr1, claimed, depth=depth + 1)
                    )
                gap_start = None

    return [(tc0, tr0, tc1, tr1)]


def _detect_sheet_tables(grid: SheetGrid) -> list[tuple[int, int, int, int, str]]:
    """Detect `(c0, r0, c1, r1, caption)` table regions via 3 tiers: declared Excel tables, bordered, and native."""
    tables: list[tuple[int, int, int, int, str]] = []
    claimed: set[tuple[int, int]] = set()

    def _claim(c0: int, r0: int, c1: int, r1: int) -> None:
        for (cc, rr) in list(grid.cells):
            if c0 <= cc <= c1 and r0 <= rr <= r1:
                claimed.add((cc, rr))

    # Tier 1: Official Excel ListObject tables (`xl/tables/table*.xml`)
    for c0, r0, c1, r1, tname in grid.declared_tables:
        if any(c0 <= cc <= c1 and r0 <= rr <= r1 for cc, rr in grid.cells):
            tables.append((c0, r0, c1, r1, tname))
            _claim(c0, r0, c1, r1)

    # Tier 2: Bordered regions (connected components of bordered populated cells — no styled_empty bridging!)
    bordered_pts = {
        pt for pt, cd in grid.cells.items() if pt not in claimed and cd.style.has_border
    }
    if bordered_pts:
        for c0, r0, c1, r1 in _connected_components(bordered_pts, grid.merge_by_anchor, grid.merge_owner):
            for sc0, sr0, sc1, sr1 in _split_table_on_blank_gaps(grid, c0, r0, c1, r1, claimed):
                if any(_rects_overlap((sc0, sr0, sc1, sr1), t[:4]) for t in tables):
                    continue
                tables.append((sc0, sr0, sc1, sr1, ""))
                _claim(sc0, sr0, sc1, sr1)

    # Tier 3: Unbordered native connected components (dense blocks >= 2 cols x >= 2 rows)
    rem_pts = {pt for pt in grid.cells if pt not in claimed}
    if rem_pts:
        for c0, r0, c1, r1 in _connected_components(rem_pts, grid.merge_by_anchor, grid.merge_owner):
            for sc0, sr0, sc1, sr1 in _split_table_on_blank_gaps(grid, c0, r0, c1, r1, claimed):
                if any(_rects_overlap((sc0, sr0, sc1, sr1), t[:4]) for t in tables):
                    continue
                tables.append((sc0, sr0, sc1, sr1, ""))
                _claim(sc0, sr0, sc1, sr1)

    tables.sort(key=lambda t: (t[1], t[0]))
    return tables


def _render_table_html_and_md(
    grid: SheetGrid,
    bounds: tuple[int, int, int, int],
) -> tuple[str, str, bool]:
    """Render `(c0, r0, c1, r1)` to clean HTML `<table>` (+ optional GFM markdown), compressing 100%-empty cols/rows."""
    c0, r0, c1, r1 = bounds

    # Determine active (non-empty) columns and rows inside the table bounds
    active_cols: set[int] = set()
    active_rows: set[int] = set()
    for (cc, rr), cd in grid.cells.items():
        if c0 <= cc <= c1 and r0 <= rr <= r1 and cd.text:
            active_cols.add(cc)
            active_rows.add(rr)
    if not active_cols or not active_rows:
        return "", "", False

    cols_sorted = sorted(active_cols)
    rows_sorted = sorted(active_rows)
    col_to_idx = {c: i for i, c in enumerate(cols_sorted)}
    row_to_idx = {r: i for i, r in enumerate(rows_sorted)}
    n_cols = len(cols_sorted)
    n_rows = len(rows_sorted)

    # Map merges into compressed grid indices
    span_map: dict[tuple[int, int], tuple[int, int]] = {}
    covered: set[tuple[int, int]] = set()
    has_merged = False

    for mc0, mr0, mc1, mr1 in grid.merges:
        if mc1 < c0 or mc0 > c1 or mr1 < r0 or mr0 > r1:
            continue
        c_idxs = [col_to_idx[c] for c in cols_sorted if mc0 <= c <= mc1]
        r_idxs = [row_to_idx[r] for r in rows_sorted if mr0 <= r <= mr1]
        if not c_idxs or not r_idxs:
            continue
        ci0, ci1 = c_idxs[0], c_idxs[-1]
        ri0, ri1 = r_idxs[0], r_idxs[-1]
        cs, rs = ci1 - ci0 + 1, ri1 - ri0 + 1
        if cs > 1 or rs > 1:
            has_merged = True
            span_map[(ri0, ci0)] = (rs, cs)
            for ri in range(ri0, ri1 + 1):
                for ci in range(ci0, ci1 + 1):
                    if (ri, ci) != (ri0, ci0):
                        covered.add((ri, ci))

    # Build text matrix in compressed coordinates
    matrix: list[list[str]] = [["" for _ in range(n_cols)] for _ in range(n_rows)]
    for ri, rr in enumerate(rows_sorted):
        for ci, cc in enumerate(cols_sorted):
            cd = grid.cells.get((cc, rr))
            if cd is not None and cd.text:
                matrix[ri][ci] = cd.text

    # Detect header row (first row has bold/shaded cells and table has >= 2 rows)
    first_row_cells = [grid.cells.get((cc, rows_sorted[0])) for cc in cols_sorted]
    first_non_empty = [cd for cd in first_row_cells if cd is not None]
    header_rows = 1 if (
        n_rows >= 2
        and first_non_empty
        and (
            sum(1 for cd in first_non_empty if cd.style.bold or cd.style.has_fill) >= max(1, len(first_non_empty) // 2)
        )
    ) else 0

    def _tr_html(ri: int, *, is_header: bool) -> str:
        tag = "th" if is_header else "td"
        tds: list[str] = []
        for ci in range(n_cols):
            if (ri, ci) in covered:
                continue
            rs, cs = span_map.get((ri, ci), (1, 1))
            attrs = ""
            if rs > 1:
                attrs += f' rowspan="{rs}"'
            if cs > 1:
                attrs += f' colspan="{cs}"'
            val = _html.escape(matrix[ri][ci]).replace("\n", "<br/>")
            if "~~" in val:
                val = re.sub(r"~~(.+?)~~", r"<del>\1</del>", val)
            tds.append(f"<{tag}{attrs}>{val}</{tag}>")
        return "<tr>" + "".join(tds) + "</tr>"

    html_parts: list[str] = ["<table>"]
    if header_rows:
        html_parts.append("<thead>" + "".join(_tr_html(ri, is_header=True) for ri in range(header_rows)) + "</thead>")
    body_rows = [_tr_html(ri, is_header=False) for ri in range(header_rows, n_rows)]
    if body_rows:
        html_parts.append("<tbody>" + "".join(body_rows) + "</tbody>")
    html_parts.append("</table>")
    html_s = "".join(html_parts)

    md_s = ""
    if not has_merged and n_cols >= 2 and n_rows >= 2:
        def _esc_md(s: str) -> str:
            return s.replace("|", "\\|").replace("\n", "<br/>")

        hdr = "| " + " | ".join(_esc_md(x) for x in matrix[0]) + " |"
        sep = "| " + " | ".join("---" for _ in range(n_cols)) + " |"
        body = ["| " + " | ".join(_esc_md(x) for x in row) + " |" for row in matrix[1:]]
        md_s = "\n".join([hdr, sep, *body])

    return html_s, md_s, has_merged


def lookup_range_bbox_in_grids(
    sheet_name: str,
    c0: int,
    r0: int,
    c1: int,
    r1: int,
    sheet_page_grids: tuple[Any, ...],
    pages_by_no: dict[int, tuple[Any, Any]],
) -> tuple[int, list[float]] | None:
    """Map an Excel A1 range `(c0, r0, c1, r1)` to `(page_no, [x0, y0, x1, y1])` on the rendered PDF."""
    if not sheet_page_grids or not sheet_name:
        return None
    target_key = sheet_name.strip().lower()
    best: tuple[int, int, list[float]] | None = None

    for g in sheet_page_grids:
        if str(getattr(g, "sheet", "")).strip().lower() != target_key:
            continue
        col_x = getattr(g, "col_x", None) or {}
        row_y = getattr(g, "row_y", None) or {}
        if not col_x or not row_y:
            continue
        r_keys = sorted(row_y)
        c_keys = sorted(col_x)
        # Require row overlap with this page slice
        if r1 < r_keys[0] or r0 > r_keys[-1]:
            continue
        ov_r0 = max(r0, r_keys[0])
        ov_r1 = min(r1, r_keys[-1])
        ov_rows = ov_r1 - ov_r0 + 1

        def _interp(axis: dict[int, tuple[float, float]], keys: list[int], idx: int) -> tuple[float, float]:
            if idx in axis:
                return axis[idx]
            if idx <= keys[0]:
                return axis[keys[0]]
            if idx >= keys[-1]:
                return axis[keys[-1]]
            lo = max(k for k in keys if k <= idx)
            hi = min(k for k in keys if k >= idx)
            frac = (idx - lo) / max(1, hi - lo)
            return (
                axis[lo][0] + frac * (axis[hi][0] - axis[lo][0]),
                axis[lo][1] + frac * (axis[hi][1] - axis[lo][1]),
            )

        y0 = _interp(row_y, r_keys, ov_r0)[0]
        y1 = _interp(row_y, r_keys, ov_r1)[1]
        x0 = _interp(col_x, c_keys, c0)[0]
        x1 = _interp(col_x, c_keys, c1)[1]
        if x1 <= x0 or y1 <= y0:
            continue

        pno = int(getattr(g, "page_no", 1))
        pdf_w = float(getattr(g, "page_width", 0.0) or 0.0)
        pdf_h = float(getattr(g, "page_height", 0.0) or 0.0)
        if pdf_w <= 0 or pdf_h <= 0:
            continue
        pw, ph = pages_by_no.get(pno, (pdf_w, pdf_h))
        pw_f = float(pw) if pw else pdf_w
        ph_f = float(ph) if ph else pdf_h
        sx = (pw_f / pdf_w) if pw else 1.0
        sy = (ph_f / pdf_h) if ph else 1.0
        bb = [
            round(max(0.0, min(pw_f, x0 * sx)), 2),
            round(max(0.0, min(ph_f, y0 * sy)), 2),
            round(max(0.0, min(pw_f, x1 * sx)), 2),
            round(max(0.0, min(ph_f, y1 * sy)), 2),
        ]
        if bb[2] <= bb[0] or bb[3] <= bb[1]:
            continue
        if best is None or ov_rows > best[0]:
            best = (ov_rows, pno, bb)

    return (best[1], best[2]) if best is not None else None


def parse_xlsx_native(
    xlsx_path: str | Path,
    *,
    sheet_names: list[str] | set[str] | None = None,
    source_file: str | None = None,
    red_flags: tuple[str, ...] = (),
) -> tuple[dict[str, Any], dict[str, list[tuple[int, int, int, int]]], XlsxContext]:
    """Parse an `.xlsx` workbook via pure XML `XlsxContext` into Unified Schema v1.0.0.

    Returns `(unified_doc, table_ranges_by_sheet, ctx)`.
    """
    ctx = XlsxContext(xlsx_path)
    selected = set(sheet_names) if sheet_names is not None else None
    blocks: list[dict[str, Any]] = []
    table_ranges_by_sheet: dict[str, list[tuple[int, int, int, int]]] = {}
    order = 0

    for meta in ctx.sheets_meta:
        if selected is not None and meta.name not in selected:
            continue
        grid = ctx.load_sheet(meta.name)
        if grid is None:
            continue

        order += 1
        blocks.append(
            {
                "id": f"b_{order:04d}",
                "order": order,
                "type": "heading",
                "heading_path": [meta.name],
                "text": meta.name,
                "payload": {"level": 1},
                "enrichment": None,
                "provenance": {
                    "page_no": 1,
                    "page_end": None,
                    "bbox": None,
                    "source_backend": "xml_xlsx_native",
                    "source_label": "sheet",
                    "source_id": meta.name,
                },
                "include_in_markdown": True,
            }
        )

        tables = _detect_sheet_tables(grid)
        table_ranges_by_sheet[meta.name] = [t[:4] for t in tables]

        # Collect non-table cells grouped by row
        in_table: set[tuple[int, int]] = set()
        for c0, r0, c1, r1, _ in tables:
            for pt in grid.cells:
                if c0 <= pt[0] <= c1 and r0 <= pt[1] <= r1:
                    in_table.add(pt)

        free_by_row: dict[int, list[CellData]] = {}
        for pt, cd in grid.cells.items():
            if pt not in in_table:
                free_by_row.setdefault(cd.row, []).append(cd)

        # Interleave tables and standalone row blocks in top-to-bottom row order
        events: list[tuple[int, int, str, Any]] = []
        for t in tables:
            events.append((t[1], t[0], "table", t))
        for rr, cds in free_by_row.items():
            cds.sort(key=lambda x: x.col)
            events.append((rr, cds[0].col, "text", cds))
        events.sort(key=lambda e: (e[0], e[1]))

        for _, _, kind, data in events:
            if kind == "table":
                c0, r0, c1, r1, cap = data
                html_s, md_s, has_merged = _render_table_html_and_md(grid, (c0, r0, c1, r1))
                if not html_s:
                    continue
                addr = _a1_range(c0, r0, c1, r1)
                order += 1
                blocks.append(
                    {
                        "id": f"b_{order:04d}",
                        "order": order,
                        "type": "table",
                        "heading_path": [meta.name],
                        "text": "",
                        "payload": {
                            "caption": cap,
                            "html": html_s,
                            "markdown": md_s,
                            "has_merged_cells": has_merged,
                            "image_path": None,
                        },
                        "enrichment": None,
                        "provenance": {
                            "page_no": 1,
                            "page_end": None,
                            "bbox": None,
                            "source_backend": "xml_xlsx_native",
                            "source_label": "table",
                            "source_id": f"{meta.name}:{addr}",
                            "location": make_sheet_location(meta.name, addr),
                        },
                        "include_in_markdown": True,
                    }
                )
            else:
                cds: list[CellData] = data
                c0 = cds[0].col
                c1 = cds[-1].col
                rr = cds[0].row
                # Expand c1 if last cell is a horizontal merge
                if (c1, rr) in grid.merge_by_anchor:
                    c1 = max(c1, grid.merge_by_anchor[(c1, rr)][2])
                addr = _a1_range(c0, rr, c1, rr)
                joined = " ".join(cd.text for cd in cds if cd.text).strip()
                if not joined:
                    continue
                is_heading = len(cds) == 1 and cds[0].style.bold and len(joined) <= 120
                if is_heading and re.sub(r"\s+", "", joined).lower() == re.sub(r"\s+", "", meta.name).lower():
                    continue
                order += 1
                if is_heading:
                    blocks.append(
                        {
                            "id": f"b_{order:04d}",
                            "order": order,
                            "type": "heading",
                            "heading_path": [meta.name, joined],
                            "text": joined,
                            "payload": {"level": 2},
                            "enrichment": None,
                            "provenance": {
                                "page_no": 1,
                                "page_end": None,
                                "bbox": None,
                                "source_backend": "xml_xlsx_native",
                                "source_label": "heading",
                                "source_id": f"{meta.name}:{addr}",
                                "location": make_sheet_location(meta.name, addr),
                            },
                            "include_in_markdown": True,
                        }
                    )
                else:
                    blocks.append(
                        {
                            "id": f"b_{order:04d}",
                            "order": order,
                            "type": "paragraph",
                            "heading_path": [meta.name],
                            "text": joined,
                            "payload": {},
                            "enrichment": None,
                            "provenance": {
                                "page_no": 1,
                                "page_end": None,
                                "bbox": None,
                                "source_backend": "xml_xlsx_native",
                                "source_label": "text",
                                "source_id": f"{meta.name}:{addr}",
                                "location": make_sheet_location(meta.name, addr),
                            },
                            "include_in_markdown": True,
                        }
                    )

    unified: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "document": {
            "doc_id": ctx.src_path.stem,
            "source_file": source_file or ctx.src_path.name,
            "source_format": "xlsx",
            "parser_backend": "xml_xlsx_native",
            "sheet_name": None,
            "num_pages": None,
            "languages": [],
            "red_flags": list(red_flags),
        },
        "pages": [],
        "blocks": blocks,
    }
    return unified, table_ranges_by_sheet, ctx
