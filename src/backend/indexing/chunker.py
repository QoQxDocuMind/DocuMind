"""Structure-aware chunker: `unified.json` + `render_block(mode="index")` -> units, edges, table_rows."""

from __future__ import annotations

import re
from typing import Any

from backend.indexing.config import IndexingConfig
from backend.indexing.schemas import DocumentRecord, IndexUnit, TableRowRecord, UnitEdge, UnitType
from backend.indexing.tokenizer import clean_heading_text, estimate_tokens, tokenize_for_bm25
from backend.parsing.post_processing.render.run import render_block
from backend.parsing.post_processing.render.table import (
    _despan_html_table,
    _detect_table_layout,
    _flatten_header_rows,
    _grid_to_md,
    _parse_markdown_table,
    _resolve_ditto,
)

_DEL_STRIP_RE = re.compile(r"^(?:~~|<del>)(.*)(?:~~|</del>)$", re.DOTALL | re.IGNORECASE)
_TEXT_COALESCE_TYPES = frozenset({"paragraph", "list", "code", "formula"})
_SPLIT_SEPS = ("\n\n", "\n", "。", ". ", " ")


def _clean_heading_path(raw_path: Any) -> list[str]:
    if not isinstance(raw_path, list):
        return []
    out: list[str] = []
    for item in raw_path:
        cleaned = clean_heading_text(str(item))
        if cleaned:
            out.append(cleaned)
    return out


def _extract_location(blk: dict[str, Any]) -> dict[str, Any]:
    prov = blk.get("provenance") or {}
    loc: dict[str, Any] = {}
    if isinstance(prov.get("location"), dict):
        loc = dict(prov["location"])
    if prov.get("page_no") is not None and "page_no" not in loc:
        loc["page_no"] = prov["page_no"]
    if prov.get("page_end") is not None and "page_end" not in loc:
        loc["page_end"] = prov["page_end"]
    if prov.get("bbox") is not None and "bbox" not in loc:
        loc["bbox"] = prov["bbox"]
    return loc


def _is_fully_deprecated(blk: dict[str, Any], rendered: str) -> bool:
    enrichment = blk.get("enrichment") or {}
    if isinstance(enrichment, dict) and enrichment.get("struck_through"):
        return True
    payload = blk.get("payload") or {}
    if isinstance(payload, dict):
        st = payload.get("strikethrough")
        if isinstance(st, dict) and st.get("all_struck"):
            return True
    lines = [ln.strip() for ln in (rendered or "").splitlines() if ln.strip()]
    if not lines:
        return False
    return all(bool(_DEL_STRIP_RE.match(ln)) for ln in lines)


def _recursive_split(text: str, max_tokens: int, overlap_tokens: int) -> list[str]:
    """Fallback recursive splitter for oversized single text blocks."""
    s = (text or "").strip()
    if not s or estimate_tokens(s) <= max_tokens:
        return [s] if s else []

    for sep in _SPLIT_SEPS:
        if sep not in s:
            continue
        pieces = s.split(sep)
        if len(pieces) <= 1:
            continue
        chunks: list[str] = []
        cur: list[str] = []
        cur_tok = 0
        for piece in pieces:
            p = piece.strip()
            if not p:
                continue
            p_tok = estimate_tokens(p)
            if cur and cur_tok + p_tok > max_tokens:
                chunks.append(sep.join(cur).strip())
                # Keep overlap tail from previous chunk
                tail: list[str] = []
                tail_tok = 0
                for prev in reversed(cur):
                    pt = estimate_tokens(prev)
                    if tail_tok + pt > overlap_tokens:
                        break
                    tail.insert(0, prev)
                    tail_tok += pt
                cur = tail
                cur_tok = tail_tok
            cur.append(p)
            cur_tok += p_tok
        if cur:
            chunks.append(sep.join(cur).strip())
        if len(chunks) > 1 and all(estimate_tokens(c) <= max_tokens * 1.25 for c in chunks):
            return [c for c in chunks if c]

    # Hard character slice fallback for unbroken CJK/long tokens
    approx_chars = max(120, max_tokens * 2)
    step = max(60, approx_chars - overlap_tokens * 2)
    return [s[i : i + approx_chars].strip() for i in range(0, len(s), step) if s[i : i + approx_chars].strip()]


