"""OpenCV ($0) strikethrough pre-filter and VLM annotator for Scanned PDFs & complex blocks."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable
from html.parser import HTMLParser
from typing import Any

import cv2
import numpy as np
from PIL import Image
from pydantic import BaseModel, Field

from backend.parsing.post_processing.utils import (
    LLMConfig,
    OpenRouterClient,
    _UsageTracker,
    _generate_with_retry_async,
    _resolve_model,
)


class StrikeBlockResult(BaseModel):
    has_strikethrough: bool = Field(
        description="True if any text, number, or table cell is visually struck through/crossed out, OR if a table's diagonal split header cell needs normalizing to `Row / Col`"
    )
    is_whole_block_deleted: bool = Field(
        default=False,
        description=(
            "For non-table text/list/formula blocks: True ONLY when a large diagonal slash, X cross-out, "
            "or handwritten pen scribble/loop cuts across 2 or more lines to cancel the entire block "
            "(even if strokes only cross the middle/right side and do not touch every character). "
            "False for inline/local strikes over specific words/numbers/single lines or for tables."
        ),
    )
    annotated_text: str = Field(default="", description="For text/heading/code/footnote/formula: exact text with struck parts wrapped in `~~...~~`")
    annotated_items: list[str] = Field(default_factory=list, description="For list blocks: each item text with struck parts wrapped in `~~...~~`")
    annotated_table_html: str = Field(
        default="",
        description="For table blocks: HTML `<table>...</table>` with struck text wrapped in `<del>...</del>` and any diagonal split header corner cell normalized as `RowLabel / ColLabel`",
    )


_VISION_STRIKE_PROMPT = (
    "You are a precision document auditor. Inspect the cropped document region and compare it with the extracted content.\n"
    "- Detect ANY visual strikethrough or deletion mark over text, numbers, or table cells — including single/double horizontal lines, "
    "diagonal slashes, large X cross-outs, and handwritten pen scribbles/zigzags/loops/multi-stroke cancellation marks in any ink color (black, red, blue, purple, etc.).\n"
    "- CRITICAL — Distinguish inline vs whole-block deletion (for non-table blocks):\n"
    "  * WHOLE-BLOCK DELETION (`is_whole_block_deleted=true`): Any diagonal slash, large X, or handwritten pen scribble/loop that cuts across 2 or more lines of a paragraph/block cancels the ENTIRE block — even if the pen strokes only cross the middle/right side and leave some edge characters untouched. Set `has_strikethrough=true` and `is_whole_block_deleted=true` (do NOT only wrap the few words that happen to touch the ink line).\n"
    "  * INLINE DELETION (`is_whole_block_deleted=false`): Horizontal strike line(s) drawn specifically through particular words, numbers, or a single line -> wrap ONLY those exact struck spans in `~~...~~`.\n"
    "- IMPORTANT for tables with a diagonal split header (a corner header cell divided by a diagonal line separating row and column titles): "
    "do NOT wrap it in `<del>`; instead normalize that cell's text to `RowLabel / ColLabel` (if not already separated by `/`) and set `has_strikethrough=true`.\n"
    "- If NO text/cell is struck through and no split header needs normalizing, set `has_strikethrough=false`.\n"
    "- Otherwise, set `has_strikethrough=true` and preserve ALL original text/structure verbatim while applying ONLY the required annotations:\n"
    "  * For text/heading/footnote/code/formula: wrap struck spans in `~~...~~` in `annotated_text`.\n"
    "  * For list: return each item in `annotated_items` with struck spans wrapped in `~~...~~`.\n"
    "  * For table: keep `is_whole_block_deleted=false` and return `annotated_table_html` preserving `<table>`, `<tr>`, `<th>`, `<td>`, `rowspan`, `colspan`, wrapping struck text in `<del>...</del>`."
)


def crop_block_image(
    pdf_doc: Any,
    page_cache: dict[int, Image.Image],
    page_no: int,
    bbox: list[float] | tuple[float, ...] | None,
    page_w: float | None,
    page_h: float | None,
) -> Image.Image | None:
    """Crop a block bbox from a PDF page via pypdfium2 + Pillow."""
    if not bbox or len(bbox) != 4:
        return None
    page_idx = page_no - 1
    if page_idx < 0 or page_idx >= len(pdf_doc):
        return None
    if page_idx not in page_cache:
        if len(page_cache) >= 3:
            page_cache.pop(next(iter(page_cache)))
        page_cache[page_idx] = pdf_doc[page_idx].render(scale=2.0).to_pil().convert("RGB")
    pil_img = page_cache[page_idx]
    iw, ih = pil_img.size
    sx = iw / float(page_w) if page_w and float(page_w) > 0 else 1.0
    sy = ih / float(page_h) if page_h and float(page_h) > 0 else 1.0
    x1, y1, x2, y2 = (float(v) for v in bbox)
    left = max(0, int(x1 * sx) - 4)
    top = max(0, int(y1 * sy) - 4)
    right = min(iw, int(x2 * sx) + 4)
    bottom = min(ih, int(y2 * sy) + 4)
    if right <= left or bottom <= top:
        return None
    return pil_img.crop((left, top, right, bottom))


def _has_thin_stroke(
    mask: np.ndarray,
    *,
    min_h_len: int = 12,
    min_diag_len: int = 24,
    check_vertical: bool = False,
) -> bool:
    """Return True if `mask` contains a thin horizontal, diagonal, or (optionally) vertical stroke."""
    h, w = mask.shape[:2]
    bridged = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (5, 1)))
    h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (max(8, min_h_len), 1))
    h_only = cv2.morphologyEx(bridged, cv2.MORPH_OPEN, h_kernel)
    contours, _ = cv2.findContours(h_only, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for cnt in contours:
        _, cy, cw, ch = cv2.boundingRect(cnt)
        if ch <= 6 and cw >= min_h_len and 0.08 * h <= cy <= 0.92 * h:
            return True

    if check_vertical:
        min_v_len = max(24, int(h * 0.20))
        bridged_v = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (1, 15)))
        v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, min(30, min_v_len)))
        v_only = cv2.morphologyEx(bridged_v, cv2.MORPH_OPEN, v_kernel)
        v_contours, _ = cv2.findContours(v_only, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for cnt in v_contours:
            cx, _, cw, ch = cv2.boundingRect(cnt)
            if cw <= 10 and ch >= min_v_len and 0.12 * w <= cx <= 0.88 * w:
                return True

    color_edges = cv2.Canny(mask, 50, 150)
    lines = cv2.HoughLinesP(color_edges, 1, np.pi / 180, threshold=30, minLineLength=min_diag_len, maxLineGap=8)
    if lines is not None:
        for x1, y1, x2, y2 in lines.reshape(-1, 4):
            angle = abs(np.degrees(np.arctan2(y2 - y1, x2 - x1)))
            if 12.0 <= angle <= 75.0 or 105.0 <= angle <= 168.0:
                return True
    return False


def has_strike_cv(pil_img: Image.Image, *, btype: str = "paragraph") -> bool:
    """Fast $0 OpenCV pre-filter detecting colored strike strokes, diagonal cross-outs, or horizontal/vertical lines."""
    rgb = np.array(pil_img)
    if rgb.ndim != 3 or rgb.shape[0] < 10 or rgb.shape[1] < 12:
        return False
    h, w = rgb.shape[:2]
    is_tall_text = btype != "table" and h > 2.0 * w
    min_diag_len = max(24, int(max(w, h) * 0.25))

    # 1. Colored pen strike lines only (ignores colored hyperlinks/headings and tall highlight blocks)
    hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
    color_mask = cv2.inRange(hsv, np.array([0, 90, 70]), np.array([180, 255, 255]))
    if int(np.count_nonzero(color_mask)) >= 18 and _has_thin_stroke(
        color_mask,
        min_h_len=12,
        min_diag_len=min_diag_len,
        check_vertical=is_tall_text,
    ):
        return True

    # 2. Binary dark-ink image
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    _, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)

    # 3. Diagonal cross-out detection (works for both text & table X-crosses; avoids short letter strokes)
    edges = cv2.Canny(gray, 50, 150)
    lines = cv2.HoughLinesP(edges, 1, np.pi / 180, threshold=35, minLineLength=min_diag_len, maxLineGap=10)
    if lines is not None:
        for x1, y1, x2, y2 in lines.reshape(-1, 4):
            angle = abs(np.degrees(np.arctan2(y2 - y1, x2 - x1)))
            if 12.0 <= angle <= 75.0 or 105.0 <= angle <= 168.0:
                return True

    if btype == "table":
        bridged = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (5, 1)))
        kernel_w = max(12, min(28, w // 14))
        h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (kernel_w, 1))
        h_only = cv2.morphologyEx(bridged, cv2.MORPH_OPEN, h_kernel)
        contours, _ = cv2.findContours(h_only, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for cnt in contours:
            cx, cy, cw, ch = cv2.boundingRect(cnt)
            if ch <= 5 and 12 <= cw <= w * 0.45 and 0.08 * h <= cy <= 0.92 * h:
                band_above = binary[max(0, cy - 8) : max(0, cy - 2), cx : cx + cw]
                band_below = binary[min(h, cy + ch + 2) : min(h, cy + ch + 8), cx : cx + cw]
                if np.count_nonzero(band_above) >= cw * 0.45 and np.count_nonzero(band_below) >= cw * 0.45:
                    return True
        return False

    # 4a. Vertical text (e.g. Japanese tategaki): check thin vertical strike through column center
    # without disabling horizontal detection below (so tall narrow horizontal columns still work).
    if is_tall_text:
        kernel_h = max(24, min(60, h // 8))
        v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, kernel_h))
        v_only = cv2.morphologyEx(binary, cv2.MORPH_OPEN, v_kernel)
        v_contours, _ = cv2.findContours(v_only, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for cnt in v_contours:
            cx, cy, cw, ch = cv2.boundingRect(cnt)
            if cw <= 4 and ch >= kernel_h and 0.15 * w <= cx <= 0.85 * w:
                band_left = binary[cy : cy + ch, max(0, cx - 8) : max(0, cx - 2)]
                band_right = binary[cy : cy + ch, min(w, cx + cw + 2) : min(w, cx + cw + 8)]
                if np.count_nonzero(band_left) >= ch * 0.30 and np.count_nonzero(band_right) >= ch * 0.30:
                    return True

    # 4b. Horizontal text / formula thin strike line: light (3,1) closing for faint scans,
    # fixed >=16px width (catches short words/Kanji without false-triggering single glyph bars), <=4px thickness.
    bridged_text = cv2.morphologyEx(binary, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (3, 1)))
    min_line_w = 16
    h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (min_line_w, 1))
    h_only = cv2.morphologyEx(bridged_text, cv2.MORPH_OPEN, h_kernel)
    contours, _ = cv2.findContours(h_only, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    for cnt in contours:
        cx, cy, cw, ch = cv2.boundingRect(cnt)
        if ch <= 4 and cw >= min_line_w and 0.08 * h <= cy <= 0.92 * h:
            band_above = binary[max(0, cy - 8) : max(0, cy - 2), cx : cx + cw]
            band_below = binary[min(h, cy + ch + 2) : min(h, cy + ch + 8), cx : cx + cw]
            if np.count_nonzero(band_above) >= cw * 0.35 and np.count_nonzero(band_below) >= cw * 0.35:
                return True

    return False


_DUP_TD_OPEN_RE = re.compile(r"<td\b[^>]*>\s*(<td\b[^>]*>)", re.IGNORECASE)
_DUP_TH_OPEN_RE = re.compile(r"<th\b[^>]*>\s*(<th\b[^>]*>)", re.IGNORECASE)
_DUP_TD_CLOSE_RE = re.compile(r"</td>\s*</td>", re.IGNORECASE)
_DUP_TH_CLOSE_RE = re.compile(r"</th>\s*</th>", re.IGNORECASE)


_FORMULA_STRIKE_RE = re.compile(r"~~(.+?)~~", re.DOTALL)


def _wrap_whole_text_strike(text: str) -> str:
    """Wrap every non-empty line of `text` in `~~...~~` without altering characters."""
    lines = text.splitlines()
    out = [f"~~{ln.strip()}~~" if ln.strip() and not (ln.strip().startswith("~~") and ln.strip().endswith("~~")) else ln for ln in lines]
    return "\n".join(out).strip()


def _normalize_formula_strike(latex: str) -> str:
    """Convert Markdown `~~...~~` markers in LaTeX to KaTeX-valid `\\xcancel{...}`."""
    return _FORMULA_STRIKE_RE.sub(lambda m: r"\xcancel{" + m.group(1).strip() + "}", latex).strip()


_LOG = logging.getLogger(__name__)
_STRIKE_TAGS = {"del", "s", "strike"}
_CELL_TAGS = {"td", "th"}
_SPLIT_STRIP_RE = re.compile(r"[\s/\\]+")


class _TableCellExtractor(HTMLParser):
    """Extract cell spans and structural shape from an HTML table (ignoring `thead`/`tbody` wrappers)."""

    def __init__(self, html_str: str) -> None:
        super().__init__(convert_charrefs=False)
        self.src = html_str
        self.rows: list[list[tuple[str, str]]] = []  # per-row list of (rowspan, colspan)
        self.cells: list[dict[str, Any]] = []
        self.valid = True
        self._in_row = False
        self._cur_row: list[tuple[str, str]] = []
        self._cell_depth = 0
        self._strike_depth = 0
        self._cur_cell: dict[str, Any] | None = None
        self._line_offsets: list[int] = [0]
        for idx, ch in enumerate(html_str):
            if ch == "\n":
                self._line_offsets.append(idx + 1)
        self.feed(html_str)
        self.close()
        if self._strike_depth != 0 or self._cell_depth != 0:
            self.valid = False

    def _offset(self) -> int:
        line, col = self.getpos()
        return self._line_offsets[line - 1] + col

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _STRIKE_TAGS:
            self.valid &= not attrs
            self._strike_depth += 1
            if self._cur_cell is not None:
                self._cur_cell["has_strike"] = True
            return
        if t == "tr":
            self._in_row = True
            self._cur_row = []
            return
        if t in _CELL_TAGS:
            if self._cell_depth == 0:
                ad = {k.lower(): (v or "1") for k, v in attrs}
                self._cur_row.append((ad.get("rowspan", "1"), ad.get("colspan", "1")))
                start_text = self.get_starttag_text() or ""
                inner_start = self._offset() + len(start_text)
                self._cur_cell = {
                    "inner_start": inner_start,
                    "inner_end": inner_start,
                    "plain_parts": [],
                    "non_struck_parts": [],
                    "has_strike": False,
                }
            self._cell_depth += 1

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _STRIKE_TAGS:
            self._strike_depth -= 1
            self.valid &= self._strike_depth >= 0
            return
        if t in _CELL_TAGS and self._cell_depth > 0:
            self._cell_depth -= 1
            if self._cell_depth == 0 and self._cur_cell is not None:
                self._cur_cell["inner_end"] = self._offset()
                self._cur_cell["inner_html"] = self.src[self._cur_cell["inner_start"] : self._cur_cell["inner_end"]]
                self._cur_cell["plain"] = "".join(self._cur_cell["plain_parts"])
                self._cur_cell["fully_struck"] = (
                    self._cur_cell["has_strike"]
                    and bool(self._cur_cell["plain"].strip())
                    and not "".join(self._cur_cell["non_struck_parts"]).strip()
                )
                self.cells.append(self._cur_cell)
                self._cur_cell = None
            return
        if t == "tr" and self._in_row:
            self.rows.append(self._cur_row)
            self._in_row = False

    def handle_data(self, data: str) -> None:
        if self._cur_cell is not None:
            self._cur_cell["plain_parts"].append(data)
            if self._strike_depth == 0:
                self._cur_cell["non_struck_parts"].append(data)

    def handle_entityref(self, name: str) -> None:
        self.handle_data(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.handle_data(f"&#{name};")


def _norm_ws(text: str) -> str:
    return " ".join(text.split())


def _merge_table_strikethrough(orig_html: str, candidate_html: str) -> str | None:
    """Safely merge VLM `<del>` tags and split-header `/` normalization into `orig_html` cell-by-cell."""
    orig = _TableCellExtractor(orig_html)
    cand = _TableCellExtractor(candidate_html)
    if not cand.valid or not orig.cells or orig.rows != cand.rows or len(orig.cells) != len(cand.cells):
        return None

    out_chunks: list[str] = []
    cursor = 0
    changed = False
    for idx, (oc, cc) in enumerate(zip(orig.cells, cand.cells)):
        o_plain = oc["plain"]
        c_plain = cc["plain"]
        replacement: str | None = None

        if _norm_ws(o_plain) == _norm_ws(c_plain):
            if cc["has_strike"] and cc["inner_html"] != oc["inner_html"]:
                replacement = cc["inner_html"]
        elif idx == 0 and "/" in c_plain and _SPLIT_STRIP_RE.sub("", o_plain) == _SPLIT_STRIP_RE.sub("", c_plain):
            replacement = cc["inner_html"]
        elif cc["fully_struck"] and o_plain.strip() and not oc["has_strike"]:
            replacement = f"<del>{oc['inner_html']}</del>"

        if replacement is not None:
            out_chunks.append(orig_html[cursor : oc["inner_start"]])
            out_chunks.append(replacement)
            cursor = oc["inner_end"]
            changed = True

    if not changed:
        return None
    out_chunks.append(orig_html[cursor:])
    return "".join(out_chunks)


def _sanitize_annotated_table_html(html_s: str) -> str:
    """Fix malformed nested/duplicated `<td><td>` or `</td></td>` tags emitted by VLM."""
    out = html_s.strip()
    prev = None
    while out != prev:
        prev = out
        out = _DUP_TD_OPEN_RE.sub(r"\1", out)
        out = _DUP_TH_OPEN_RE.sub(r"\1", out)
        out = _DUP_TD_CLOSE_RE.sub("</td>", out)
        out = _DUP_TH_CLOSE_RE.sub("</th>", out)
    return out


async def annotate_block_with_vlm_async(
    cli: OpenRouterClient,
    *,
    pil_img: Image.Image,
    block: dict[str, Any],
    model: str | None = None,
    max_retries: int = 2,
    timeout_sec: float | None = None,
    tracker: _UsageTracker | None = None,
    on_retry: Callable[[int, int, Exception, float], None] | None = None,
) -> bool:
    """Ask the VLM to wrap struck-through text/cells in `block`. Returns True if block was updated."""
    btype = block.get("type", "paragraph")
    payload = block.get("payload") or {}

    if btype == "table":
        src_desc = f"Block type: table\nCurrent HTML:\n{payload.get('html') or payload.get('markdown') or ''}"
    elif btype == "list":
        items = [it.get("text", "") if isinstance(it, dict) else str(it) for it in (payload.get("items") or [])]
        src_desc = "Block type: list\nCurrent items:\n" + "\n".join(f"- {it}" for it in items)
    elif btype == "formula":
        src_desc = f"Block type: formula\nCurrent LaTeX:\n{payload.get('latex') or block.get('text') or ''}"
    else:
        src_desc = f"Block type: {btype}\nCurrent text:\n{block.get('text') or ''}"

    target_model = _resolve_model(model)
    resp = await _generate_with_retry_async(
        cli,
        model=target_model,
        contents=[_VISION_STRIKE_PROMPT, src_desc, pil_img],
        config=LLMConfig(
            response_mime_type="application/json",
            response_schema=StrikeBlockResult,
            temperature=0.0,
            reasoning_effort=os.getenv("STRIKETHROUGH_THINKING", "low"),
        ),
        max_retries=max_retries,
        timeout_sec=timeout_sec,
        tracker=tracker,
        on_retry=on_retry,
    )
    res = StrikeBlockResult.model_validate_json(resp.text)
    if not res.has_strikethrough:
        return False

    if res.is_whole_block_deleted and btype != "table":
        if btype == "list":
            old_items = payload.get("items") or []
            if old_items:
                new_items = []
                for old in old_items:
                    if isinstance(old, dict):
                        entry = dict(old)
                        entry["text"] = _wrap_whole_text_strike(str(old.get("text") or ""))
                        new_items.append(entry)
                    else:
                        new_items.append({"text": _wrap_whole_text_strike(str(old)), "level": 0})
                payload["items"] = new_items
                block["payload"] = payload
                return True
        elif btype == "formula":
            orig_latex = (payload.get("latex") or block.get("text") or "").strip()
            if orig_latex:
                payload["latex"] = orig_latex if orig_latex.startswith(r"\xcancel{") else r"\xcancel{" + orig_latex + "}"
                block["payload"] = payload
                return True
        else:
            orig_text = (block.get("text") or "").strip()
            if orig_text:
                block["text"] = _wrap_whole_text_strike(orig_text)
                return True

    if btype == "table" and res.annotated_table_html.strip():
        annotated_html = _sanitize_annotated_table_html(res.annotated_table_html)
        orig_html = (payload.get("html") or "").strip()
        if orig_html:
            merged_html = _merge_table_strikethrough(orig_html, annotated_html)
            if merged_html is None:
                _LOG.warning("Rejected strikethrough rewrite of table %s: no valid cell updates or structure mismatch", block.get("id"))
                return False
            annotated_html = merged_html
        payload["html"] = annotated_html
        block["payload"] = payload
        return True
    if btype == "list" and res.annotated_items:
        old_items = payload.get("items") or []
        new_items = []
        for idx, txt in enumerate(res.annotated_items):
            old = old_items[idx] if idx < len(old_items) and isinstance(old_items[idx], dict) else {}
            entry: dict[str, Any] = {"text": txt, "level": old.get("level", 0)}
            if "ordered" in old:
                entry["ordered"] = old["ordered"]
            new_items.append(entry)
        payload["items"] = new_items
        block["payload"] = payload
        return True
    if btype == "formula" and res.annotated_text.strip():
        payload["latex"] = _normalize_formula_strike(res.annotated_text)
        block["payload"] = payload
        return True
    if res.annotated_text.strip():
        block["text"] = res.annotated_text.strip()
        return True
    return False
