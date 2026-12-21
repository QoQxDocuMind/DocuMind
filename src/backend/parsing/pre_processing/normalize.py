"""Format normalization & office red-flag routing for DocuMind preprocessing.

Normalizes heterogeneous document formats into canonical targets:
    - .pdf   (PDF, raster images, legacy/ODF docs & slides, red-flagged DOCX/PPTX, and red-flagged XLSX sheets)
    - .docx  (clean DOCX -> Docling XML)
    - .xlsx  (clean XLSX/sheets, XLS/XLSM/XLSB/ODS, CSV/TSV -> Docling XML)
    - .pptx  (clean PPTX -> Docling XML)
    - .md    (Markdown & TXT decoded with UTF-8/JP fallback -> Docling native)
    - .html  (HTML/HTM -> Docling native)
"""

from __future__ import annotations

import csv
import io
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from PIL import Image, ImageOps, ImageSequence

CanonicalFormat = Literal["pdf", "docx", "xlsx", "pptx", "md", "html"]

CANONICAL_EXTS: dict[str, CanonicalFormat] = {
    ".pdf": "pdf",
    ".docx": "docx",
    ".xlsx": "xlsx",
    ".pptx": "pptx",
    ".md": "md",
    ".markdown": "md",
    ".html": "html",
    ".htm": "html",
}

IMAGE_EXTS: frozenset[str] = frozenset({
    ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".bmp", ".gif",
})

DELIMITED_EXTS: frozenset[str] = frozenset({".csv", ".tsv"})

PLAIN_TEXT_EXTS: frozenset[str] = frozenset({".txt"})

# Legacy/ODF documents & slides go directly to PDF (single conversion, avoids OOXML degradation).
# Legacy/ODF spreadsheets stay XLSX to avoid horizontal page-splitting of wide tables.
OFFICE_TO_CANONICAL: dict[str, CanonicalFormat] = {
    ".doc": "pdf",
    ".docm": "pdf",
    ".dotx": "pdf",
    ".odt": "pdf",
    ".rtf": "pdf",
    ".ppt": "pdf",
    ".pptm": "pdf",
    ".odp": "pdf",
    ".xls": "xlsx",
    ".xlsm": "xlsx",
    ".xlsb": "xlsx",
    ".ods": "xlsx",
}

# Encoding priority covering UTF-8 (with BOM), Japanese (CP932/Shift-JIS/EUC-JP), and Latin-1 fallback
_TEXT_ENCODINGS = ("utf-8-sig", "utf-8", "cp932", "shift_jis", "euc_jp", "latin-1")


@dataclass(frozen=True)
class ConversionResult:
    source_path: Path
    output_path: Path
    target_format: CanonicalFormat
    converted: bool                 # False if pass-through (already canonical & clean)
    method: str                     # "passthrough" | "pillow" | "openpyxl" | "text_decode" | "libreoffice"


def get_target_format(path: str | Path) -> CanonicalFormat:
    """Resolve the default canonical target format for an input file (before red-flag inspection)."""
    ext = Path(path).suffix.lower()
    if ext in CANONICAL_EXTS:
        return CANONICAL_EXTS[ext]
    if ext in IMAGE_EXTS:
        return "pdf"
    if ext in DELIMITED_EXTS:
        return "xlsx"
    if ext in PLAIN_TEXT_EXTS:
        return "md"
    if ext in OFFICE_TO_CANONICAL:
        return OFFICE_TO_CANONICAL[ext]
    raise ValueError(f"Unsupported document extension: {ext!r} ({path})")


def _find_soffice(soffice_path: str | None = None) -> str:
    if soffice_path:
        return soffice_path
    for candidate in ("soffice", "libreoffice"):
        found = shutil.which(candidate)
        if found:
            return found
    for win_path in (
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    ):
        if Path(win_path).exists():
            return win_path
    raise FileNotFoundError(
        "LibreOffice (soffice) not found. Install LibreOffice or pass `soffice_path`."
    )


def _to_rgb_white_bg(img: Image.Image) -> Image.Image:
    """Apply EXIF orientation and composite transparent images onto a white RGB background."""
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        return bg
    return img.convert("RGB")


