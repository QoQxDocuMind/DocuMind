"""Office red-flag inspection & routing to `outputs/<doc_stem>/`.

Step 2 of `backend.parsing.pre_processing`:
  - Receives a canonical file (`.pdf`, `.docx`, `.xlsx`, `.pptx`, `.md`, `.html`) from `normalize.py`.
  - Creates `outputs/<input_stem>/`.
  - Scans `.docx` / `.pptx` for red flags (oMath, OLE, SmartArt, charts, shapes/connectors):
    clean files are copied to `outputs/<stem>/`; red-flagged files are converted to `.pdf` via Office COM.
  - Scans `.xlsx` per sheet for drawings, images, charts, SmartArt, or OLE embeddings:
    dirty sheets are converted to `<stem>_dirty.pdf` via LibreOffice + smart PDF splitting;
    clean sheets remain in `<stem>_clean.xlsx`.
  - `.pdf`, `.md`, `.html` are copied directly to `outputs/<stem>/`.
"""

from __future__ import annotations

import re
import shutil
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path

from backend.parsing.post_processing.annotate.xlsx.location import SheetPageGrid
from backend.parsing.pre_processing.inspect.pptx_layout import convert_pptx_with_offslide_expansion
from backend.parsing.pre_processing.inspect.xlsx_inspect import (
    _find_oversized_xlsx_sheets,
    _read_xlsx_sheets_stdlib,
    inspect_xlsx_sheet_red_flags,
    split_and_convert_xlsx,
)
from backend.parsing.pre_processing.normalize import (
    CANONICAL_EXTS,
    CanonicalFormat,
    get_target_format,
)
from backend.parsing.pre_processing.office_com import convert_with_office_com


@dataclass(frozen=True)
class InspectionResult:
    source_path: Path
    output_path: Path
    target_format: CanonicalFormat
    converted: bool
    method: str
    red_flags: tuple[str, ...] = ()
    extra_outputs: tuple[Path, ...] = ()
    sheet_order: tuple[str, ...] = ()
    sheet_page_ranges: tuple[tuple[str, int, int], ...] = ()
    sheet_page_grids: tuple[SheetPageGrid, ...] = ()


def prepare_doc_output_dir(input_path: str | Path, outputs_root: str | Path = "outputs") -> Path:
    """Create and return `<outputs_root>/<input_stem>/` for storing all outputs of a document."""
    src = Path(input_path)
    safe_stem = re.sub(r'[<>:"/\\|?*]+', "_", src.stem).strip() or "document"
    doc_dir = Path(outputs_root).resolve() / safe_stem
    doc_dir.mkdir(parents=True, exist_ok=True)
    return doc_dir


_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _w_int_attr(parent: ET.Element | None, child_tag: str, default: int) -> int:
    if parent is None:
        return default
    node = parent.find(f"{_W_NS}{child_tag}")
    if node is None:
        return default
    try:
        return int(node.attrib.get(f"{_W_NS}val", str(default)))
    except ValueError:
        return default


