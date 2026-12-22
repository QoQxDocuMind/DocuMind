"""Main renderer entry point for `post/render` (Unified JSON -> Markdown)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

from backend.parsing.post_processing.render.figure import render_figure
from backend.parsing.post_processing.render.formula import sanitize_latex
from backend.parsing.post_processing.render.table import render_table

RenderMode = Literal["index", "preview"]


def render_block(blk: dict[str, Any], mode: RenderMode = "preview") -> str:
    """Render a single Unified JSON block into Markdown (`index` or `preview`)."""
    if not blk.get("include_in_markdown", True):
        return ""

    btype = blk.get("type", "paragraph")
    text = (blk.get("text") or "").strip()
    payload = blk.get("payload") or {}
    enrichment = blk.get("enrichment")

    rendered = ""
    if btype == "heading":
        lvl = max(1, min(int(payload.get("level") or 1), 6))
        rendered = f"{'#' * lvl} {text}" if text else ""
    elif btype == "paragraph":
        rendered = re.sub(r"\n{3,}", "\n\n", text)
    elif btype == "list":
        ordered = bool(payload.get("ordered", False))
        lines: list[str] = []
        for item in payload.get("items") or []:
            if isinstance(item, dict):
                itxt = (item.get("text") or "").strip()
                ilvl = max(0, int(item.get("level") or 0))
                item_ordered = item.get("ordered")
                use_ordered = ordered if item_ordered is None else bool(item_ordered)
            else:
                itxt, ilvl, use_ordered = str(item).strip(), 0, ordered
            if itxt:
                marker = "1." if use_ordered else "-"
                lines.append(f"{'  ' * ilvl}{marker} {itxt}")
        rendered = "\n".join(lines)
    elif btype == "table":
        rendered = render_table(payload, enrichment, mode)
    elif btype == "formula":
        latex = sanitize_latex(payload.get("latex") or text)
        if latex:
            math_md = f"$$\n{latex}\n$$" if payload.get("display", True) else f"${latex}$"
            desc = ((enrichment or {}).get("description") or "").strip() if mode == "index" else ""
            rendered = f"{desc}\n\n{math_md}" if desc else math_md
    elif btype == "code":
        lang = (payload.get("language") or "").strip()
        raw_code = blk.get("text") or ""
        if raw_code.strip():
            rendered = f"```{lang}\n{raw_code.rstrip()}\n```"
    elif btype == "figure":
        rendered = render_figure(payload, enrichment, mode)
    elif btype == "footnote":
        if text:
            if mode == "index":
                rendered = f"*Footnote:* {text}"
            else:
                marker = (payload.get("marker") or "").strip()
                if marker and text.startswith(marker):
                    rest = text[len(marker):].lstrip()
                    rendered = f"**{marker}** {rest}" if rest else f"**{marker}**"
                else:
                    rendered = text
    elif btype == "comment":
        author = (payload.get("author") or "").strip()
        resolved = bool(payload.get("resolved", False))
        anchor = (payload.get("anchor_text") or "").strip()
        replies = payload.get("replies") or []
        kind = (payload.get("kind") or "comment").strip().lower()
        kind_title = "Note" if kind in ("cell_note", "sticky_note") else "Comment"
        meta_parts: list[str] = []
        if author:
            meta_parts.append(author)
        if resolved:
            meta_parts.append("resolved")
        if anchor:
            short_anchor = anchor if len(anchor) <= 60 else anchor[:57] + "..."
            meta_parts.append(f'on "{short_anchor}"')
        meta_str = f" ({' · '.join(meta_parts)})" if meta_parts else ""
        label = f"*{kind_title}" if mode == "index" else f"**{kind_title}"
        label_end = "*" if mode == "index" else "**"
        lines = []
        if text:
            t_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            lines.append(f"{label}{meta_str}:{label_end} {t_lines[0]}")
            for extra_ln in t_lines[1:]:
                lines.append(extra_ln)
        elif replies:
            lines.append(f"{label}{meta_str}:{label_end}")
        for rep in replies:
            if not isinstance(rep, dict):
                continue
            r_txt = (rep.get("text") or "").strip()
            if not r_txt:
                continue
            r_author = (rep.get("author") or "").strip()
            r_prefix = f"Reply ({r_author}):" if r_author else "Reply:"
            r_lines = [ln.strip() for ln in r_txt.splitlines() if ln.strip()]
            if mode == "index":
                lines.append(f"- *{r_prefix}* {r_lines[0]}")
            else:
                lines.append(f"- **{r_prefix}** {r_lines[0]}")
            for extra_r in r_lines[1:]:
                lines.append(f"  {extra_r}")
        rendered = "\n".join(lines)
    elif btype == "note":
        if text:
            n_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            prefix = "*Speaker Note:*" if mode == "index" else "**Speaker Note:**"
            out_lines = [f"{prefix} {n_lines[0]}"]
            for extra_ln in n_lines[1:]:
                out_lines.append(extra_ln)
            rendered = "\n".join(out_lines)
    elif btype == "caption":
        if mode == "index" and payload.get("target_block_id"):
            rendered = ""
        else:
            rendered = f"*{text}*" if text else ""
    elif btype in ("header", "footer"):
        if text:
            rendered = f"*{text}*" if mode == "preview" else text

    return rendered.strip()


def _render_workbook_alerts(doc: dict[str, Any]) -> str:
    """Render workbook-level XLSX alerts (hidden sheets, stale formula cache, external links, Visio) for `index` mode."""
    xmeta = (doc.get("document") or {}).get("xlsx_metadata")
    if not isinstance(xmeta, dict):
        return ""
    lines: list[str] = []
    hidden_sheets = xmeta.get("hidden_sheets") or []
    if isinstance(hidden_sheets, list) and hidden_sheets:
        names = [
            f"{s.get('name')} ({s.get('state')})" if isinstance(s, dict) else str(s)
            for s in hidden_sheets[:10]
        ]
        lines.append("- **Hidden sheets:** " + ", ".join(names))
    f_sum = xmeta.get("formula_summary")
    if isinstance(f_sum, dict):
        stale = int(f_sum.get("stale_cache_count") or 0)
        errs = int(f_sum.get("error_count") or 0)
        if stale > 0 or errs > 0:
            bits = []
            if stale > 0:
                bits.append(f"{stale} stale cache")
            if errs > 0:
                bits.append(f"{errs} formula error(s)")
            lines.append("- **Formula audit:** " + ", ".join(bits))
    ext_links = xmeta.get("external_links") or []
    if isinstance(ext_links, list) and ext_links:
        targets = [
            str(e.get("target") or e) if isinstance(e, dict) else str(e)
            for e in ext_links[:5]
        ]
        lines.append("- **External links:** " + ", ".join(f"`{t}`" for t in targets))
    visio = xmeta.get("embedded_visio") or []
    if isinstance(visio, list) and visio:
        lines.append(f"- **Embedded Visio diagrams:** {len(visio)}")
    if not lines:
        return ""
    return "### Workbook Alerts\n" + "\n".join(lines)


def render(
    source: dict[str, Any] | str | Path,
    *,
    mode: RenderMode = "index",
    output_path: str | Path | None = None,
    show_page_markers: bool = True,
) -> str | Path:
    """Render a Unified Document JSON (dict or file path) into Markdown (`index` or `preview`).

    - When `source` is a `dict` and `output_path` is None: returns the rendered Markdown string.
    - When `source` is a file path (or `output_path` is given): writes `.index.md` / `.preview.md` and returns its `Path`.
    """
    src_path: Path | None = None
    if isinstance(source, (str, Path)):
        src_path = Path(source).resolve()
        doc = json.loads(src_path.read_text(encoding="utf-8"))
    else:
        doc = source

    chunks: list[str] = []
    if mode == "index":
        wb_alerts = _render_workbook_alerts(doc)
        if wb_alerts:
            chunks.append(wb_alerts)
    last_page: int | None = None

    for blk in doc.get("blocks") or []:
        if not blk.get("include_in_markdown", True):
            continue

        page_no = (blk.get("provenance") or {}).get("page_no")
        if show_page_markers and page_no is not None and page_no != last_page:
            chunks.append(f"<!-- page: {page_no} -->")
            last_page = page_no

        rendered = render_block(blk, mode=mode)
        if rendered:
            chunks.append(rendered)

    md_text = "\n\n".join(chunks) + ("\n" if chunks else "")

    if src_path is None and output_path is None:
        return md_text

    if output_path is not None:
        dst = Path(output_path).resolve()
    else:
        assert src_path is not None
        suffix = ".index.md" if mode == "index" else ".preview.md"
        dst = src_path.parent / f"{src_path.stem}{suffix}"

    dst.write_text(md_text, encoding="utf-8")
    return dst