def convert_image_to_pdf(input_path: str | Path, output_path: str | Path) -> Path:
    """Convert single- or multi-page raster images (PNG/JPG/TIFF/WEBP/BMP/GIF) to PDF losslessly."""
    src = Path(input_path)
    dst = Path(output_path)
    dst.parent.mkdir(parents=True, exist_ok=True)

    pages: list[Image.Image] = []
    dpi = 150.0
    with Image.open(src) as img:
        raw_dpi = img.info.get("dpi")
        if isinstance(raw_dpi, (tuple, list)) and raw_dpi:
            cand_dpi = float(raw_dpi[0])
            if 50.0 <= cand_dpi <= 1200.0:
                dpi = cand_dpi
        for frame in ImageSequence.Iterator(img):
            pages.append(_to_rgb_white_bg(frame.copy()))

    if not pages:
        raise ValueError(f"No readable frames found in image: {src}")

    first, rest = pages[0], pages[1:]
    first.save(
        dst,
        "PDF",
        resolution=dpi,
        save_all=bool(rest),
        append_images=rest,
    )
    return dst


def _read_text_with_fallback(path: Path) -> tuple[str, str]:
    raw = path.read_bytes()
    for enc in _TEXT_ENCODINGS:
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace"), "utf-8-replace"


def convert_txt_to_md(input_path: str | Path, output_path: str | Path) -> Path:
    """Decode plain text with UTF-8/Japanese fallback and save as clean UTF-8 Markdown."""
    src = Path(input_path)
    dst = Path(output_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    text, _ = _read_text_with_fallback(src)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    dst.write_text(text, encoding="utf-8")
    return dst


def convert_delimited_to_xlsx(input_path: str | Path, output_path: str | Path) -> Path:
    """Convert CSV/TSV to XLSX preserving raw text (no silent zero-stripping or date mangling)."""
    import openpyxl

    src = Path(input_path)
    dst = Path(output_path)
    dst.parent.mkdir(parents=True, exist_ok=True)

    text, _ = _read_text_with_fallback(src)
    ext = src.suffix.lower()
    if ext == ".tsv":
        delimiter = "\t"
    else:
        sample = text[:8192]
        try:
            delimiter = csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
        except csv.Error:
            delimiter = ","

    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet(title=src.stem[:31] or "Sheet1")
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    for row in reader:
        ws.append([str(cell) for cell in row])
    wb.save(dst)
    return dst


def convert_with_libreoffice(
    input_path: str | Path,
    output_path: str | Path,
    target_format: CanonicalFormat,
    *,
    filter_options: str | None = None,
    soffice_path: str | None = None,
    timeout: int = 120,
) -> Path:
    """Convert via headless LibreOffice using isolated profile & temp output dir (collision-safe)."""
    src = Path(input_path).resolve()
    dst = Path(output_path).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    soffice = _find_soffice(soffice_path)
    convert_to = f"{target_format}:{filter_options}" if filter_options else target_format

    with (
        tempfile.TemporaryDirectory(prefix="lo_profile_") as profile_dir,
        tempfile.TemporaryDirectory(prefix="lo_out_") as tmp_out_dir,
    ):
        profile_uri = Path(profile_dir).as_uri()
        cmd = [
            soffice,
            "--headless",
            "--nologo",
            "--nodefault",
            "--nofirststartwizard",
            f"-env:UserInstallation={profile_uri}",
            "--convert-to",
            convert_to,
            "--outdir",
            tmp_out_dir,
            str(src),
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        produced = Path(tmp_out_dir) / f"{src.stem}.{target_format}"
        if proc.returncode != 0 or not produced.exists() or produced.stat().st_size == 0:
            raise RuntimeError(
                f"LibreOffice conversion failed ({src.name} -> .{target_format}, "
                f"exit={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}"
            )
        shutil.copyfile(produced, dst)
        produced.unlink(missing_ok=True)
        return dst


def convert_batch_with_libreoffice(
    input_paths: list[Path],
    output_dir: str | Path,
    target_format: CanonicalFormat = "pdf",
    *,
    filter_options: str | None = None,
    soffice_path: str | None = None,
    timeout: int = 240,
) -> dict[Path, Path]:
    """Convert multiple files in a single headless LibreOffice boot (avoids repeated soffice startup overhead)."""
    if not input_paths:
        return {}
    out_root = Path(output_dir).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    resolved_inputs = [Path(p).resolve() for p in input_paths]
    soffice = _find_soffice(soffice_path)
    convert_to = f"{target_format}:{filter_options}" if filter_options else target_format

    with (
        tempfile.TemporaryDirectory(prefix="lo_profile_") as profile_dir,
        tempfile.TemporaryDirectory(prefix="lo_out_") as tmp_out_dir,
    ):
        profile_uri = Path(profile_dir).as_uri()
        cmd = [
            soffice,
            "--headless",
            "--nologo",
            "--nodefault",
            "--nofirststartwizard",
            f"-env:UserInstallation={profile_uri}",
            "--convert-to",
            convert_to,
            "--outdir",
            tmp_out_dir,
            *[str(p) for p in resolved_inputs],
        ]
        subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        results: dict[Path, Path] = {}
        for orig, src in zip(input_paths, resolved_inputs):
            produced = Path(tmp_out_dir) / f"{src.stem}.{target_format}"
            if produced.exists() and produced.stat().st_size > 0:
                dst = out_root / f"{src.stem}.{target_format}"
                shutil.copyfile(produced, dst)
                produced.unlink(missing_ok=True)
                results[orig] = dst
        return results


def normalize(
    input_path: str | Path,
    *,
    soffice_path: str | None = None,
    timeout: int = 120,
) -> ConversionResult:
    """Step 1: Normalize any supported document into a canonical format in the same directory.

    - .pdf, .docx, .xlsx, .pptx, .md, .html: pass-through untouched.
    - .txt: decoded with UTF-8/Japanese fallback -> .md (UTF-8).
    - Raster images: Pillow -> .pdf (EXIF-corrected, white background, multi-page TIFF safe).
    - .csv, .tsv: openpyxl -> .xlsx (UTF-8/JP encoding fallback, string-preserving).
    - Legacy/ODF docs & slides (.doc/.ppt/.odt/.odp/.rtf): LibreOffice -> .pdf.
    - Legacy/ODF spreadsheets (.xls/.xlsm/.xlsb/.ods): LibreOffice -> .xlsx.
    """
    src = Path(input_path).resolve()
    if not src.exists():
        raise FileNotFoundError(f"Input file not found: {src}")

    ext = src.suffix.lower()
    target_fmt = get_target_format(src)
    out_dir = src.parent

    # 1. Pass-through for already-canonical formats (.pdf, .docx, .xlsx, .pptx, .md, .html)
    if ext in CANONICAL_EXTS:
        return ConversionResult(src, src, target_fmt, converted=False, method="passthrough")

    # 3. Plain text (.txt) -> UTF-8 .md (no LibreOffice, preserves JP/VN encodings)
    if ext in PLAIN_TEXT_EXTS:
        dst = out_dir / f"{src.stem}.md"
        convert_txt_to_md(src, dst)
        return ConversionResult(src, dst, "md", converted=True, method="text_decode")

    # 4. Raster images -> PDF
    if ext in IMAGE_EXTS:
        dst = out_dir / f"{src.stem}.pdf"
        convert_image_to_pdf(src, dst)
        return ConversionResult(src, dst, "pdf", converted=True, method="pillow")

    # 5. CSV / TSV -> XLSX
    if ext in DELIMITED_EXTS:
        dst = out_dir / f"{src.stem}.xlsx"
        convert_delimited_to_xlsx(src, dst)
        return ConversionResult(src, dst, "xlsx", converted=True, method="openpyxl")

    # 6. Legacy / OpenDocument Office -> PDF (docs/slides) or XLSX (spreadsheets)
    dst = out_dir / f"{src.stem}.{target_fmt}"
    convert_with_libreoffice(src, dst, target_fmt, soffice_path=soffice_path, timeout=timeout)
    return ConversionResult(src, dst, target_fmt, converted=True, method="libreoffice")
