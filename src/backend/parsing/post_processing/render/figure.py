"""Figure rendering for `post_processing/render` (`table`, `formula`, `chart`, `diagram_json`, `diagram_xml`, `picture`, `composite`)."""

from __future__ import annotations

import re
from typing import Any, Literal

from backend.parsing.post_processing.render.formula import sanitize_latex
from backend.parsing.post_processing.render.table import render_table

RenderMode = Literal["index", "preview"]
_MULTILINE_STRIKE_RE = re.compile(r"~~(.*?)~~", re.DOTALL)


def _normalize_inline_strike(text: str) -> str:
    """Repair multi-line or whitespace-padded `~~...~~` spans so Markdown strikethrough renders cleanly."""
    if not text or "~~" not in text:
        return text

    def _fix(m: re.Match[str]) -> str:
        inner = m.group(1)
        if "\n" not in inner and inner == inner.strip():
            return f"~~{inner}~~"
        fixed_lines: list[str] = []
        for ln in inner.splitlines():
            s = ln.strip()
            if not s:
                fixed_lines.append("")
            elif s.startswith(("- ", "* ", "• ")):
                bullet, rest = s[:2], s[2:].strip()
                fixed_lines.append(f"{bullet}~~{rest}~~" if rest else ln)
            else:
                fixed_lines.append(f"~~{s}~~")
        return "\n".join(fixed_lines)

    return _MULTILINE_STRIKE_RE.sub(_fix, text)


_HTML_CELL_RE = re.compile(r"(<t[hd]\b[^>]*>)(.*?)(</t[hd]>)", re.IGNORECASE | re.DOTALL)


def _strike_md_line(text: str) -> str:
    s = (text or "").strip()
    if not s or (s.startswith("~~") and s.endswith("~~")):
        return text
    return f"~~{s}~~"


def _strike_multiline_text(text: str) -> str:
    if not text:
        return ""
    return "\n".join(_strike_md_line(ln) if ln.strip() else ln for ln in text.splitlines())


def _strike_html_table_cells(html_s: str) -> str:
    def _wrap_cell(m: re.Match[str]) -> str:
        open_tag, inner, close_tag = m.group(1), m.group(2), m.group(3)
        if not inner.strip() or "<del>" in inner.lower() or "~~" in inner:
            return m.group(0)
        return f"{open_tag}<del>{inner.strip()}</del>{close_tag}"

    return _HTML_CELL_RE.sub(_wrap_cell, html_s)


def _chart_to_md_table(ch: dict[str, Any], *, parent_struck: bool = False) -> str:
    lines: list[str] = []
    is_struck = parent_struck or bool(ch.get("struck_through"))
    title = (ch.get("title") or "").strip()
    ctype = (ch.get("chart_type") or "chart").strip()
    header_title = f"**{title}** ({ctype})" if title else f"**Chart ({ctype})**"
    unit = (ch.get("unit") or "").strip()
    y2 = (ch.get("y2_label") or "").strip()
    if unit:
        header_title += f" — Unit: {unit}"
    if y2:
        header_title += f" | Secondary Y: {y2}"
    if is_struck:
        header_title = _strike_md_line(header_title)
    lines.append(header_title)

    labels = ch.get("labels") or []
    series = ch.get("series") or []
    if labels and series:
        col0 = (ch.get("x_label") or "Category").strip()
        cols = [col0] + [f"{s['name']} ({s['unit']})" if s.get("unit") else s.get("name", "") for s in series]
        if is_struck:
            cols = [_strike_md_line(c) if c.strip() else "" for c in cols]
        lines.append("| " + " | ".join(cols) + " |")
        lines.append("| " + " | ".join(["---"] * len(cols)) + " |")
        for i, lbl in enumerate(labels):
            vals = [s["values"][i] if i < len(s.get("values") or []) else "" for s in series]
            row_cells = [str(lbl)] + [str(v) for v in vals]
            if is_struck:
                row_cells = [_strike_md_line(c) if c.strip() else "" for c in row_cells]
            lines.append("| " + " | ".join(row_cells) + " |")

    notes = ch.get("notes") or []
    if notes:
        note_str = "; ".join(str(n) for n in notes)
        lines.append("**Notes:** " + (_strike_md_line(note_str) if is_struck else note_str))
    return "\n".join(lines)


