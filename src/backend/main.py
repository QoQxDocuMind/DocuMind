"""FastAPI server for DocuMind parsing demo."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.auditing.config import AuditingConfig
from backend.auditing.run import resume_audit, run_audit
from backend.indexing.config import IndexingConfig
from backend.indexing.embedder import create_embedder
from backend.indexing.run import index_document, index_document_set
from backend.indexing.search import build_document_map, expand_context, query_table, search_hybrid
from backend.indexing.store import delete_document as delete_indexed_document
from backend.indexing.store import delete_document_set
from backend.parsing.parser.engines.docling import warmup_docling
from backend.parsing.post_processing.render.run import render_block
from backend.parsing.pre_processing.normalize import convert_with_libreoffice
from backend.parsing.run import parse

DEMO_ROOT = Path(__file__).resolve().parents[2]
INPUTS_DIR = DEMO_ROOT / "data" / "inputs" / "runs"
OUTPUTS_DIR = DEMO_ROOT / "data" / "outputs" / "runs"
REGISTRY_PATH = OUTPUTS_DIR / "_registry.json"

INPUTS_DIR.mkdir(parents=True, exist_ok=True)
OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)


def _recover_interrupted_jobs() -> None:
    """Mark any jobs left in `processing` state from a prior process/crash as `error`."""
    with _lock:
        reg = _load_registry()
        changed = False
        now = _now_iso()
        for rec in reg.values():
            if rec.get("status") != "processing":
                continue
            msg = "Interrupted: backend restarted before job completed."
            logs = list(rec.get("logs") or [])
            logs.append({"ts": now, "stage": "error", "action": "interrupted", "message": msg})
            rec["status"] = "error"
            rec["stage"] = "error"
            rec["error"] = msg
            rec["logs"] = logs
            rec["finished_at"] = now
            changed = True
        if changed:
            _save_registry(reg)


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    _recover_interrupted_jobs()
    threading.Thread(target=warmup_docling, name="docling-warmup", daemon=True).start()
    yield


app = FastAPI(title="DocuMind Parsing API", version="0.1.0", lifespan=_lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount("/files", StaticFiles(directory=str(OUTPUTS_DIR)), name="files")

_MAX_WORKERS = max(1, int(os.getenv("DOCUMIND_MAX_WORKERS", "1") or "1"))
_executor = ThreadPoolExecutor(max_workers=_MAX_WORKERS)
_lock = threading.Lock()
_pdfium_lock = threading.Lock()
_PAGE_CACHE_ROOT = Path(tempfile.gettempdir()) / "documind_page_cache"
_MD_IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+(\"[^\"]*\"))?\)")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_registry() -> dict[str, dict[str, Any]]:
    if not REGISTRY_PATH.exists():
        return {}
    try:
        return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def _save_registry(data: dict[str, dict[str, Any]]) -> None:
    REGISTRY_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _update_record(doc_id: str, **fields: Any) -> dict[str, Any]:
    with _lock:
        reg = _load_registry()
        rec = reg.get(doc_id, {"doc_id": doc_id})
        rec.update(fields)
        reg[doc_id] = rec
        _save_registry(reg)
        return rec


def _append_log(doc_id: str, stage: str, action: str, message: str, **extra: Any) -> None:
    entry = {"ts": _now_iso(), "stage": stage, "action": action, "message": message}
    with _lock:
        reg = _load_registry()
        rec = reg.get(doc_id)
        if rec is None:
            return
        logs = list(rec.get("logs") or [])
        logs.append(entry)
        rec["stage"] = stage
        rec["logs"] = logs
        rec.update(extra)
        reg[doc_id] = rec
        _save_registry(reg)


def _find_output_source(out_dir: Path, doc_id: str, saved_input: str | None = None) -> Path | None:
    """Locate the copied original source document inside `outputs/runs/<doc_id>/`."""
    if not out_dir.exists():
        return None
    if saved_input:
        cand = out_dir / saved_input
        if cand.is_file():
            return cand
    for p in sorted(out_dir.glob(f"{doc_id}.*")):
        if p.is_file() and p.suffix.lower() not in (".json", ".md", ".pdf"):
            return p
    pdf_cand = out_dir / f"{doc_id}.pdf"
    return pdf_cand if pdf_cand.is_file() else None


def _read_source_file_from_json(out_dir: Path, doc_id: str) -> str | None:
    jp = out_dir / f"{doc_id}.json"
    if not jp.is_file():
        return None
    try:
        doc_meta = (json.loads(jp.read_text(encoding="utf-8")).get("document") or {})
        sf = doc_meta.get("source_file")
        return str(sf) if sf else None
    except Exception:
        return None


def _sync_registry() -> dict[str, dict[str, Any]]:
    """Merge registry with any pre-existing parsed folders in `data/outputs/runs/`."""
    with _lock:
        reg = _load_registry()
        changed = False
        for child in sorted(OUTPUTS_DIR.iterdir()):
            if not child.is_dir() or child.name.startswith("_"):
                continue
            if child.name in reg:
                # Backfill missing extension on existing entries (e.g. full-dirty XLSX)
                cur_fn = str(reg[child.name].get("filename") or "")
                if "." not in cur_fn:
                    sf = _read_source_file_from_json(child, child.name)
                    if sf and "." in sf:
                        reg[child.name]["filename"] = sf
                        changed = True
                continue
            has_output = any((child / f"{child.name}{ext}").exists() for ext in (".preview.md", ".index.md", ".json"))
            if not has_output:
                continue
            inp = _find_output_source(child, child.name)
            source_name = inp.name if inp else (_read_source_file_from_json(child, child.name) or child.name)
            mtime = datetime.fromtimestamp(child.stat().st_mtime, tz=timezone.utc).isoformat()
            reg[child.name] = {
                "doc_id": child.name,
                "filename": source_name,
                "saved_input": inp.name if inp else None,
                "status": "done",
                "stage": "done",
                "do_enrich": True,
                "red_flags": [],
                "logs": [],
                "error": None,
                "created_at": mtime,
                "finished_at": mtime,
            }
            changed = True
        if changed:
            _save_registry(reg)
        return reg


def _make_doc_id(filename: str) -> str:
    stem = Path(filename).stem
    base = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_")[:64] or "doc"
    reg = _load_registry()
    candidate = base
    idx = 1
    while candidate in reg or (OUTPUTS_DIR / candidate).exists() or any(INPUTS_DIR.glob(f"{candidate}.*")):
        candidate = f"{base}_{idx}"
        idx += 1
    return candidate


def _decorate_record(rec: dict[str, Any]) -> dict[str, Any]:
    doc_id = rec["doc_id"]
    out_dir = OUTPUTS_DIR / doc_id
    output_files = (
        sorted(p.relative_to(out_dir).as_posix() for p in out_dir.rglob("*") if p.is_file())
        if out_dir.exists()
        else []
    )
    out_source = _find_output_source(out_dir, doc_id, rec.get("saved_input"))
    source_url = f"/files/{quote(doc_id)}/{quote(out_source.name)}" if out_source else None
    rendered_pdf = out_dir / f"{doc_id}.pdf"
    if rendered_pdf.exists():
        pdf_url = f"/files/{quote(doc_id)}/{quote(rendered_pdf.name)}"
    elif out_source and out_source.suffix.lower() == ".pptx":
        pdf_url = f"/api/documents/{quote(doc_id)}/pdf-bytes"
    else:
        pdf_url = None
    return {
        **rec,
        "filename": rec.get("filename") or (out_source.name if out_source else None) or doc_id,
        "red_flags": rec.get("red_flags") or [],
        "stage": rec.get("stage") or rec.get("status") or "unknown",
        "logs": rec.get("logs") or [],
        "metrics": rec.get("metrics"),
        "source_url": source_url,
        "pdf_url": pdf_url,
        "output_files": output_files,
    }


_HTML_IMG_TAG_RE = re.compile(
    r"""<img\b[^>]*\bsrc=["']([^"']+)["'][^>]*>""",
    re.IGNORECASE,
)


def _rewrite_preview_images(md: str, doc_id: str, base_url: str = "") -> str:
    # Always emit root-relative `/files/...` URLs so Vite proxy works both locally and inside Docker (`backend:8000`).
    prefix = f"/files/{quote(doc_id)}/"
    doc_dir = OUTPUTS_DIR / doc_id

    def _repl(match: re.Match[str]) -> str:
        alt, raw_path, title = match.group(1), match.group(2), match.group(3)
        if raw_path.startswith(("http://", "https://", "data:", "/")):
            return match.group(0)
        norm = raw_path.replace("\\", "/").lstrip("./")
        url = prefix + quote(norm, safe="/")
        return f"![{alt}]({url} {title})" if title else f"![{alt}]({url})"

    def _repl_html(match: re.Match[str]) -> str:
        raw_path = match.group(1).strip()
        if raw_path.startswith(("http://", "https://", "data:", "/")):
            return match.group(0)
        norm = raw_path.replace("\\", "/").lstrip("./")
        if not (doc_dir / norm).is_file():
            return "[Image]"
        url = prefix + quote(norm, safe="/")
        return f'<img src="{url}" alt="Image" />'

    out = _MD_IMG_RE.sub(_repl, md)
    if "<img" in out.lower():
        out = _HTML_IMG_TAG_RE.sub(_repl_html, out)
    return out


def _run_pipeline_job(
    doc_id: str,
    input_path: Path,
    do_enrich: bool,
    do_annotate: bool = True,
    do_index: bool = True,
    document_set_id: str = "default",
    audit_mode: Literal["none", "delta", "full"] = "none",
) -> None:
    """Background document pipeline: `parse -> index -> optional audit (delta | full)`."""
    t0 = time.perf_counter()

    def _on_progress(stage: str, action: str, message: str) -> None:
        _append_log(doc_id, stage, action, message)

    try:
        res = parse(
            input_path,
            outputs_root=OUTPUTS_DIR,
            do_enrich=do_enrich,
            do_annotate=do_annotate,
            on_progress=_on_progress,
        )
        index_stats: dict[str, Any] | None = None
        if do_index:
            _append_log(doc_id, "index", "start", f"Indexing into DocumentSet '{document_set_id}'...")
            idx_res = index_document(res.unified_json_path, document_set_id)
            index_stats = idx_res.model_dump()
            if idx_res.skipped:
                _append_log(doc_id, "index", "cached", "Skipped indexing (SHA256 cache hit)")
            else:
                _append_log(
                    doc_id,
                    "index",
                    "done",
                    f"Indexed {idx_res.num_units} unit(s), {idx_res.num_edges} edge(s), {idx_res.num_table_rows} table row(s)",
                )

        audit_summary: dict[str, Any] | None = None
        if do_index and audit_mode in ("delta", "full"):
            targets = [doc_id] if audit_mode == "delta" else None
            _append_log(doc_id, "audit", "start", f"Running {audit_mode} audit on DocumentSet '{document_set_id}'...")
            audit_res = run_audit(document_set_id, target_doc_ids=targets)
            audit_summary = {
                "run_id": audit_res.get("run_id"),
                "status": audit_res.get("status"),
                "report_path": audit_res.get("report_path"),
                "summary": (audit_res.get("report") or {}).get("summary"),
            }
            n_find = ((audit_summary.get("summary") or {}).get("total_findings")) or 0
            _append_log(doc_id, "audit", "done", f"Audit completed ({n_find} finding(s), run_id={audit_summary['run_id']})")

        elapsed = time.perf_counter() - t0
        tok_total = (res.metrics.get("tokens") or {}).get("total", 0)
        cost_usd = float(res.metrics.get("cost_usd") or 0.0)
        if tok_total and cost_usd > 0:
            summary = f"Completed in {elapsed:.1f}s ({tok_total:,} tokens · ${cost_usd:.4f})"
        elif tok_total:
            summary = f"Completed in {elapsed:.1f}s ({tok_total:,} tokens)"
        else:
            summary = f"Completed in {elapsed:.1f}s"
        _append_log(
            doc_id,
            "done",
            "complete",
            summary,
            status="done",
            red_flags=list(res.red_flags),
            metrics=res.metrics,
            document_set_id=document_set_id,
            index_stats=index_stats,
            audit_summary=audit_summary,
            error=None,
            finished_at=_now_iso(),
        )
    except Exception as exc:
        import traceback

        tb = traceback.extract_tb(exc.__traceback__)
        loc = f" @ {Path(tb[-1].filename).name}:{tb[-1].lineno}" if tb else ""
        elapsed = time.perf_counter() - t0
        err_msg = f"{type(exc).__name__}: {exc}{loc} (after {elapsed:.1f}s)"
        _append_log(
            doc_id,
            "error",
            "failed",
            err_msg,
            status="error",
            error=err_msg,
            finished_at=_now_iso(),
        )


def _get_ready_doc(doc_id: str) -> dict[str, Any]:
    rec = _sync_registry().get(doc_id)
    if not rec:
        raise HTTPException(status_code=404, detail=f"Document '{doc_id}' not found")
    if rec.get("status") == "processing":
        raise HTTPException(status_code=409, detail=f"Document '{doc_id}' is still processing")
    if rec.get("status") == "error":
        raise HTTPException(status_code=500, detail=rec.get("error") or "Parsing failed")
    return rec


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/documents", status_code=202)
async def upload_document(
    file: UploadFile = File(...),
    do_enrich: bool = Form(True),
    do_annotate: bool = Form(True),
    do_index: bool = Form(True),
    document_set_id: str = Form("default"),
    audit_mode: Literal["none", "delta", "full"] = Form("none"),
) -> dict[str, Any]:
    if not file.filename:
        raise HTTPException(status_code=400, detail="Missing filename")

    set_id = (document_set_id or "default").strip() or "default"
    doc_id = _make_doc_id(file.filename)
    ext = Path(file.filename).suffix.lower()
    saved_name = f"{doc_id}{ext}"
    saved_path = INPUTS_DIR / saved_name
    saved_path.write_bytes(await file.read())

    now = _now_iso()
    rec = _update_record(
        doc_id,
        filename=file.filename,
        saved_input=saved_name,
        status="processing",
        stage="pre",
        do_enrich=do_enrich,
        do_annotate=do_annotate,
        do_index=do_index,
        document_set_id=set_id,
        audit_mode=audit_mode,
        red_flags=[],
        logs=[{"ts": now, "stage": "pre", "action": "upload", "message": f"Uploaded {file.filename}"}],
        error=None,
        created_at=now,
        finished_at=None,
    )
    _executor.submit(_run_pipeline_job, doc_id, saved_path, do_enrich, do_annotate, do_index, set_id, audit_mode)
    return _decorate_record(rec)


@app.get("/api/documents")
def list_documents() -> list[dict[str, Any]]:
    docs = [_decorate_record(d) for d in _sync_registry().values()]
    docs.sort(key=lambda d: d.get("created_at") or "", reverse=True)
    return docs


@app.get("/api/documents/{doc_id}")
def get_document(doc_id: str) -> dict[str, Any]:
    rec = _sync_registry().get(doc_id)
    if not rec:
        raise HTTPException(status_code=404, detail=f"Document '{doc_id}' not found")
    return _decorate_record(rec)


@app.get("/api/documents/{doc_id}/preview")
def get_preview(doc_id: str, request: Request) -> dict[str, str]:
    _get_ready_doc(doc_id)
    path = OUTPUTS_DIR / doc_id / f"{doc_id}.preview.md"
    if not path.exists():
        raise HTTPException(status_code=404, detail="preview.md not found")
    raw_md = path.read_text(encoding="utf-8")
    return {
        "doc_id": doc_id,
        "content": _rewrite_preview_images(raw_md, doc_id, str(request.base_url)),
    }


@app.get("/api/documents/{doc_id}/index")
def get_index(doc_id: str) -> dict[str, str]:
    _get_ready_doc(doc_id)
    path = OUTPUTS_DIR / doc_id / f"{doc_id}.index.md"
    if not path.exists():
        raise HTTPException(status_code=404, detail="index.md not found")
    return {"doc_id": doc_id, "content": path.read_text(encoding="utf-8")}


def _read_pdf_pages_meta(pdf_path: Path) -> tuple[int, list[dict[str, Any]]]:
    """Read `(mtime_ns, [{page_no, width, height}, ...])` from a PDF without rendering."""
    import pypdfium2 as pdfium

    mtime_ns = pdf_path.stat().st_mtime_ns
    pages_meta: list[dict[str, Any]] = []
    with _pdfium_lock:
        doc = pdfium.PdfDocument(str(pdf_path))
        try:
            for idx in range(len(doc)):
                pw, ph = doc[idx].get_size()
                pages_meta.append(
                    {
                        "page_no": idx + 1,
                        "width": round(float(pw)),
                        "height": round(float(ph)),
                    }
                )
        finally:
            doc.close()
    return mtime_ns, pages_meta


@app.get("/api/documents/{doc_id}/json")
def get_unified_json(doc_id: str, request: Request) -> dict[str, Any]:
    _get_ready_doc(doc_id)
    path = OUTPUTS_DIR / doc_id / f"{doc_id}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Unified JSON not found")
    data = json.loads(path.read_text(encoding="utf-8"))
    base_url = str(request.base_url)
    for blk in data.get("blocks") or []:
        raw_preview = render_block(blk, mode="preview")
        blk["markdown"] = {
            "preview": _rewrite_preview_images(raw_preview, doc_id, base_url) if raw_preview else "",
            "index": render_block(blk, mode="index"),
        }
    try:
        pdf_path = _resolve_pdf_path(doc_id)
        mtime_ns, pdf_pages = _read_pdf_pages_meta(pdf_path)
        data["pdf_meta"] = {"mtime": mtime_ns, "pages": pdf_pages}
        doc_meta = data.setdefault("document", {})
        if not doc_meta.get("num_pages") and pdf_pages:
            doc_meta["num_pages"] = len(pdf_pages)
    except HTTPException:
        pass
    return data


def _resolve_pdf_path(doc_id: str) -> Path:
    rec = _sync_registry().get(doc_id)
    if not rec:
        raise HTTPException(status_code=404, detail=f"Document '{doc_id}' not found")
    out_dir = OUTPUTS_DIR / doc_id
    rendered_pdf = out_dir / f"{doc_id}.pdf"
    if rendered_pdf.exists():
        return rendered_pdf
    out_source = _find_output_source(out_dir, doc_id, rec.get("saved_input"))
    if out_source and out_source.suffix.lower() == ".pptx":
        convert_with_libreoffice(out_source, rendered_pdf, "pdf")
        if rendered_pdf.exists():
            return rendered_pdf
    raise HTTPException(status_code=404, detail=f"PDF not available for '{doc_id}'")


@app.get("/api/documents/{doc_id}/pdf-bytes")
def get_pdf_bytes(doc_id: str) -> FileResponse:
    """Serve PDF as octet-stream so browser download managers (e.g. IDM) do not hijack it with 204."""
    return FileResponse(
        _resolve_pdf_path(doc_id),
        media_type="application/octet-stream",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@app.get("/api/documents/{doc_id}/pages/{page_no}")
def get_pdf_page_image(
    doc_id: str,
    page_no: int,
    scale: float = 1.5,
    v: str | None = None,  # noqa: ARG001 - cache-busting query param
) -> FileResponse:
    """Render a PDF page to WebP via pypdfium2 (Chromium PDFium) cached in `/tmp` (zero files in `data/`)."""
    import pypdfium2 as pdfium

    if page_no < 1:
        raise HTTPException(status_code=400, detail="page_no must be >= 1")
    clamped_scale = max(0.5, min(2.5, float(scale)))
    pdf_path = _resolve_pdf_path(doc_id)
    mtime_ns = pdf_path.stat().st_mtime_ns

    cache_dir = _PAGE_CACHE_ROOT / doc_id / str(mtime_ns)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / f"p{page_no:04d}_{int(round(clamped_scale * 100))}_v2.webp"

    if not cache_path.exists():
        with _pdfium_lock:
            if not cache_path.exists():
                import pymupdf
                from PIL import Image

                fdoc = pymupdf.open(str(pdf_path))
                try:
                    if page_no > len(fdoc):
                        raise HTTPException(status_code=404, detail=f"Page {page_no} out of range (1..{len(fdoc)})")
                    page = fdoc[page_no - 1]
                    has_note_icons = False
                    while True:
                        target = next(
                            (a for a in (page.annots() or ()) if (a.type[1] if a.type else "") in ("Text", "Popup")),
                            None,
                        )
                        if target is None:
                            break
                        page.delete_annot(target)
                        has_note_icons = True
                    if has_note_icons:
                        pix = page.get_pixmap(matrix=pymupdf.Matrix(clamped_scale, clamped_scale), alpha=False)
                        pil_img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                    else:
                        doc = pdfium.PdfDocument(str(pdf_path))
                        try:
                            pil_img = doc[page_no - 1].render(scale=clamped_scale).to_pil()
                        finally:
                            doc.close()
                    tmp_path = cache_path.with_suffix(".tmp.webp")
                    pil_img.save(tmp_path, format="WEBP", quality=85, method=4)
                    tmp_path.replace(cache_path)
                finally:
                    fdoc.close()

    return FileResponse(
        cache_path,
        media_type="image/webp",
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@app.delete("/api/documents/{doc_id}")
def delete_document(doc_id: str) -> dict[str, str]:
    with _lock:
        reg = _load_registry()
        if doc_id not in reg:
            raise HTTPException(status_code=404, detail=f"Document '{doc_id}' not found")
        rec = reg.pop(doc_id)
        _save_registry(reg)

    set_id = str(rec.get("document_set_id") or "default")
    try:
        delete_indexed_document(IndexingConfig.from_env(), set_id, doc_id)
    except Exception:
        pass

    out_dir = OUTPUTS_DIR / doc_id
    if out_dir.exists():
        shutil.rmtree(out_dir, ignore_errors=True)
    for inp in INPUTS_DIR.glob(f"{doc_id}.*"):
        inp.unlink(missing_ok=True)
    return {"deleted": doc_id}


# === Indexing API (ParadeDB: BM25 + pgvector HNSW + Structural Edges) ===


class IndexSetRequest(BaseModel):
    doc_ids: list[str] = Field(min_length=1)
    force: bool = False


class HybridSearchRequest(BaseModel):
    query: str = Field(min_length=1)
    top_k: int = Field(default=10, ge=1, le=100)
    doc_ids: list[str] | None = None
    include_deprecated: bool = False
    per_doc_cap: int | None = None


@app.post("/api/indexing/sets/{set_id}/index")
def api_index_document_set(set_id: str, body: IndexSetRequest) -> dict[str, Any]:
    """Index existing parsed `unified.json` outputs into a ParadeDB `DocumentSet`."""
    sources: list[Path] = []
    for doc_id in body.doc_ids:
        jp = OUTPUTS_DIR / doc_id / f"{doc_id}.json"
        if not jp.is_file():
            raise HTTPException(status_code=404, detail=f"Parsed JSON not found for doc_id='{doc_id}'")
        sources.append(jp)
    results = index_document_set(sources, set_id, force=body.force)
    return {"document_set_id": set_id, "results": [r.model_dump() for r in results]}


@app.post("/api/indexing/sets/{set_id}/search")
def api_search_hybrid(set_id: str, body: HybridSearchRequest) -> dict[str, Any]:
    """Run BM25 + Vector + RRF hybrid search on a `DocumentSet`."""
    cfg = IndexingConfig.from_env()
    emb = create_embedder(cfg)
    hits = search_hybrid(
        cfg,
        emb,
        set_id,
        body.query,
        top_k=body.top_k,
        doc_ids=body.doc_ids,
        include_deprecated=body.include_deprecated,
        per_doc_cap=body.per_doc_cap,
    )
    return {"document_set_id": set_id, "hits": [h.model_dump() for h in hits]}


@app.get("/api/indexing/sets/{set_id}/units/{unit_id}/context")
def api_expand_context(set_id: str, unit_id: str) -> dict[str, Any]:
    """Return a unit's raw content, global document notes, and 1-hop `edges` neighbors."""
    ctx = expand_context(IndexingConfig.from_env(), set_id, unit_id)
    if ctx is None:
        raise HTTPException(status_code=404, detail=f"Unit '{unit_id}' not found in set '{set_id}'")
    return ctx.model_dump()