def _has_broken_docx_table(xml_bytes: bytes) -> bool:
    """Return True if any `<w:tbl>` has mismatched column grids or orphaned `<w:vMerge>` continuations."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return False

    for tbl in root.iter(f"{_W_NS}tbl"):
        grid = tbl.find(f"{_W_NS}tblGrid")
        columns = len(grid.findall(f"{_W_NS}gridCol")) if grid is not None else 0
        prev_merges: set[tuple[int, int]] = set()
        for tr in tbl.findall(f"{_W_NS}tr"):
            tr_pr = tr.find(f"{_W_NS}trPr")
            col = _w_int_attr(tr_pr, "gridBefore", 0)
            merged: set[tuple[int, int]] = set()
            for tc in tr.findall(f"{_W_NS}tc"):
                tc_pr = tc.find(f"{_W_NS}tcPr")
                span = _w_int_attr(tc_pr, "gridSpan", 1)
                if span < 1:
                    return True
                vmerge = tc_pr.find(f"{_W_NS}vMerge") if tc_pr is not None else None
                if vmerge is not None:
                    seg = (col, span)
                    if vmerge.attrib.get(f"{_W_NS}val") != "restart" and seg not in prev_merges:
                        return True
                    merged.add(seg)
                col += span
            col += _w_int_attr(tr_pr, "gridAfter", 0)
            if columns and col != columns:
                return True
            columns = col
            prev_merges = merged
    return False


def inspect_office_red_flags(path: str | Path) -> tuple[str, ...]:
    """Fast ZIP/XML scan (~2-5ms) for DOCX/PPTX elements that Docling XML may drop or distort."""
    src = Path(path)
    ext = src.suffix.lower()
    if ext not in (".docx", ".pptx"):
        return ()

    flags: list[str] = []
    try:
        with zipfile.ZipFile(src, "r") as zf:
            names = zf.namelist()
            if any("/diagrams/" in n for n in names):
                flags.append("smartart")
            if any("/charts/" in n for n in names):
                flags.append("chart")
            if any("/ink/" in n for n in names):
                flags.append("ink")

            if ext == ".docx":
                xml_targets = [n for n in names if n.startswith("word/") and n.endswith(".xml")]
            else:
                xml_targets = [n for n in names if n.startswith("ppt/slides/slide") and n.endswith(".xml")]

            has_omath = has_ole = has_shapes = has_connectors = has_ink = has_broken_table = False
            for name in xml_targets:
                data = zf.read(name)
                if b"m:oMath" in data or b"a14:m" in data:
                    has_omath = True
                if b"oleObject" in data:
                    has_ole = True
                if ext == ".docx" and (b"wps:wsp" in data or b"v:shape" in data):
                    has_shapes = True
                if ext == ".docx" and name == "word/document.xml" and b"<w:tbl" in data and _has_broken_docx_table(data):
                    has_broken_table = True
                if ext == ".pptx" and b"p:cxnSp" in data:
                    has_connectors = True
                if b"inkml" in data or b"w:ink" in data:
                    has_ink = True

            if has_omath:
                flags.append("omath")
            if has_ole:
                flags.append("ole_object")
            if has_shapes:
                flags.append("shapes")
            if has_broken_table:
                flags.append("broken_table")
            if has_connectors:
                flags.append("connectors_diagram")
            if has_ink and "ink" not in flags:
                flags.append("ink")
    except zipfile.BadZipFile:
        flags.append("corrupt_ooxml")

    return tuple(flags)


def inspect(
    input_path: str | Path,
    outputs_root: str | Path = "outputs",
    *,
    soffice_path: str | None = None,
    timeout: int = 120,
) -> InspectionResult:
    """Inspect a canonical file for red flags and write final artifacts into `outputs/<stem>/`."""
    src = Path(input_path).resolve()
    if not src.exists():
        raise FileNotFoundError(f"Canonical file not found: {src}")

    ext = src.suffix.lower()
    if ext not in CANONICAL_EXTS:
        raise ValueError(f"Expected canonical format {sorted(CANONICAL_EXTS)}, got {ext!r}. Run normalize first.")

    target_fmt = get_target_format(src)
    out_dir = prepare_doc_output_dir(src, outputs_root)

    if ext in (".docx", ".pptx"):
        flags = inspect_office_red_flags(src)
        if flags:
            dst = out_dir / f"{src.stem}.pdf"
            if ext == ".pptx":
                convert_pptx_with_offslide_expansion(
                    src,
                    dst,
                    lambda s, d: convert_with_office_com(s, d, "pdf", timeout=timeout),
                )
            else:
                convert_with_office_com(src, dst, "pdf", timeout=timeout)
            return InspectionResult(src, dst, "pdf", converted=True, method="office_com", red_flags=flags)

    if ext == ".xlsx":
        xlsx_flags = inspect_xlsx_sheet_red_flags(src)
        if xlsx_flags:
            return split_and_convert_xlsx(
                src, out_dir, xlsx_flags, soffice_path=soffice_path, timeout=timeout
            )

    dst = out_dir / src.name
    if dst.resolve() != src:
        shutil.copyfile(src, dst)
    return InspectionResult(src, dst, target_fmt, converted=False, method="passthrough")