def _diagram_to_indexing_md(diag: dict[str, Any], *, parent_struck: bool = False) -> str:
    """Render clean, ID-free, deduplicated groups + nodes + connections for RAG indexing."""
    diag_struck = parent_struck or bool(diag.get("struck_through"))
    groups = sorted(enumerate(diag.get("groups") or []), key=lambda t: (t[1].get("order") or 10**9, t[0]))
    nodes = sorted(enumerate(diag.get("nodes") or []), key=lambda t: (t[1].get("order") or 10**9, t[0]))
    edges = sorted(enumerate(diag.get("edges") or []), key=lambda t: (t[1].get("order") or 10**9, t[0]))

    id_to_label: dict[str, str] = {}
    struck_ids: set[str] = set()
    valid_nodes: list[dict[str, Any]] = []
    for _, g in groups:
        gt = (g.get("title") or "").strip()
        if g.get("id") and gt:
            id_to_label[g["id"]] = gt

    for _, n in nodes:
        lbl = (n.get("label") or "").strip()
        vnote = (n.get("visual_note") or "").strip()
        if not lbl and not vnote:
            continue
        display = lbl or f"[Visual: {vnote}]"
        if n.get("id"):
            id_to_label[n["id"]] = display
            if diag_struck or n.get("struck_through"):
                struck_ids.add(n["id"])
        valid_nodes.append(n)

    parts: list[str] = []

    if groups:
        g_lines = ["**Groups:**"]
        for _, g in groups:
            gid = g.get("id", "")
            gtitle = (g.get("title") or "").strip()
            if not gtitle:
                continue
            members = [
                _strike_md_line((n.get("label") or "").strip())
                if (diag_struck or n.get("struck_through"))
                else (n.get("label") or "").strip()
                for n in valid_nodes
                if n.get("group_id") == gid and (n.get("label") or "").strip()
            ]
            line_txt = f"{gtitle}: {', '.join(members)}" if members else gtitle
            g_lines.append(f"- {_strike_md_line(line_txt)}" if diag_struck else f"- {line_txt}")
        if len(g_lines) > 1:
            parts.append("\n".join(g_lines))

    detail_lines: list[str] = []
    for n in valid_nodes:
        lbl = (n.get("label") or "").strip()
        details = [str(d).strip() for d in (n.get("details") or []) if str(d).strip()]
        vnote = (n.get("visual_note") or "").strip()
        if details or vnote:
            extra = "; ".join(details + ([f"visual: {vnote}"] if vnote else []))
            entry = f"{lbl or 'Item'}: {extra}"
            if diag_struck or n.get("struck_through"):
                entry = _strike_md_line(entry)
            detail_lines.append(f"- {entry}")
    if detail_lines:
        parts.append("**Details:**\n" + "\n".join(detail_lines))

    seen_edges: set[tuple[str, str, str, str]] = set()
    conn_lines: list[str] = []
    for _, e in edges:
        src_id = e.get("source", "")
        tgt_id = e.get("target", "")
        src_lbl = id_to_label.get(src_id)
        tgt_lbl = id_to_label.get(tgt_id)
        if not src_lbl or not tgt_lbl:
            continue
        elbl = (e.get("label") or "").strip()
        direction = e.get("direction", "uni")
        key = (src_lbl, tgt_lbl, elbl, direction)
        if key in seen_edges:
            continue
        seen_edges.add(key)

        if direction == "none":
            arrow = f"--({elbl})--" if elbl else "---"
        elif direction == "bi":
            arrow = f"<--({elbl})-->" if elbl else "<-->"
        else:
            arrow = f"--({elbl})-->" if elbl else "-->"
        s_disp = _strike_md_line(src_lbl) if (not diag_struck and src_id in struck_ids) else src_lbl
        t_disp = _strike_md_line(tgt_lbl) if (not diag_struck and tgt_id in struck_ids) else tgt_lbl
        conn = f"[{s_disp}] {arrow} [{t_disp}]"
        conn_lines.append(f"- {_strike_md_line(conn)}" if diag_struck else f"- {conn}")

    if conn_lines:
        parts.append("**Connections:**\n" + "\n".join(conn_lines))

    if diag.get("legend"):
        leg_str = "; ".join(str(x) for x in diag["legend"])
        parts.append("**Legend:** " + (_strike_md_line(leg_str) if diag_struck else leg_str))
    if diag.get("notes"):
        note_str = "; ".join(str(x) for x in diag["notes"])
        parts.append("**Notes:** " + (_strike_md_line(note_str) if diag_struck else note_str))

    return "\n\n".join(parts)


_CROSSED_PREFIX_RE = re.compile(
    r"^\s*(?:\\text\{\s*crossed\s*out\s*:?\s*\}|crossed\s*out\s*:)\s*",
    re.IGNORECASE,
)