def _format_embed_text(source_file: str, heading_path: list[str], raw_content: str) -> str:
    prefix = f"[{source_file} | {' > '.join(heading_path)}]" if heading_path else f"[{source_file}]"
    return f"{prefix}\n{raw_content}"


def _parse_table_grid(payload: dict[str, Any]) -> tuple[list[str], list[list[str]]]:
    raw_html = (payload.get("html") or "").strip()
    raw_md = (payload.get("markdown") or "").strip()
    if raw_html:
        grid, row_is_header = _despan_html_table(raw_html)
    else:
        grid = _parse_markdown_table(raw_md)
        row_is_header = [True] + [False] * max(0, len(grid) - 1) if grid else []
    if not grid:
        return [], []
    kind, header_count = _detect_table_layout(grid, row_is_header)
    _resolve_ditto(grid, start_row=header_count if kind == "with_header" else 1)
    if kind == "with_header" and header_count > 0:
        return _flatten_header_rows(grid[:header_count]), grid[header_count:]
    n_cols = len(grid[0])
    return [f"Col {i + 1}" for i in range(n_cols)], grid


def _extract_doc_global_notes(doc: dict[str, Any]) -> str:
    notes: list[str] = []
    xmeta = (doc.get("document") or {}).get("xlsx_metadata")
    if isinstance(xmeta, dict):
        hidden = xmeta.get("hidden_sheets") or []
        if hidden:
            names = [str(s.get("name") if isinstance(s, dict) else s) for s in hidden[:10]]
            notes.append("Hidden sheets: " + ", ".join(names))
        ext = xmeta.get("external_links") or []
        if ext:
            notes.append(f"External links: {len(ext)}")
    for blk in (doc.get("blocks") or [])[:15]:
        if blk.get("type") in ("footnote", "note") and blk.get("text"):
            notes.append(str(blk["text"]).strip()[:200])
    return "\n".join(notes[:5])


