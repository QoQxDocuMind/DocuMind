"""PyMuPDF 2-tier smart PDF page splitting for tall continuous Excel sheets."""

from __future__ import annotations

import tempfile
from pathlib import Path

from backend.parsing.pre_processing.inspect.xlsx_layout import prepare_tall_paper_xlsx
from backend.parsing.pre_processing.normalize import convert_with_libreoffice


def _collect_page_row_cut_guides(
    page,
    effective_w: float,
) -> tuple[list[tuple[float, float]], list[tuple[float, float]], list[float]]:
    """Extract word y-spans, embedded image y-spans, and wide horizontal vector rule y-coords."""
    word_spans = [(float(w[1]) - 0.5, float(w[3]) + 0.5) for w in page.get_text("words")]

    img_spans: list[tuple[float, float]] = []
    for img in page.get_images(full=False):
        for ir in page.get_image_rects(img[0]):
            if ir.height > 4.0 and ir.width > 4.0:
                img_spans.append((float(ir.y0), float(ir.y1)))

    min_rule_w = max(80.0, 0.30 * effective_w)
    h_ys: set[float] = set()
    for d in page.get_drawings():
        for item in d.get("items") or ():
            kind = item[0]
            if kind == "l":
                p1, p2 = item[1], item[2]
                if abs(p2.y - p1.y) <= 2.0 and abs(p2.x - p1.x) >= min_rule_w:
                    h_ys.add(round(0.5 * (p1.y + p2.y), 1))
            elif kind == "re":
                rr = item[1]
                if rr.width >= min_rule_w:
                    if rr.height <= 2.5:
                        h_ys.add(round(0.5 * (rr.y0 + rr.y1), 1))
                    else:
                        h_ys.add(round(float(rr.y0), 1))
                        h_ys.add(round(float(rr.y1), 1))
    return word_spans, img_spans, sorted(h_ys)


def _find_safe_row_cut(
    word_spans: list[tuple[float, float]],
    img_spans: list[tuple[float, float]],
    h_rule_ys: list[float],
    lo: float,
    hi: float,
    ideal: float,
) -> float | None:
    """Find a safe horizontal cut inside `[lo, hi]` that never slices through any word or image."""

    def _is_safe(y: float) -> bool:
        return not any(y0 < y < y1 for y0, y1 in word_spans) and not any(y0 < y < y1 for y0, y1 in img_spans)

    safe_rules = [y for y in h_rule_ys if lo <= y <= hi and _is_safe(y)]
    if safe_rules:
        return min(safe_rules, key=lambda y: abs(y - ideal))

    merged_rows: list[list[float]] = []
    for y0, y1 in sorted(word_spans):
        if not merged_rows or y0 > merged_rows[-1][1]:
            merged_rows.append([y0, y1])
        else:
            merged_rows[-1][1] = max(merged_rows[-1][1], y1)

    safe_gaps: list[float] = []
    for i in range(len(merged_rows) - 1):
        mid = 0.5 * (merged_rows[i][1] + merged_rows[i + 1][0])
        if lo <= mid <= hi and _is_safe(mid):
            safe_gaps.append(mid)
    if safe_gaps:
        return min(safe_gaps, key=lambda y: abs(y - ideal))
    return None