def _render_formula_md(raw_latex: str, struck: bool) -> str:
    txt = (raw_latex or "").strip()
    if _CROSSED_PREFIX_RE.match(txt):
        txt = _CROSSED_PREFIX_RE.sub("", txt).strip()
        struck = True
    latex = sanitize_latex(txt)
    if not latex:
        return ""
    if struck and r"\xcancel{" not in latex and r"\cancel{" not in latex:
        return f"$$\n\\xcancel{{{latex}}}\n$$"
    return f"$$\n{latex}\n$$"


def _get_tables_html(enrichment: dict[str, Any]) -> list[str]:
    """Return list of HTML table strings (supports `tables` list and legacy `table_html` str)."""
    items = [str(t).strip() for t in (enrichment.get("tables") or []) if str(t).strip()]
    legacy = str(enrichment.get("table_html") or "").strip()
    if legacy and legacy not in items:
        items.insert(0, legacy)
    return items


def _get_formulas_latex(enrichment: dict[str, Any]) -> list[str]:
    """Return list of LaTeX formula strings (supports `formulas` list and legacy `formula_latex` str)."""
    items = [str(f).strip() for f in (enrichment.get("formulas") or []) if str(f).strip()]
    legacy = str(enrichment.get("formula_latex") or "").strip()
    if legacy and legacy not in items:
        items.insert(0, legacy)
    return items


def _get_diagrams_json(enrichment: dict[str, Any]) -> list[dict[str, Any]]:
    """Return list of `DiagramData` dicts (supports new `diagrams_json` list and legacy `diagram_json` dict)."""
    items = enrichment.get("diagrams_json")
    if isinstance(items, list) and items:
        return [d for d in items if isinstance(d, dict)]
    legacy = enrichment.get("diagram_json")
    return [legacy] if isinstance(legacy, dict) else []


def _get_diagrams_xml(enrichment: dict[str, Any]) -> list[str]:
    """Return list of Draw.io XML strings (supports new `diagrams_xml` list and legacy `diagram_xml` str)."""
    items = enrichment.get("diagrams_xml")
    if isinstance(items, list) and items:
        return [x.strip() for x in items if isinstance(x, str) and x.strip()]
    legacy = enrichment.get("diagram_xml")
    return [legacy.strip()] if isinstance(legacy, str) and legacy.strip() else []


def _get_diagram_mermaids(enrichment: dict[str, Any]) -> list[str]:
    """Return list of Mermaid strings (supports new `list[str]` and legacy `str`)."""
    raw = enrichment.get("diagram_mermaid")
    if isinstance(raw, list):
        return [m for m in raw if isinstance(m, str) and m.strip()]
    if isinstance(raw, str) and raw.strip():
        return [raw]
    return []


def _get_image_type(enrichment: dict[str, Any]) -> str:
    """Resolve effective figure type from `components` (1 item -> single type; 2+ -> 'composite') or legacy `image_type`."""
    comps = enrichment.get("components")
    if isinstance(comps, list) and comps:
        uniq = list(dict.fromkeys(str(c) for c in comps if c))
        if len(uniq) == 1:
            return uniq[0]
        if len(uniq) > 1:
            return "composite"
    return str(enrichment.get("image_type") or "picture")


def _render_native_xlsx_chart_fallback(ch: dict[str, Any]) -> str:
    """Render exact OOXML `xlsx_chart` series as a Markdown table when VLM enrichment is absent."""
    title = str(ch.get("title") or "").strip()
    ctype = str(ch.get("chart_type") or "chart").strip()
    series = ch.get("series") or []
    parts: list[str] = []
    if title:
        parts.append(f"**{title}** ({ctype} chart)")
    if isinstance(series, list) and series:
        cats: list[str] = []
        for s in series:
            if isinstance(s, dict) and s.get("categories"):
                cats = [str(c) for c in s["categories"]]
                break
        max_len = max(
            (len(s.get("values") or []) for s in series if isinstance(s, dict)),
            default=0,
        )
        if max_len > 0:
            if not cats:
                cats = [str(i + 1) for i in range(max_len)]
            cols = ["Category"] + [
                str(s.get("name") or f"Series {i + 1}")
                for i, s in enumerate(series)
                if isinstance(s, dict)
            ]
            rows = [
                "| " + " | ".join(cols) + " |",
                "| " + " | ".join("---" for _ in cols) + " |",
            ]
            for r_idx in range(min(len(cats), max_len)):
                vals = [
                    str((s.get("values") or [])[r_idx]) if r_idx < len(s.get("values") or []) else ""
                    for s in series
                    if isinstance(s, dict)
                ]
                rows.append("| " + " | ".join([cats[r_idx], *vals]) + " |")
            parts.append("\n".join(rows))
    return "\n\n".join(parts)


