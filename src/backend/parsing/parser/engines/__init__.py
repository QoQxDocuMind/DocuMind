"""Low-level parsing engines (`paddle`, `docling`, and future `xlsx_custom`)."""

from backend.parsing.parser.engines.docling import parse_with_docling, warmup_docling
from backend.parsing.parser.engines.paddle import parse_with_paddle

__all__ = ["parse_with_docling", "parse_with_paddle", "warmup_docling"]