def find_whitespace_cuts(
    page,
    *,
    max_page_height: float = 1250.0,
    max_unsplit_height: float = 1600.0,
    target_page_height: float = 950.0,
    min_page_height: float = 300.0,
    min_gap_pt: int = 6,
    white_threshold: int = 252,
    bottom_pad_pt: float = 24.0,
) -> tuple[float, list[tuple[float, float]]]:
    """Trim trailing blank paper and compute vertical (y0, y1) slices.

    Tier 1: prefers 100%-white horizontal bands so charts, diagrams, and medium tables stay whole.
    Tier 2: when a single unbroken block exceeds `max_unsplit_height` (e.g. a 100+ row table),
    cuts cleanly on a safe vector row boundary that never slices through any word or embedded image.
    """
    import pymupdf

    page_w = float(page.rect.width)
    page_h = float(page.rect.height)

    pix = page.get_pixmap(matrix=pymupdf.Matrix(1, 1), colorspace=pymupdf.csGRAY, alpha=False)
    w, h = pix.width, pix.height
    samples = pix.samples
    if h <= 0 or w <= 0:
        return page_w, [(0.0, page_h)]

    blank_bands: list[tuple[int, int]] = []
    in_band = False
    band_start = 0
    first_ink_y = -1
    last_ink_y = -1
    max_ink_x = 0
    for y in range(h):
        row = samples[y * w : (y + 1) * w]
        is_white = min(row) >= white_threshold
        if not is_white:
            if first_ink_y < 0:
                first_ink_y = y
            last_ink_y = y
            for x in range(w - 1, max_ink_x, -1):
                if row[x] < white_threshold:
                    max_ink_x = x
                    break
        if is_white and not in_band:
            in_band = True
            band_start = y
        elif not is_white and in_band:
            in_band = False
            if y - band_start >= min_gap_pt:
                blank_bands.append((band_start, y))
    if in_band and h - band_start >= min_gap_pt:
        blank_bands.append((band_start, h))

    if last_ink_y < 0:
        return page_w, [(0.0, min(page_h, max_page_height))]

    scale_x = page_w / float(w)
    scale_y = page_h / float(h)
    top_y = max(0.0, first_ink_y * scale_y - bottom_pad_pt) if first_ink_y > 0 else 0.0
    effective_h = min(page_h, (last_ink_y + 1) * scale_y + bottom_pad_pt)
    effective_w = min(page_w, max((max_ink_x + 1) * scale_x + 36.0, 595.0))

    if effective_h - top_y <= max_page_height:
        return effective_w, [(top_y, effective_h)]

    candidates: list[tuple[float, float]] = [
        (((b0 + b1) * 0.5) * scale_y, (b1 - b0) * scale_y)
        for b0, b1 in blank_bands
        if b0 * scale_y > top_y + 10.0 and b1 * scale_y < effective_h - 10.0
    ]

    row_guides: tuple[list[tuple[float, float]], list[tuple[float, float]], list[float]] | None = None
    slices: list[tuple[float, float]] = []
    cur_y = top_y
    while effective_h - cur_y > max_page_height:
        lo = cur_y + min_page_height
        hi = cur_y + max_page_height
        ideal = cur_y + target_page_height

        in_window = [(mid, gap) for mid, gap in candidates if lo <= mid <= hi]
        if in_window:
            best_mid, _ = max(
                in_window,
                key=lambda item: min(item[1], 36.0) * 10.0 - abs(item[0] - ideal) * 0.15,
            )
            next_y = best_mid
        else:
            after = [mid for mid, _ in candidates if mid > hi]
            next_gap = after[0] if after else effective_h
            if next_gap - cur_y <= max_unsplit_height:
                if not after:
                    break
                next_y = after[0]
            else:
                if row_guides is None:
                    row_guides = _collect_page_row_cut_guides(page, effective_w)
                safe_y = _find_safe_row_cut(
                    row_guides[0],
                    row_guides[1],
                    row_guides[2],
                    lo=cur_y + 0.55 * max_page_height,
                    hi=hi,
                    ideal=ideal,
                )
                if safe_y is None:
                    safe_y = _find_safe_row_cut(
                        row_guides[0],
                        row_guides[1],
                        row_guides[2],
                        lo=cur_y + min_page_height,
                        hi=cur_y + max_unsplit_height,
                        ideal=ideal,
                    )
                if safe_y is None:
                    # Giant unbroken drawing/image (> max_unsplit_height): ignore img_spans but still avoid slicing text
                    safe_y = _find_safe_row_cut(
                        row_guides[0],
                        [],
                        row_guides[2],
                        lo=cur_y + 0.55 * max_page_height,
                        hi=cur_y + max_unsplit_height,
                        ideal=ideal,
                    )
                if safe_y is not None:
                    next_y = safe_y
                elif after and (after[0] - cur_y) <= max_unsplit_height:
                    next_y = after[0]
                else:
                    # Hard ceiling so no PDF page sent to PaddleOCR-VL can blow up GPU VRAM
                    next_y = min(cur_y + max_unsplit_height, effective_h)

        if next_y <= cur_y + 1.0 or next_y >= effective_h - 1.0:
            break
        slices.append((cur_y, next_y))
        cur_y = next_y

    if effective_h - cur_y > 1.0:
        slices.append((cur_y, effective_h))
    return effective_w, (slices or [(0.0, effective_h)])