def _append_xlsx_figure_meta(rendered: str, payload: dict[str, Any], *, include_series_fallback: bool = False) -> str:
    """Append deterministic XLSX figure metadata (`parent_table_id`, `xlsx_chart` source links) for `index` mode."""
    extra: list[str] = []
    parent_tid = str(payload.get("parent_table_id") or "").strip()
    if parent_tid:
        extra.append(f"*Embedded in table:* `{parent_tid}`")

    ch = payload.get("xlsx_chart")
    if isinstance(ch, dict):
        if include_series_fallback:
            fb = _render_native_xlsx_chart_fallback(ch)
            if fb:
                rendered = f"{rendered}\n\n{fb}" if rendered else fb
        src_refs = [str(r) for r in (ch.get("source_refs") or []) if r]
        src_tids = [str(t) for t in (ch.get("source_table_ids") or []) if t]
        if src_refs or src_tids:
            bits: list[str] = []
            if src_refs:
                bits.append(", ".join(f"`{r}`" for r in src_refs))
            if src_tids:
                bits.append("table: " + ", ".join(f"`{t}`" for t in src_tids))
            extra.append("*Chart source:* " + " (".join(bits) + (")" if len(bits) == 2 else ""))

    if not extra:
        return rendered
    note_block = "\n".join(extra)
    return f"{rendered}\n\n{note_block}" if rendered else note_block


