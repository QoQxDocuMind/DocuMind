"""Fail-fast input validation for `pre_processing` (empty, encrypted, or corrupted PDF/OOXML files)."""

from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_OOXML_REQUIRED_PARTS: dict[str, str] = {
    ".docx": "word/document.xml",
    ".xlsx": "xl/workbook.xml",
    ".pptx": "ppt/presentation.xml",
}


class DocumentCorruptedError(ValueError):
    """Raised when an input document is empty, truncated, or structurally invalid."""


class DocumentEncryptedError(ValueError):
    """Raised when an input document requires a password to open."""


def _validate_ooxml(src: Path, required_part: str) -> None:
    with src.open("rb") as fh:
        header = fh.read(8)
    if header.startswith(_OLE2_MAGIC):
        raise DocumentEncryptedError(f"Encrypted Office document (password required): {src.name}")

    try:
        with zipfile.ZipFile(src, "r") as zf:
            try:
                info = zf.getinfo(required_part)
            except KeyError as exc:
                raise DocumentCorruptedError(
                    f"Corrupted Office document ({src.name}): missing {required_part}"
                ) from exc
            if info.flag_bits & 1:
                raise DocumentEncryptedError(f"Encrypted Office part ({required_part}) in {src.name}")
            raw_xml = zf.read(info)
    except zipfile.BadZipFile as exc:
        raise DocumentCorruptedError(f"Corrupted Office archive: {src.name}") from exc

    try:
        ET.fromstring(raw_xml)
    except ET.ParseError as exc:
        raise DocumentCorruptedError(f"Malformed XML ({required_part}) in {src.name}: {exc}") from exc


def _validate_pdf(src: Path) -> None:
    import pymupdf

    try:
        doc = pymupdf.open(src)
    except Exception as exc:
        raise DocumentCorruptedError(f"Corrupted or unreadable PDF ({src.name}): {exc}") from exc
    try:
        if doc.needs_pass:
            raise DocumentEncryptedError(f"Encrypted PDF (password required): {src.name}")
        if doc.page_count == 0:
            raise DocumentCorruptedError(f"PDF has 0 pages: {src.name}")
    finally:
        doc.close()


def compute_file_sha256(input_path: str | Path) -> str:
    """Compute hex SHA-256 digest of `input_path` using streaming reads."""
    h = hashlib.sha256()
    with Path(input_path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def validate(input_path: str | Path) -> str:
    """Validate that `input_path` exists, is non-empty, and is neither encrypted nor corrupted.

    Returns the lowercase hex SHA-256 digest of the validated source file.
    """
    src = Path(input_path).resolve()
    if not src.exists():
        raise FileNotFoundError(f"Input file not found: {src}")
    if not src.is_file():
        raise DocumentCorruptedError(f"Input path is not a file: {src}")
    if src.stat().st_size == 0:
        raise DocumentCorruptedError(f"Input file is empty (0 bytes): {src.name}")

    ext = src.suffix.lower()
    if ext in _OOXML_REQUIRED_PARTS:
        _validate_ooxml(src, _OOXML_REQUIRED_PARTS[ext])
    elif ext == ".pdf":
        _validate_pdf(src)
    return compute_file_sha256(src)
