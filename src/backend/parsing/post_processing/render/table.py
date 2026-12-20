"""Table rendering for `post/render` (HTML de-spanning, 3-tier header detection, indexing & preview modes)."""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from typing import Any, Literal

RenderMode = Literal["index", "preview"]

_NUM_OR_DATE_RE = re.compile(
    r"^[\s$€¥₫£+\-]*\d[\d,.\s/%:\-]*$|^\d{4}[-/]\d{1,2}[-/]\d{1,2}$|^\d{1,2}[-/]\d{1,2}[-/]\d{2,4}$"
)


class _HTMLTableParser(HTMLParser):
    """Minimal pure-Python HTML table parser preserving `<thead>`, `<th>`, `rowspan`, and `colspan`."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[dict[str, Any]]] = []
        self._table_depth = 0
        self._in_thead = False
        self._cur_row: list[dict[str, Any]] | None = None
        self._cur_cell: dict[str, Any] | None = None
        self._buf: list[str] = []
        self._nested_row_has_cell = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t == "table":
            self._table_depth += 1
            if self._table_depth > 1 and self._cur_cell is not None:
                self._nested_row_has_cell = False
            return
        if self._table_depth > 1:
            if self._cur_cell is None:
                return
            if t == "tr":
                if self._buf and not self._buf[-1].endswith((" / ", " ")):
                    self._buf.append(" / ")
                self._nested_row_has_cell = False
            elif t in ("th", "td"):
                if self._nested_row_has_cell:
                    self._buf.append(" : ")
                self._nested_row_has_cell = True
            elif t == "br":
                self._buf.append(" ")
            elif t in ("del", "s", "strike"):
                self._buf.append("~~")
            return
        if t == "thead":
            self._in_thead = True
        elif t == "tr":
            self._cur_row = []
        elif t in ("th", "td") and self._cur_row is not None:
            self._buf = []
            rs_raw = attr_map.get("rowspan") or "1"
            cs_raw = attr_map.get("colspan") or "1"
            self._cur_cell = {
                "is_header": t == "th" or self._in_thead,
                "rowspan": max(1, int(rs_raw)) if rs_raw.isdigit() else 1,
                "colspan": max(1, int(cs_raw)) if cs_raw.isdigit() else 1,
                "text": "",
            }
        elif t == "br" and self._cur_cell is not None:
            self._buf.append(" ")
        elif t in ("del", "s", "strike") and self._cur_cell is not None:
            self._buf.append("~~")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "table":
            self._table_depth = max(0, self._table_depth - 1)
            return
        if self._table_depth > 1:
            if self._cur_cell is not None and t in ("del", "s", "strike"):
                self._buf.append("~~")
            return
        if t == "thead":
            self._in_thead = False
        elif t in ("th", "td") and self._cur_cell is not None and self._cur_row is not None:
            self._cur_cell["text"] = re.sub(r"\s+", " ", html.unescape("".join(self._buf))).strip()
            self._cur_row.append(self._cur_cell)
            self._cur_cell = None
            self._buf = []
        elif t in ("del", "s", "strike") and self._cur_cell is not None:
            self._buf.append("~~")
        elif t == "tr" and self._cur_row is not None:
            if self._cur_row:
                self.rows.append(self._cur_row)
            self._cur_row = None

    def handle_data(self, data: str) -> None:
        if self._cur_cell is not None:
            self._buf.append(data)


def _despan_html_table(html_str: str) -> tuple[list[list[str]], list[bool]]:
    """Parse HTML table and un-merge `rowspan`/`colspan` into a rectangular 2D grid + per-row header flags."""
    parser = _HTMLTableParser()
    parser.feed(html_str)
    if not parser.rows:
        return [], []

    grid: list[list[str | None]] = []
    row_is_header: list[bool] = []

    for r_idx, raw_row in enumerate(parser.rows):
        while len(grid) <= r_idx:
            grid.append([])
        row_is_header.append(any(c["is_header"] for c in raw_row))
        c_idx = 0
        for cell in raw_row:
            while c_idx < len(grid[r_idx]) and grid[r_idx][c_idx] is not None:
                c_idx += 1
            rs, cs, txt = cell["rowspan"], cell["colspan"], cell["text"]
            for dr in range(rs):
                rr = r_idx + dr
                while len(grid) <= rr:
                    grid.append([])
                while len(grid[rr]) < c_idx + cs:
                    grid[rr].append(None)
                for dc in range(cs):
                    grid[rr][c_idx + dc] = txt
            c_idx += cs

    n_cols = max((len(r) for r in grid), default=0)
    clean_grid = [[(row[i] if i < len(row) and row[i] is not None else "") for i in range(n_cols)] for row in grid]
    return clean_grid, row_is_header


def _parse_markdown_table(md_str: str) -> list[list[str]]:
    rows: list[list[str]] = []
    for ln in (md_str or "").splitlines():
        s = ln.strip()
        if not s or "|" not in s or re.match(r"^\|?[\s:\-|]+\|?$", s):
            continue
        rows.append([c.strip() for c in s.strip("|").split("|")])
    if not rows:
        return []
    n_cols = max(len(r) for r in rows)
    return [r + [""] * (n_cols - len(r)) for r in rows]


def _is_numeric_like(val: str) -> bool:
    s = (val or "").strip()
    return bool(s) and bool(_NUM_OR_DATE_RE.match(s))


def _detect_table_layout(
    grid: list[list[str]],
    row_is_header: list[bool],
) -> tuple[Literal["key_value", "with_header", "no_header"], int]:
    """3-tier waterfall header detection: (1) explicit <thead>/<th>, (2) data-type heuristic, (3) safe fallback."""
    if not grid:
        return "no_header", 0
    n_rows, n_cols = len(grid), len(grid[0])

    # Tier 1: Explicit <thead> / <th> at the top of the table
    header_count = 0
    for is_h in row_is_header:
        if is_h:
            header_count += 1
        else:
            break
    if 0 < header_count < n_rows:
        return "with_header", header_count

    if n_rows < 2:
        return "no_header", 0

    row0 = grid[0]
    body = grid[1:]

    # Tier 2a: 2-column Key-Value table without explicit <th>
    if n_cols == 2:
        col1_short = all(len(r[0]) <= 60 for r in grid)
        col1_unique = len({r[0].lower() for r in grid if r[0]}) == sum(1 for r in grid if r[0])
        body_col2_all_num = all(_is_numeric_like(r[1]) for r in body if r[1])
        row0_col2_concrete = _is_numeric_like(row0[1]) or len(row0[1]) > 35 or ("@" in row0[1])
        if col1_short and (row0_col2_concrete or (col1_unique and not body_col2_all_num)):
            return "key_value", 0

    # Tier 2b: Row 0 is all non-numeric labels while body rows contain numeric/date values
    row0_non_empty = [c for c in row0 if c]
    row0_all_text = bool(row0_non_empty) and not any(_is_numeric_like(c) for c in row0_non_empty)
    body_has_numbers = any(_is_numeric_like(c) for r in body[:10] for c in r)
    if row0_all_text and body_has_numbers:
        return "with_header", 1

    # Tier 3: Safe fallback for >= 3-column text-only tables
    if n_cols >= 3 and row0_all_text:
        avg_r0 = sum(len(c) for c in row0) / max(1, n_cols)
        avg_body = sum(len(c) for r in body[:5] for c in r) / max(1, len(body[:5]) * n_cols)
        if avg_r0 <= 40 and (avg_body > avg_r0 * 1.3 or n_rows >= 3):
            return "with_header", 1

    return "no_header", 0


def _flatten_header_rows(header_rows: list[list[str]]) -> list[str]:
    """Flatten multi-level merged headers into `Parent > Child` column names."""
    if not header_rows:
        return []
    out: list[str] = []
    for c in range(len(header_rows[0])):
        parts: list[str] = []
        for r in header_rows:
            val = r[c].strip()
            if val and (not parts or parts[-1] != val):
                parts.append(val)
        out.append(" > ".join(parts) if parts else f"Col {c + 1}")
    return out


def _grid_to_md(header: list[str], body: list[list[str]]) -> str:
    lines = [
        "| " + " | ".join(c.replace("|", "\\|") for c in header) + " |",
        "| " + " | ".join(["---"] * len(header)) + " |",
    ]
    for r in body:
        lines.append("| " + " | ".join(c.replace("|", "\\|") for c in r) + " |")
    return "\n".join(lines)


_DITTO_MARKERS: frozenset[str] = frozenset({"〃", "同上", '"', "''", "”", "“"})


def _resolve_ditto(grid: list[list[str]], start_row: int = 1) -> list[list[str]]:
    """Replace exact-cell ditto markers (〃, 同上, ", ...) with the cell directly above.

    Used only in indexing mode so RAG search matches full row values while
    preview mode preserves the original table notation.
    """
    if len(grid) <= start_row:
        return grid
    for r in range(max(1, start_row), len(grid)):
        prev_row = grid[r - 1]
        cur_row = grid[r]
        for c in range(min(len(cur_row), len(prev_row))):
            if cur_row[c].strip() in _DITTO_MARKERS:
                above = prev_row[c].strip()
                if above and above not in _DITTO_MARKERS:
                    cur_row[c] = prev_row[c]
    return grid


def _render_table_indexing(payload: dict[str, Any], enrichment: dict[str, Any] | None) -> str:
    parts: list[str] = []
    caption = (payload.get("caption") or "").strip()
    desc = ((enrichment or {}).get("description") or "").strip()
    if caption:
        parts.append(f"**{caption}**")
    if desc:
        parts.append(desc)

    raw_html = (payload.get("html") or "").strip()
    raw_md = (payload.get("markdown") or "").strip()
    if raw_html:
        grid, row_is_header = _despan_html_table(raw_html)
    else:
        grid = _parse_markdown_table(raw_md)
        row_is_header = [True] + [False] * max(0, len(grid) - 1) if grid else []

    if not grid:
        if raw_md:
            parts.append(raw_md)
        return "\n\n".join(parts)

    kind, header_count = _detect_table_layout(grid, row_is_header)
    _resolve_ditto(grid, start_row=header_count if kind == "with_header" else 1)

    if kind == "key_value":
        kv_lines: list[str] = []
        for r in grid:
            if not (r[0] or r[1]):
                continue
            k = r[0].strip()
            if k.startswith("~~") and k.endswith("~~") and len(k) > 4:
                k = f"~~{k[2:-2].rstrip(':： ')}~~"
            else:
                k = k.rstrip(":： ")
            kv_lines.append(f"- **{k}:** {r[1]}")
        parts.append("\n".join(kv_lines))
        return "\n\n".join(parts)

    if kind == "with_header":
        header = _flatten_header_rows(grid[:header_count])
        body = grid[header_count:]
        if len(body) <= 25:
            parts.append(_grid_to_md(header, body))
        else:
            for start in range(0, len(body), 20):
                parts.append(_grid_to_md(header, body[start : start + 20]))
        return "\n\n".join(parts)

    for start in range(0, len(grid), 20):
        chunk = grid[start : start + 20]
        parts.append("\n".join("| " + " | ".join(c.replace("|", "\\|") for c in r) + " |" for r in chunk))
    return "\n\n".join(parts)


def _render_table_preview(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    caption = "" if payload.get("caption_block_id") else (payload.get("caption") or "").strip()
    if caption:
        parts.append(f"**{caption}**")
    raw_html = (payload.get("html") or "").strip()
    has_nested = raw_html.lower().count("<table") > 1
    if (payload.get("has_merged_cells") or has_nested) and raw_html:
        parts.append(raw_html)
    elif payload.get("markdown"):
        parts.append(payload["markdown"].strip())
    elif raw_html:
        parts.append(raw_html)
    return "\n\n".join(parts)


def _append_xlsx_annotations(rendered: str, payload: dict[str, Any]) -> str:
    ann = payload.get("xlsx_annotations")
    if not isinstance(ann, dict):
        return rendered

    notes: list[str] = []

    pv = ann.get("pivot")
    if isinstance(pv, dict):
        pv_name = str(pv.get("name") or "PivotTable")
        src_sheet = str(pv.get("source_sheet") or "")
        src_ref = str(pv.get("source_ref") or "")
        src_str = f"{src_sheet}!{src_ref}" if (src_sheet and src_ref) else (src_ref or src_sheet)
        src_tid = str(pv.get("source_table_id") or "")
        pv_bits: list[str] = []
        if src_str:
            pv_bits.append(f"source: `{src_str}`")
        if src_tid:
            pv_bits.append(f"table: `{src_tid}`")
        notes.append(f"*PivotTable:* {pv_name}" + (f" ({', '.join(pv_bits)})" if pv_bits else ""))

    f_notes = ann.get("formula_notes")
    if isinstance(f_notes, list) and f_notes:
        notes.append("*Formulas:* " + "; ".join(str(n) for n in f_notes))

    formulas = ann.get("formulas")
    if isinstance(formulas, list) and formulas:
        stale = [
            f"{f.get('address')} (cached={f.get('cached_value')}, recalc={f.get('computed_value')})"
            for f in formulas
            if isinstance(f, dict) and f.get("recalc_status") == "stale_cache"
        ]
        errs = [
            f"{f.get('address')} ({f.get('error') or f.get('cached_value') or 'error'})"
            for f in formulas
            if isinstance(f, dict) and f.get("recalc_status") == "error"
        ]
        audit_parts: list[str] = []
        if stale:
            sample = ", ".join(stale[:5]) + (f" (+{len(stale) - 5} more)" if len(stale) > 5 else "")
            audit_parts.append(f"{len(stale)} stale cache [{sample}]")
        if errs:
            sample = ", ".join(errs[:5]) + (f" (+{len(errs) - 5} more)" if len(errs) > 5 else "")
            audit_parts.append(f"{len(errs)} error [{sample}]")
        if audit_parts:
            notes.append("*Formula audit:* " + "; ".join(audit_parts))

    h_rows = ann.get("hidden_rows")
    h_cols = ann.get("hidden_cols")
    hidden_parts: list[str] = []
    if isinstance(h_rows, list) and h_rows:
        r_nums = [str(r.get("row")) for r in h_rows if isinstance(r, dict) and r.get("row") is not None]
        if r_nums:
            sample = ", ".join(r_nums[:8]) + (f" (+{len(r_nums) - 8} more)" if len(r_nums) > 8 else "")
            hidden_parts.append(f"rows [{sample}]")
    if isinstance(h_cols, list) and h_cols:
        c_names = [str(c.get("col") or c.get("col_idx")) for c in h_cols if isinstance(c, dict)]
        if c_names:
            sample = ", ".join(c_names[:8]) + (f" (+{len(c_names) - 8} more)" if len(c_names) > 8 else "")
            hidden_parts.append(f"cols [{sample}]")
    if hidden_parts:
        notes.append("*Hidden in range:* " + ", ".join(hidden_parts))

    ctrls = ann.get("controls")
    if isinstance(ctrls, list) and ctrls:
        c_desc = [
            f"{c.get('type') or 'control'}"
            + (f" \"{c.get('label')}\"" if c.get("label") else "")
            + (f" = {c.get('value')}" if c.get("value") is not None else "")
            for c in ctrls[:5]
            if isinstance(c, dict)
        ]
        if c_desc:
            suffix = f" (+{len(ctrls) - 5} more)" if len(ctrls) > 5 else ""
            notes.append("*Controls:* " + "; ".join(c_desc) + suffix)

    ref_tbls = ann.get("referenced_table_ids")
    if isinstance(ref_tbls, list) and ref_tbls:
        notes.append("*References tables:* " + ", ".join(f"`{t}`" for t in ref_tbls[:10]))

    if not notes:
        return rendered
    note_block = "\n".join(notes)
    return f"{rendered}\n\n{note_block}" if rendered else note_block


def render_table(payload: dict[str, Any], enrichment: dict[str, Any] | None, mode: RenderMode) -> str:
    """Render a Unified JSON `table` block for `index` or `preview` mode."""
    if mode == "index":
        return _append_xlsx_annotations(_render_table_indexing(payload, enrichment), payload)
    return _render_table_preview(payload)