def _is_blank_slice(src_page, clip) -> bool:
    """Return True if a sliced PDF region contains no text, no images, and essentially uniform background color."""
    import pymupdf

    if src_page.get_text("words", clip=clip):
        return False
    for img in src_page.get_images(full=False):
        for ir in src_page.get_image_rects(img[0]):
            if ir.intersects(clip) and ir.width > 4.0 and ir.height > 4.0:
                return False
    pix = src_page.get_pixmap(matrix=pymupdf.Matrix(0.5, 0.5), clip=clip, colorspace=pymupdf.csGRAY, alpha=False)
    samples = pix.samples
    if not samples:
        return True
    return (max(samples) - min(samples)) < 12


def append_sheet_pages_with_smart_split_info(
    src_doc,
    page_idx: int,
    out_doc,
) -> tuple[int, int, float, list[tuple[float, float]]]:
    """Append `src_doc[page_idx]` into `out_doc` and return `(start_page, end_page, content_w, slices)`."""
    import pymupdf

    src_page = src_doc[page_idx]
    content_w, slices = find_whitespace_cuts(src_page)
    if len(slices) > 1:
        non_blank = [
            (y0, y1)
            for y0, y1 in slices
            if not _is_blank_slice(src_page, pymupdf.Rect(0.0, y0, content_w, y1))
        ]
        if non_blank:
            slices = non_blank

    start_page = len(out_doc) + 1
    for y0, y1 in slices:
        slice_h = y1 - y0
        new_page = out_doc.new_page(width=content_w, height=slice_h)
        clip = pymupdf.Rect(0.0, y0, content_w, slice_h + y0)
        new_page.show_pdf_page(pymupdf.Rect(0.0, 0.0, content_w, slice_h), src_doc, page_idx, clip=clip)
    return start_page, len(out_doc), content_w, slices


def append_sheet_pages_with_smart_split(src_doc, page_idx: int, out_doc) -> tuple[int, int]:
    """Append `src_doc[page_idx]` into `out_doc`, trimming blank paper and splitting cleanly."""
    start_page, end_page, _, _ = append_sheet_pages_with_smart_split_info(src_doc, page_idx, out_doc)
    return start_page, end_page


def _read_xlsx_sheet_names_stdlib(src: Path) -> list[str]:
    """Read worksheet names in workbook order via stdlib `zipfile` + `ElementTree`."""
    import zipfile
    from xml.etree import ElementTree as ET

    ss_ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    with zipfile.ZipFile(src, "r") as zf:
        if "xl/workbook.xml" not in zf.namelist():
            return []
        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        return [
            sh.attrib["name"]
            for sh in wb_root.findall(f".//{{{ss_ns}}}sheet")
            if sh.attrib.get("name")
        ]


def convert_xlsx_to_smart_pdf_with_ranges(
    src: Path,
    dst: Path,
    *,
    soffice_path: str | None = None,
    timeout: int = 120,
) -> tuple[Path, list[tuple[str, int, int]]]:
    """Export all sheets of an XLSX workbook into a smart-split PDF and return `(dst, [(sheet_name, p0, p1), ...])`."""
    import pymupdf

    sheet_names = _read_xlsx_sheet_names_stdlib(src)

    dst.parent.mkdir(parents=True, exist_ok=True)
    sheet_ranges: list[tuple[str, int, int]] = []
    with tempfile.TemporaryDirectory(prefix="xlsx_preview_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        tall_xlsx = tmp_root / f"{src.stem}__tall.xlsx"
        tall_pdf = tmp_root / f"{src.stem}__tall.pdf"
        prepare_tall_paper_xlsx(src, tall_xlsx)
        convert_with_libreoffice(tall_xlsx, tall_pdf, "pdf", soffice_path=soffice_path, timeout=timeout)
        sdoc = pymupdf.open(tall_pdf)
        odoc = pymupdf.open()
        try:
            for i in range(len(sdoc)):
                p0, p1 = append_sheet_pages_with_smart_split(sdoc, i, odoc)
                if i < len(sheet_names):
                    sheet_ranges.append((sheet_names[i], p0, p1))
            odoc.save(dst, garbage=3, deflate=True)
        finally:
            sdoc.close()
            odoc.close()
    return dst, sheet_ranges


def convert_xlsx_to_smart_pdf(
    src: Path,
    dst: Path,
    *,
    soffice_path: str | None = None,
    timeout: int = 120,
) -> Path:
    """Export all sheets of an XLSX workbook into a single PDF using tall paper + smart splitting."""
    out_path, _ = convert_xlsx_to_smart_pdf_with_ranges(
        src,
        dst,
        soffice_path=soffice_path,
        timeout=timeout,
    )
    return out_path