@app.get("/api/indexing/sets/{set_id}/tables/{doc_id}/{table_block_id}")
def api_query_table(
    set_id: str,
    doc_id: str,
    table_block_id: str,
    keyword: str | None = None,
    start_row: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    """Query rows of a large table from `table_rows` (or fallback `units`)."""
    rows = query_table(
        IndexingConfig.from_env(),
        set_id,
        doc_id,
        table_block_id,
        keyword=keyword,
        start_row=start_row,
        limit=limit,
    )
    return {"document_set_id": set_id, "doc_id": doc_id, "table_block_id": table_block_id, "rows": rows}


@app.get("/api/indexing/sets/{set_id}/map")
def api_document_map(
    set_id: str,
    target_doc_ids: str | None = None,
    top_keywords: int = 40,
    top_pairs: int = 30,
) -> dict[str, Any]:
    """Build `DocumentMap` (`Table of Contents`, `Cross-Doc Keywords`, `Similar Chunks`) for Auditing."""
    targets = [d.strip() for d in target_doc_ids.split(",") if d.strip()] if target_doc_ids else None
    dmap = build_document_map(
        IndexingConfig.from_env(),
        set_id,
        target_doc_ids=targets,
        top_keywords=top_keywords,
        top_pairs=top_pairs,
    )
    return dmap.model_dump()


@app.delete("/api/indexing/sets/{set_id}")
def api_delete_document_set(set_id: str) -> dict[str, str]:
    """Delete all indexed documents, units, edges, and table rows for a `DocumentSet`."""
    delete_document_set(IndexingConfig.from_env(), set_id)
    return {"deleted_set": set_id}


# === Auditing API (LangGraph: plan -> trace -> verify -> report) ===


class RunAuditRequest(BaseModel):
    target_doc_ids: list[str] | None = None
    require_plan_approval: bool = False


class ResumeAuditRequest(BaseModel):
    topics: list[dict[str, Any]]


class ReviewFindingRequest(BaseModel):
    review_status: Literal["open", "confirmed", "false_positive", "resolved"]


@app.post("/api/auditing/sets/{set_id}/run")
def api_run_audit(set_id: str, body: RunAuditRequest) -> dict[str, Any]:
    """Run Full (`target_doc_ids=None`) or Delta (`target_doc_ids=[...]`) audit on a `DocumentSet`."""
    base_cfg = AuditingConfig.from_env()
    acfg = AuditingConfig(
        **{**base_cfg.__dict__, "require_plan_approval": body.require_plan_approval}
    )
    return run_audit(set_id, target_doc_ids=body.target_doc_ids, audit_config=acfg)


@app.post("/api/auditing/runs/{run_id}/resume")
def api_resume_audit(run_id: str, body: ResumeAuditRequest) -> dict[str, Any]:
    """Resume an interrupted HITL audit run with human-approved topics."""
    return resume_audit(run_id, body.topics)


@app.get("/api/auditing/runs/{run_id}")
def api_get_audit_report(run_id: str) -> dict[str, Any]:
    """Read a saved `audit_report.json` from `data/outputs/audits/<run_id>/`."""
    acfg = AuditingConfig.from_env()
    rp = acfg.outputs_root / run_id / "audit_report.json"
    if not rp.is_file():
        raise HTTPException(status_code=404, detail=f"Audit report not found for run_id='{run_id}'")
    return json.loads(rp.read_text(encoding="utf-8"))


@app.patch("/api/auditing/runs/{run_id}/findings/{finding_id}")
def api_review_finding(run_id: str, finding_id: str, body: ReviewFindingRequest) -> dict[str, Any]:
    """HITL 2 Post-Audit Review: update `review_status` (`confirmed` / `false_positive` / `resolved`)."""
    acfg = AuditingConfig.from_env()
    rp = acfg.outputs_root / run_id / "audit_report.json"
    if not rp.is_file():
        raise HTTPException(status_code=404, detail=f"Audit report not found for run_id='{run_id}'")
    report = json.loads(rp.read_text(encoding="utf-8"))
    for finding in report.get("findings") or []:
        if finding.get("finding_id") == finding_id:
            finding["review_status"] = body.review_status
            rp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            return {"run_id": run_id, "finding_id": finding_id, "review_status": body.review_status}
    raise HTTPException(status_code=404, detail=f"Finding '{finding_id}' not found in run '{run_id}'")
