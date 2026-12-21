"""PaddleOCR-VL remote (`remote`: Kaggle/Colab async `/parse`) & local (`local`: Paddle Serving `/layout-parsing`) parser branch.

Handles: `.pdf` (native PDF, scanned PDF, and red-flagged Office/XLSX sheets converted to PDF).
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pypdfium2 as pdfium
import requests

_RETRYABLE_STATUS = {429, 502, 503, 504, 524}
_HEADERS = {"ngrok-skip-browser-warning": "true"}
_MAX_UPLOAD_BYTES = 80 * 1024 * 1024  # Safe margin under Cloudflare's 100 MB request body limit
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "0.0.0.0", "::1"}


@dataclass
class PaddleParseResult:
    source_path: Path
    json_path: Path
    data: list[dict[str, Any]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)


def _poll_job(
    base_url: str,
    job_id: str,
    idle_timeout: int = 600,
    poll_interval: float = 2.0,
    on_page_progress: Callable[[int, int], None] | None = None,
    max_queue_wait: int = 3600,
) -> list[dict[str, Any]]:
    job_url = f"{base_url}/jobs/{job_id}"
    started_at = time.monotonic()
    deadline = started_at + idle_timeout
    last_done = -1
    while time.monotonic() < deadline:
        try:
            resp = requests.get(job_url, headers=_HEADERS, timeout=30)
            if resp.status_code in _RETRYABLE_STATUS:
                time.sleep(poll_interval)
                continue
            resp.raise_for_status()
            payload = resp.json()
            status = payload.get("status")
            done_p = payload.get("done_pages")
            total_p = payload.get("total_pages")
            # Do not count idle timeout while waiting in Kaggle's queue before parsing actually begins
            if status in ("queued", "pending") and (time.monotonic() - started_at) < max_queue_wait:
                deadline = time.monotonic() + idle_timeout
                if on_page_progress:
                    on_page_progress(0, int(total_p) if isinstance(total_p, int) and total_p > 0 else 0)
            elif isinstance(done_p, int) and done_p != last_done:
                last_done = done_p
                deadline = time.monotonic() + idle_timeout  # Reset idle timer on every completed page
                if on_page_progress and isinstance(total_p, int) and total_p > 0:
                    on_page_progress(done_p, total_p)
            if status == "done":
                pages = payload.get("pages")
                if not isinstance(pages, list):
                    raise ValueError(f"Invalid job response from {job_url}: {list(payload.keys())}")
                return pages
            if status == "error":
                raise RuntimeError(f"Remote Kaggle PaddleOCR-VL failed: {payload.get('error')}")
        except requests.RequestException:
            if time.monotonic() + poll_interval >= deadline:
                raise
        time.sleep(poll_interval)
    raise TimeoutError(f"Kaggle job {job_id} stalled (no new page completed for {idle_timeout}s; last_done={last_done})")


def _send_pdf_chunk(
    base_url: str,
    filename: str,
    pdf_bytes: bytes,
    idle_timeout: int,
    max_retries: int = 2,
    on_page_progress: Callable[[int, int], None] | None = None,
    use_doc_orientation_classify: bool = True,
) -> list[dict[str, Any]]:
    endpoint = f"{base_url}/parse"
    params = {"use_doc_orientation_classify": "true" if use_doc_orientation_classify else "false"}
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            resp = requests.post(
                endpoint,
                params=params,
                files={"file": (filename, pdf_bytes, "application/pdf")},
                headers=_HEADERS,
                timeout=120,
            )
            if resp.status_code in _RETRYABLE_STATUS and attempt < max_retries:
                time.sleep(3 * (attempt + 1))
                continue
            resp.raise_for_status()
            payload = resp.json()
            if "job_id" in payload:
                return _poll_job(base_url, payload["job_id"], idle_timeout=idle_timeout, on_page_progress=on_page_progress)
            pages = payload.get("pages")
            if not isinstance(pages, list):
                raise ValueError(f"Unexpected remote response format from {endpoint}: {list(payload.keys())}")
            return pages
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < max_retries:
                time.sleep(3 * (attempt + 1))
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _strip_sticky_note_icons(pdf_bytes: bytes) -> bytes:
    """Remove PDF Sticky Note (`Text`) and `Popup` icon annotations from an in-memory copy before OCR.

    Keeps `StrikeOut`, `Ink`, `Highlight`, `Underline` intact and never touches the original PDF on disk.
    """
    try:
        import pymupdf

        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    except Exception:
        return pdf_bytes
    removed = False
    try:
        for page in doc:
            while True:
                target = next(
                    (a for a in (page.annots() or ()) if (a.type[1] if a.type else "") in ("Text", "Popup")),
                    None,
                )
                if target is None:
                    break
                page.delete_annot(target)
                removed = True
        if not removed:
            return pdf_bytes
        return doc.tobytes(deflate=True)
    except Exception:
        return pdf_bytes
    finally:
        doc.close()


def _chunk_large_pdf(src: Path, max_bytes: int = _MAX_UPLOAD_BYTES) -> list[tuple[int, bytes]]:
    """Return `(start_page_idx, pdf_bytes)` chunks; keeps a single chunk when file <= `max_bytes`."""
    if src.stat().st_size <= max_bytes:
        return [(0, _strip_sticky_note_icons(src.read_bytes()))]

    doc = pdfium.PdfDocument(str(src))
    try:
        n_pages = len(doc)
        est_chunks = max(2, (src.stat().st_size // max_bytes) + 1)
        pages_per_chunk = max(1, (n_pages + est_chunks - 1) // est_chunks)
        chunks: list[tuple[int, bytes]] = []
        for start in range(0, n_pages, pages_per_chunk):
            end = min(n_pages, start + pages_per_chunk)
            sub = pdfium.PdfDocument.new()
            sub.import_pages(doc, pages=list(range(start, end)))
            buf = io.BytesIO()
            sub.save(buf)
            sub.close()
            chunks.append((start, _strip_sticky_note_icons(buf.getvalue())))
        return chunks
    finally:
        doc.close()


def _resolve_paddle_url_and_mode(
    remote_url: str | None,
    api_mode: str | None,
) -> tuple[str, str]:
    """Resolve `(base_url, mode)` where `mode` is `'remote'` (Kaggle/Colab `/parse`) or `'local'` (`/layout-parsing`)."""
    raw_mode = (api_mode if api_mode is not None else (os.getenv("PADDLE_API_MODE") or "auto")).strip().lower()
    if raw_mode not in ("auto", "remote", "local"):
        raise ValueError(f"Invalid PADDLE_API_MODE={raw_mode!r}; expected 'auto', 'remote', or 'local'.")

    env_paddle = (os.getenv("PADDLE_URL") or os.getenv("KAGGLE_PADDLE_URL") or "").strip()
    env_sepaal = (os.getenv("SEPAAL_PADDLE_BASE_URL") or "").strip()

    if remote_url is not None and remote_url.strip():
        target_url = remote_url.strip()
        came_from_sepaal = False
    elif raw_mode == "local" and env_sepaal:
        target_url = env_sepaal
        came_from_sepaal = True
    elif env_paddle:
        target_url = env_paddle
        came_from_sepaal = False
    elif env_sepaal:
        target_url = env_sepaal
        came_from_sepaal = True
    else:
        raise ValueError("Missing `PADDLE_URL` (or `SEPAAL_PADDLE_BASE_URL`) in environment or `remote_url` argument.")

    base_url = target_url.rstrip("/")
    if base_url.endswith("/layout-parsing"):
        base_url = base_url[: -len("/layout-parsing")].rstrip("/")
        if raw_mode == "auto":
            return base_url, "local"

    if raw_mode == "auto":
        host = (urlparse(base_url).hostname or "").lower()
        mode = "local" if (came_from_sepaal or host in _LOCAL_HOSTS) else "remote"
        return base_url, mode
    return base_url, raw_mode


def _send_local_layout_page(
    endpoint: str,
    png_bytes: bytes,
    *,
    timeout: int,
    use_doc_orientation_classify: bool,
    max_retries: int = 2,
) -> dict[str, Any]:
    """Call local PaddleOCR-VL Serving `POST /layout-parsing` for one rendered page image."""
    payload = {
        "file": base64.b64encode(png_bytes).decode("ascii"),
        "fileType": 1,
        "useLayoutDetection": True,
        "useDocOrientationClassify": use_doc_orientation_classify,
        "useDocUnwarping": False,
        "temperature": 0,
    }
    headers = {"X-Request-Timeout-Seconds": str(timeout)}
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            resp = requests.post(endpoint, json=payload, headers=headers, timeout=timeout)
            if resp.status_code in _RETRYABLE_STATUS and attempt < max_retries:
                retry_after = (resp.headers.get("Retry-After") or "").strip()
                delay = float(retry_after) if retry_after.isdecimal() else float(2 ** (attempt + 1))
                time.sleep(min(delay, 30.0))
                continue
            resp.raise_for_status()
            body = resp.json()
            if body.get("errorCode"):
                raise RuntimeError(f"Local Paddle Serving failed: {body.get('errorMsg') or body.get('errorCode')}")
            res_list = ((body.get("result") or {}).get("layoutParsingResults")) or []
            if not res_list or not isinstance(res_list[0], dict):
                return {"parsing_res_list": []}
            pruned = res_list[0].get("prunedResult")
            return dict(pruned) if isinstance(pruned, dict) else {"parsing_res_list": []}
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < max_retries:
                time.sleep(min(2.0 * (attempt + 1), 10.0))
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _parse_via_local_serving(
    src: Path,
    base_url: str,
    *,
    timeout: int,
    on_progress: Callable[[str], None] | None,
    use_doc_orientation_classify: bool,
) -> list[dict[str, Any]]:
    """Render each PDF page cleanly and send to local PaddleOCR-VL Serving (`/layout-parsing`)."""
    import pymupdf
    from PIL import Image

    clean_bytes = _strip_sticky_note_icons(src.read_bytes())
    endpoint = f"{base_url}/layout-parsing"
    dpi = max(72, int(os.getenv("PADDLE_LOCAL_DPI", "150")))
    max_pixels = max(500_000, int(os.getenv("PADDLE_MAX_PAGE_PIXELS", "2500000")))

    doc = pymupdf.open(stream=clean_bytes, filetype="pdf")
    pages_data: list[dict[str, Any]] = []
    try:
        total = len(doc)
        for p_idx in range(total):
            page = doc[p_idx]
            scale = dpi / 72.0
            est_w = max(1.0, float(page.rect.width) * scale)
            est_h = max(1.0, float(page.rect.height) * scale)
            if est_w * est_h > max_pixels:
                scale *= math.sqrt(max_pixels / (est_w * est_h))
            pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
            pw, ph = int(pix.width), int(pix.height)
            png_bytes = pix.tobytes("png")

            # Skip blank white pages without calling Paddle
            with Image.open(io.BytesIO(png_bytes)) as im, im.convert("RGB") as rgb:
                is_white = rgb.getextrema() == ((255, 255), (255, 255), (255, 255))

            if is_white:
                pruned: dict[str, Any] = {"parsing_res_list": [], "width": pw, "height": ph}
            else:
                pruned = _send_local_layout_page(
                    endpoint,
                    png_bytes,
                    timeout=timeout,
                    use_doc_orientation_classify=use_doc_orientation_classify,
                )
                pruned.setdefault("width", pw)
                pruned.setdefault("height", ph)
                pruned.setdefault("parsing_res_list", [])

            pruned["page_index"] = p_idx
            pages_data.append(pruned)
            if on_progress is not None:
                on_progress(f"Parsing PDF via local PaddleOCR-VL ({p_idx + 1}/{total} pages)...")
    finally:
        doc.close()
    return pages_data


def check_paddle_readiness(
    *,
    remote_url: str | None = None,
    api_mode: str | None = None,
    timeout: float = 5.0,
) -> tuple[bool, str]:
    """Fail-fast reachability probe for PaddleOCR-VL (`remote` or `local`) before uploading pages."""
    base_url, mode = _resolve_paddle_url_and_mode(remote_url, api_mode)
    probe_urls = [f"{base_url}/health", f"{base_url}/"]
    last_err = ""
    for url in probe_urls:
        try:
            resp = requests.get(url, headers=_HEADERS, timeout=timeout)
            if resp.status_code < 500:
                return True, f"Paddle ({mode}) reachable at {base_url} (HTTP {resp.status_code})"
            last_err = f"HTTP {resp.status_code} from {url}"
        except requests.RequestException as exc:
            last_err = f"{type(exc).__name__}: {exc}"
    return False, f"Paddle ({mode}) unreachable at {base_url} ({last_err})"


def parse_with_paddle(
    input_path: str | Path,
    *,
    remote_url: str | None = None,
    api_mode: str | None = None,
    idle_timeout: int | None = None,
    on_progress: Callable[[str], None] | None = None,
    use_doc_orientation_classify: bool = True,
) -> PaddleParseResult:
    """Parse a `.pdf` via PaddleOCR-VL (`remote`: Kaggle/Colab `/parse`, or `local`: Paddle Serving `/layout-parsing`)."""
    src = Path(input_path).resolve()
    if not src.exists():
        raise FileNotFoundError(f"Input file not found: {src}")
    if src.suffix.lower() != ".pdf":
        raise ValueError(f"Expected .pdf file, got {src.suffix!r}")

    effective_idle_timeout = (
        idle_timeout
        if idle_timeout is not None
        else int(os.getenv("PADDLE_IDLE_TIMEOUT") or os.getenv("KAGGLE_PADDLE_IDLE_TIMEOUT") or "600")
    )

    base_url, mode = _resolve_paddle_url_and_mode(remote_url, api_mode)

    if os.getenv("ENABLE_PADDLE_READINESS", "1").strip().lower() not in ("0", "false", "off"):
        ok, msg = check_paddle_readiness(remote_url=base_url, api_mode=mode)
        if not ok:
            raise ConnectionError(msg)

    if mode == "local":
        pages_data = _parse_via_local_serving(
            src,
            base_url,
            timeout=effective_idle_timeout,
            on_progress=on_progress,
            use_doc_orientation_classify=use_doc_orientation_classify,
        )
    else:
        chunks = _chunk_large_pdf(src)
        pages_data = []
        for c_idx, (start_idx, blob) in enumerate(chunks, start=1):
            chunk_name = src.name if len(chunks) == 1 else f"{src.stem}_part{c_idx}.pdf"

            def _report(done_p: int, total_p: int) -> None:
                if on_progress is not None:
                    on_progress(f"Parsing PDF via PaddleOCR-VL ({done_p}/{total_p} pages)...")

            chunk_pages = _send_pdf_chunk(
                base_url,
                chunk_name,
                blob,
                idle_timeout=effective_idle_timeout,
                on_page_progress=_report if on_progress else None,
                use_doc_orientation_classify=use_doc_orientation_classify,
            )
            for offset, page_obj in enumerate(chunk_pages):
                if isinstance(page_obj, dict):
                    target = page_obj["res"] if isinstance(page_obj.get("res"), dict) else page_obj
                    target["page_index"] = start_idx + offset
                pages_data.append(page_obj)

    json_path = src.parent / f"{src.stem}.json"
    json_path.write_text(json.dumps(pages_data, ensure_ascii=False, indent=2), encoding="utf-8")

    return PaddleParseResult(
        source_path=src,
        json_path=json_path,
        data=pages_data,
        metadata={"backend": "pdf_paddle", "mode": mode, "remote_url": base_url, "pages": len(pages_data)},
    )