def chunk_unified_document(
    doc: dict[str, Any],
    document_set_id: str,
    config: IndexingConfig,
) -> tuple[DocumentRecord, list[IndexUnit], list[UnitEdge], list[TableRowRecord]]:
    """Build `DocumentRecord`, `IndexUnit`s, 1-hop `UnitEdge`s, and large-table `TableRowRecord`s."""
    doc_meta = doc.get("document") or {}
    doc_id = str(doc_meta.get("doc_id") or doc_meta.get("source_file") or "unknown")
    source_file = str(doc_meta.get("source_file") or doc_id)
    source_format = str(doc_meta.get("source_format") or "")
    source_sha256 = str(doc_meta.get("source_sha256") or "")
    num_pages = doc_meta.get("num_pages")

    blocks: list[dict[str, Any]] = [b for b in (doc.get("blocks") or []) if isinstance(b, dict)]
    outline: list[dict[str, Any]] = []
    units: list[IndexUnit] = []
    table_rows: list[TableRowRecord] = []
    block_to_unit_ids: dict[str, list[str]] = {}
    unit_counter = 0

    def _next_uid() -> str:
        nonlocal unit_counter
        unit_counter += 1
        return f"{doc_id}::u_{unit_counter:04d}"

    def _add_unit(
        *,
        unit_type: UnitType,
        heading_path: list[str],
        raw_content: str,
        source_block_ids: list[str],
        location: dict[str, Any],
        is_deprecated: bool,
        table_block_id: str | None = None,
        image_path: str | None = None,
    ) -> IndexUnit:
        uid = _next_uid()
        heading_str = " ".join(heading_path)
        unit = IndexUnit(
            unit_id=uid,
            document_set_id=document_set_id,
            doc_id=doc_id,
            unit_order=unit_counter,
            unit_type=unit_type,
            heading_path=list(heading_path),
            raw_content=raw_content,
            embed_text=_format_embed_text(source_file, heading_path, raw_content),
            heading_tokens=tokenize_for_bm25(heading_str),
            content_tokens=tokenize_for_bm25(raw_content),
            source_block_ids=list(source_block_ids),
            table_block_id=table_block_id,
            image_path=image_path,
            location=location,
            is_deprecated=is_deprecated,
        )
        units.append(unit)
        for bid in source_block_ids:
            block_to_unit_ids.setdefault(bid, []).append(uid)
        return unit

    # Coalesce buffer for consecutive short text blocks sharing the same heading_path
    buf_texts: list[str] = []
    buf_bids: list[str] = []
    buf_heading: list[str] = []
    buf_loc: dict[str, Any] = {}
    buf_dep: list[bool] = []
    buf_tokens = 0
    buf_type: UnitType = "text"

    def _flush_buffer() -> None:
        nonlocal buf_texts, buf_bids, buf_heading, buf_loc, buf_dep, buf_tokens, buf_type
        if not buf_texts:
            return
        combined = "\n\n".join(buf_texts).strip()
        if combined:
            _add_unit(
                unit_type=buf_type,
                heading_path=buf_heading,
                raw_content=combined,
                source_block_ids=buf_bids,
                location=buf_loc,
                is_deprecated=bool(buf_dep) and all(buf_dep),
            )
        buf_texts, buf_bids, buf_heading, buf_loc, buf_dep = [], [], [], {}, []
        buf_tokens = 0
        buf_type = "text"

    current_heading: list[str] = []

    for blk in blocks:
        if not blk.get("include_in_markdown", True):
            continue
        btype = str(blk.get("type") or "paragraph")
        bid = str(blk.get("id") or "")
        payload = blk.get("payload") or {}
        hpath = _clean_heading_path(blk.get("heading_path")) or list(current_heading)
        loc = _extract_location(blk)

        if btype == "heading":
            _flush_buffer()
            current_heading = hpath or ([clean_heading_text(str(blk.get("text") or ""))] if blk.get("text") else [])
            lvl = int(payload.get("level") or 1)
            htxt = clean_heading_text(str(blk.get("text") or ""))
            if htxt:
                outline.append({"kind": "heading", "level": lvl, "text": htxt, "block_id": bid, "location": loc})
            continue

        if btype == "caption" and payload.get("target_block_id"):
            # Already rendered inline with its target table/figure in index mode
            continue

        rendered = render_block(blk, mode="index")
        if not rendered:
            continue
        is_dep = _is_fully_deprecated(blk, rendered)

        if btype in _TEXT_COALESCE_TYPES:
            tok = estimate_tokens(rendered)
            mapped_type: UnitType = "text" if btype in ("paragraph", "list") else btype  # type: ignore[assignment]
            if tok > config.chunk_max_tokens:
                _flush_buffer()
                for part in _recursive_split(rendered, config.chunk_max_tokens, config.chunk_overlap_tokens):
                    _add_unit(
                        unit_type=mapped_type,
                        heading_path=hpath,
                        raw_content=part,
                        source_block_ids=[bid] if bid else [],
                        location=loc,
                        is_deprecated=is_dep,
                    )
                continue

            same_section = (hpath == buf_heading) and (not buf_dep or buf_dep[0] == is_dep)
            if buf_texts and (not same_section or buf_tokens + tok > config.chunk_target_tokens):
                _flush_buffer()

            if not buf_texts:
                buf_heading = list(hpath)
                buf_loc = loc
                buf_type = mapped_type
            elif buf_type != mapped_type:
                buf_type = "text"
            buf_texts.append(rendered)
            if bid:
                buf_bids.append(bid)
            buf_dep.append(is_dep)
            buf_tokens += tok
            continue

        # Non-coalescable structured blocks flush text buffer first
        _flush_buffer()

        if btype == "table":
            caption = clean_heading_text(str(payload.get("caption") or ""))
            headers, body = _parse_table_grid(payload)
            outline.append(
                {
                    "kind": "table",
                    "block_id": bid,
                    "caption": caption,
                    "headers": headers[:20],
                    "num_rows": len(body),
                    "location": loc,
                }
            )
            if len(body) > config.large_table_rows:
                # Large table (>200 rows): 1 summary+sample unit in `units`, all raw rows in `table_rows`
                sample_md = _grid_to_md(headers, body[: config.large_table_sample_rows])
                desc = str(((blk.get("enrichment") or {}).get("description")) or "").strip()
                summary_parts = [
                    f"**Table:** {caption}" if caption else "**Large Table Summary**",
                    desc,
                    f"Columns ({len(headers)}): {', '.join(headers)}",
                    f"Total rows: {len(body)} (full rows stored in SQL `table_rows` under table_block_id=`{bid}`).",
                    "**Sample rows:**\n" + sample_md,
                ]
                _add_unit(
                    unit_type="table_summary",
                    heading_path=hpath,
                    raw_content="\n\n".join(p for p in summary_parts if p),
                    source_block_ids=[bid] if bid else [],
                    table_block_id=bid or None,
                    location=loc,
                    is_deprecated=is_dep,
                )
                for r_idx, row in enumerate(body):
                    row_dict = {
                        headers[c]: (row[c] if c < len(row) else "")
                        for c in range(len(headers))
                    }
                    table_rows.append(
                        TableRowRecord(
                            document_set_id=document_set_id,
                            doc_id=doc_id,
                            table_block_id=bid,
                            row_index=r_idx,
                            headers=headers,
                            row_data=row_dict,
                            location=loc,
                        )
                    )
            elif len(body) <= config.small_table_rows or not headers:
                _add_unit(
                    unit_type="table",
                    heading_path=hpath,
                    raw_content=rendered,
                    source_block_ids=[bid] if bid else [],
                    table_block_id=bid or None,
                    location=loc,
                    is_deprecated=is_dep,
                )
            else:
                # Medium table (21..200 rows): group rows with repeated column headers
                prefix_bits = [f"**{caption}**"] if caption else []
                desc = str(((blk.get("enrichment") or {}).get("description")) or "").strip()
                if desc:
                    prefix_bits.append(desc)
                prefix_str = "\n\n".join(prefix_bits)
                step = max(1, config.table_group_rows)
                for start in range(0, len(body), step):
                    chunk_rows = body[start : start + step]
                    chunk_md = _grid_to_md(headers, chunk_rows)
                    text_body = f"{prefix_str}\n\n{chunk_md}" if (prefix_str and start == 0) else chunk_md
                    row_loc = dict(loc)
                    row_loc["row_range"] = [start, start + len(chunk_rows) - 1]
                    _add_unit(
                        unit_type="table",
                        heading_path=hpath,
                        raw_content=text_body,
                        source_block_ids=[bid] if bid else [],
                        table_block_id=bid or None,
                        location=row_loc,
                        is_deprecated=is_dep,
                    )
            continue

        if btype == "figure":
            caption = clean_heading_text(str(payload.get("caption") or ""))
            img_path = str(payload.get("image_path") or "").strip() or None
            outline.append(
                {
                    "kind": "figure",
                    "block_id": bid,
                    "caption": caption,
                    "image_path": img_path,
                    "location": loc,
                }
            )
            _add_unit(
                unit_type="figure",
                heading_path=hpath,
                raw_content=rendered,
                source_block_ids=[bid] if bid else [],
                image_path=img_path,
                location=loc,
                is_deprecated=is_dep,
            )
            continue

        fallback_type: UnitType = btype if btype in ("comment", "note", "footnote") else "text"  # type: ignore[assignment]
        _add_unit(
            unit_type=fallback_type,
            heading_path=hpath,
            raw_content=rendered,
            source_block_ids=[bid] if bid else [],
            location=loc,
            is_deprecated=is_dep,
        )

    _flush_buffer()

    # Build 1-hop structural edges from sequential order and Parser provenance links
    edges_seen: set[tuple[str, str, str]] = set()
    edges: list[UnitEdge] = []

    def _add_edge(src_uid: str, dst_uid: str, edge_type: str) -> None:
        if not src_uid or not dst_uid or src_uid == dst_uid:
            return
        key = (src_uid, dst_uid, edge_type)
        if key in edges_seen:
            return
        edges_seen.add(key)
        edges.append(
            UnitEdge(
                document_set_id=document_set_id,
                src_unit_id=src_uid,
                dst_unit_id=dst_uid,
                edge_type=edge_type,  # type: ignore[arg-type]
            )
        )

    # Sequential next_chunk links
    for prev_u, next_u in zip(units, units[1:]):
        _add_edge(prev_u.unit_id, next_u.unit_id, "next_chunk")

    # Parser-provided semantic/structural links
    for blk in blocks:
        bid = str(blk.get("id") or "")
        src_uids = block_to_unit_ids.get(bid) or []
        if not src_uids:
            continue
        payload = blk.get("payload") or {}
        if not isinstance(payload, dict):
            continue

        # Comment -> target block
        target_bid = payload.get("target_block_id")
        if blk.get("type") == "comment" and target_bid:
            for dst_uid in block_to_unit_ids.get(str(target_bid), []):
                _add_edge(src_uids[0], dst_uid, "comment")

        # Block -> comment_ids
        for cm_bid in payload.get("comment_ids") or []:
            for dst_uid in block_to_unit_ids.get(str(cm_bid), []):
                _add_edge(src_uids[0], dst_uid, "comment")

        # Figure (xlsx_chart) -> source_table_ids
        ch = payload.get("xlsx_chart")
        if isinstance(ch, dict):
            for tbl_bid in ch.get("source_table_ids") or []:
                for dst_uid in block_to_unit_ids.get(str(tbl_bid), []):
                    _add_edge(src_uids[0], dst_uid, "source_table")

        # Inline figure -> parent_table_id
        parent_tid = payload.get("parent_table_id")
        if parent_tid:
            for dst_uid in block_to_unit_ids.get(str(parent_tid), []):
                _add_edge(src_uids[0], dst_uid, "parent_table")

        # Table -> referenced_table_ids
        xann = payload.get("xlsx_annotations")
        if isinstance(xann, dict):
            for ref_tid in xann.get("referenced_table_ids") or []:
                for dst_uid in block_to_unit_ids.get(str(ref_tid), []):
                    _add_edge(src_uids[0], dst_uid, "table_ref")

        # Footnote -> ref_block_id
        ref_bid = payload.get("ref_block_id")
        if blk.get("type") == "footnote" and ref_bid:
            for dst_uid in block_to_unit_ids.get(str(ref_bid), []):
                _add_edge(src_uids[0], dst_uid, "footnote_ref")

    doc_record = DocumentRecord(
        document_set_id=document_set_id,
        doc_id=doc_id,
        source_file=source_file,
        source_format=source_format,
        source_sha256=source_sha256,
        num_pages=num_pages if isinstance(num_pages, int) else None,
        doc_global_notes=_extract_doc_global_notes(doc),
        outline=outline,
        metadata={
            "parser_backend": doc_meta.get("parser_backend"),
            "red_flags": doc_meta.get("red_flags") or [],
            "languages": doc_meta.get("languages") or [],
        },
    )
    return doc_record, units, edges, table_rows