def render_figure(payload: dict[str, Any], enrichment: dict[str, Any] | None, mode: RenderMode) -> str:
    """Render a Unified JSON `figure` block for `index` or `preview` mode."""
    caption = (payload.get("caption") or "").strip()
    preview_caption = "" if payload.get("caption_block_id") else caption
    img_path = (payload.get("image_path") or "").strip()
    parts: list[str] = []

    if not enrichment:
        if mode == "preview" and img_path:
            img_md = f"![{caption}]({img_path})"
            return f"{img_md}\n\n*{preview_caption}*" if preview_caption else img_md
        base = f"**{caption}**" if caption else ""
        return _append_xlsx_figure_meta(base, payload, include_series_fallback=True) if mode == "index" else base

    itype = _get_image_type(enrichment)
    desc = _normalize_inline_strike((enrichment.get("description") or "").strip())
    root_struck = bool(enrichment.get("struck_through"))

    if mode == "index":
        if caption:
            parts.append(f"**{caption}**")
        if desc:
            parts.append(desc)

        if itype == "table":
            for tbl_html in _get_tables_html(enrichment):
                if root_struck:
                    tbl_html = _strike_html_table_cells(tbl_html)
                has_merged = "rowspan" in tbl_html.lower() or "colspan" in tbl_html.lower()
                tbl_md = render_table(
                    {"caption": "", "html": tbl_html, "markdown": "", "has_merged_cells": has_merged},
                    None,
                    "index",
                )
                if tbl_md:
                    parts.append(tbl_md)

        if itype == "formula":
            for raw_f in _get_formulas_latex(enrichment):
                f_md = _render_formula_md(raw_f, root_struck)
                if f_md:
                    parts.append(f_md)

        if itype == "chart":
            for ch in enrichment.get("charts") or []:
                parts.append(_chart_to_md_table(ch, parent_struck=root_struck))

        if itype in ("diagram_json", "diagram_xml"):
            for diag in _get_diagrams_json(enrichment):
                diag_md = _diagram_to_indexing_md(diag, parent_struck=root_struck)
                if diag_md:
                    parts.append(diag_md)
                elif root_struck or diag.get("struck_through"):
                    parts.append("~~**[Struck-through Diagram]**~~")

        if itype == "picture":
            ext_txt = _normalize_inline_strike((enrichment.get("extracted_text") or "").strip())
            if ext_txt:
                if root_struck:
                    ext_txt = _strike_multiline_text(ext_txt)
                parts.append(f"**Extracted Text:**\n{ext_txt}")

        if itype == "composite":
            seen_tbls: set[str] = set()
            for tbl_html in _get_tables_html(enrichment):
                th = tbl_html.strip()
                norm_th = re.sub(r"\s+", " ", th)
                if th and norm_th not in seen_tbls:
                    seen_tbls.add(norm_th)
                    if root_struck:
                        th = _strike_html_table_cells(th)
                    has_merged = "rowspan" in th.lower() or "colspan" in th.lower()
                    tbl_md = render_table({"caption": "", "html": th, "markdown": "", "has_merged_cells": has_merged}, None, "index")
                    if tbl_md:
                        parts.append(tbl_md)
            seen_forms: set[str] = set()
            for raw_f in _get_formulas_latex(enrichment):
                latex = sanitize_latex(raw_f)
                norm_f = re.sub(r"\s+", "", latex)
                if latex and norm_f not in seen_forms:
                    seen_forms.add(norm_f)
                    parts.append(_render_formula_md(latex, root_struck))
            for ch in enrichment.get("charts") or []:
                parts.append(_chart_to_md_table(ch, parent_struck=root_struck))
            for diag in _get_diagrams_json(enrichment):
                diag_md = _diagram_to_indexing_md(diag, parent_struck=root_struck)
                if diag_md:
                    parts.append(diag_md)
            ext_txt = _normalize_inline_strike((enrichment.get("extracted_text") or "").strip())
            if ext_txt:
                if root_struck:
                    ext_txt = _strike_multiline_text(ext_txt)
                parts.append(f"**Extracted Text:**\n{ext_txt}")

        rendered_idx = "\n\n".join(p for p in parts if p)
        return _append_xlsx_figure_meta(rendered_idx, payload, include_series_fallback=False)

    if mode == "preview":
        if itype == "table":
            tbls = _get_tables_html(enrichment)
            if tbls:
                rendered_tbls: list[str] = []
                for idx, tbl_html in enumerate(tbls):
                    if root_struck:
                        tbl_html = _strike_html_table_cells(tbl_html)
                    has_merged = "rowspan" in tbl_html.lower() or "colspan" in tbl_html.lower()
                    tbl_md = render_table(
                        {"caption": preview_caption if idx == 0 else "", "html": tbl_html, "markdown": "", "has_merged_cells": has_merged},
                        None,
                        "preview",
                    )
                    if tbl_md:
                        rendered_tbls.append(tbl_md)
                if rendered_tbls:
                    return "\n\n".join(rendered_tbls)
            return f"![{caption}]({img_path})" if img_path else ""

        if itype == "formula":
            f_mds = [m for raw_f in _get_formulas_latex(enrichment) if (m := _render_formula_md(raw_f, root_struck))]
            if f_mds:
                return "\n\n".join(f_mds)
            return f"![{caption}]({img_path})" if img_path else ""

        if itype == "chart":
            charts = enrichment.get("charts") or []
            mmds = enrichment.get("chart_mermaid") or []
            is_chart_struck = root_struck or any(isinstance(ch, dict) and ch.get("struck_through") for ch in charts)
            rendered_mmds = [f"```mermaid\n{m}\n```" for m in mmds if m]
            if not is_chart_struck and rendered_mmds and len(rendered_mmds) == len(charts):
                parts.extend(rendered_mmds)
            elif img_path:
                parts.append(f"![{caption}]({img_path})")
            if preview_caption and parts:
                parts.append(f"*{preview_caption}*")
            return "\n\n".join(parts)

        if itype == "diagram_json":
            mmds = _get_diagram_mermaids(enrichment)
            if mmds:
                parts.extend(f"```mermaid\n{m}\n```" for m in mmds)
            elif img_path:
                parts.append(f"![{caption}]({img_path})")
            for diag in _get_diagrams_json(enrichment):
                diag_struck = root_struck or bool(diag.get("struck_through"))
                if diag.get("legend"):
                    leg_str = "; ".join(str(x) for x in diag["legend"])
                    parts.append("**Legend:** " + (_strike_md_line(leg_str) if diag_struck else leg_str))
                if diag.get("notes"):
                    note_str = "; ".join(str(x) for x in diag["notes"])
                    parts.append("**Notes:** " + (_strike_md_line(note_str) if diag_struck else note_str))
            if preview_caption and parts:
                parts.append(f"*{preview_caption}*")
            return "\n\n".join(parts)

        if itype == "diagram_xml":
            xmls = _get_diagrams_xml(enrichment)
            if xmls:
                parts.extend(f"```mxgraph\n{x}\n```" for x in xmls)
            elif img_path:
                parts.append(f"![{caption}]({img_path})")
            if preview_caption and parts:
                parts.append(f"*{preview_caption}*")
            return "\n\n".join(parts)

        # picture & composite
        if img_path:
            parts.append(f"![{caption}]({img_path})")
        if preview_caption and parts:
            parts.append(f"*{preview_caption}*")
        return "\n\n".join(parts)

    return ""
