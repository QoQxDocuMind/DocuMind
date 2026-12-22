"""XLSX Legacy Form Controls (Dropdown, Checkbox, Spin, VML) & Embedded Visio (`.vsdx`) extraction."""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

from backend.parsing.post_processing.annotate.xlsx.location import format_a1_range, parse_a1_range

_SS_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _resolve_rel_path(base_dir: str, target: str) -> str:
    t = target.lstrip("/")
    if t.startswith("../"):
        parts = base_dir.rstrip("/").split("/")
        while t.startswith("../") and parts:
            parts.pop()
            t = t[3:]
        return "/".join(parts + [t]) if parts else t
    if t.startswith("xl/"):
        return t
    return f"{base_dir.rstrip('/')}/{t}"


def _ranges_overlap(a: str, b: str) -> bool:
    ba = parse_a1_range(a)
    bb = parse_a1_range(b)
    if ba is None or bb is None:
        return False
    return not (ba[2] < bb[0] or bb[2] < ba[0] or ba[3] < bb[1] or bb[3] < ba[1])


def _parse_vml_anchor(anchor_text: str) -> str | None:
    """Convert VML `<x:Anchor>c1,dx1,r1,dy1,c2,dx2,r2,dy2</x:Anchor>` (0-based) to A1 range."""
    nums = [int(p.strip()) for p in anchor_text.split(",") if p.strip().lstrip("-").isdigit()]
    if len(nums) < 8:
        return None
    c1, r1, c2, r2 = nums[0] + 1, nums[2] + 1, nums[4] + 1, nums[6] + 1
    if c1 < 1 or r1 < 1 or c2 < 1 or r2 < 1:
        return None
    return format_a1_range(min(c1, c2), min(r1, r2), max(c1, c2), max(r1, r2))


def _parse_embedded_vsdx(vsdx_bytes: bytes, embedding_path: str) -> dict[str, Any] | None:
    """Extract pages, labeled shapes, and connector edges from an embedded Visio `.vsdx` ZIP."""
    try:
        with zipfile.ZipFile(io.BytesIO(vsdx_bytes), "r") as vz:
            vnames = set(vz.namelist())
            page_files = sorted(
                n for n in vnames if n.startswith("visio/pages/") and n.endswith(".xml") and not n.endswith("pages.xml")
            )
            if not page_files:
                return None

            pages_out: list[dict[str, Any]] = []
            for pf in page_files:
                try:
                    proot = ET.fromstring(vz.read(pf))
                except Exception:
                    continue
                shapes: list[dict[str, str]] = []
                for el in proot.iter():
                    if el.tag.split("}")[-1] == "Shape":
                        sid = el.attrib.get("ID") or ""
                        txt = ""
                        for ch in el:
                            if ch.tag.split("}")[-1] == "Text":
                                txt = "".join(ch.itertext()).strip()
                                break
                        if sid and txt:
                            shapes.append({"id": sid, "text": txt})

                connections: list[dict[str, str]] = []
                for el in proot.iter():
                    if el.tag.split("}")[-1] == "Connect":
                        connections.append(
                            {
                                "from_shape": el.attrib.get("FromSheet") or "",
                                "from_cell": el.attrib.get("FromCell") or "",
                                "to_shape": el.attrib.get("ToSheet") or "",
                                "to_cell": el.attrib.get("ToCell") or "",
                            }
                        )
                if shapes or connections:
                    pages_out.append({"part": pf, "shapes": shapes, "connections": connections})

            if not pages_out:
                return None
            return {"embedding": embedding_path, "pages": pages_out}
    except Exception:
        return None


def extract_xlsx_controls_and_visio(zin: zipfile.ZipFile) -> dict[str, Any]:
    """Extract legacy form controls (Dropdown/Checkbox/Spin/VML) and embedded `.vsdx` Visio diagrams."""
    names = set(zin.namelist())
    if "xl/workbook.xml" not in names or "xl/_rels/workbook.xml.rels" not in names:
        return {"controls_by_sheet": {}, "embedded_visio": []}

    rels_root = ET.fromstring(zin.read("xl/_rels/workbook.xml.rels"))
    rid_to_path: dict[str, str] = {}
    for rel in rels_root.findall(f"{{{_PKG_REL_NS}}}Relationship"):
        rid = rel.attrib.get("Id") or ""
        target = (rel.attrib.get("Target") or "").lstrip("/")
        if rid and target:
            rid_to_path[rid] = target if target.startswith("xl/") else f"xl/{target}"

    wb_root = ET.fromstring(zin.read("xl/workbook.xml"))
    controls_by_sheet: dict[str, list[dict[str, Any]]] = {}
    embedded_visio: list[dict[str, Any]] = []
    seen_visio: set[str] = set()

    for sh in wb_root.findall(f".//{{{_SS_NS}}}sheet"):
        sname = sh.attrib.get("name") or ""
        rid = sh.attrib.get(f"{{{_REL_NS}}}id") or ""
        ws_path = rid_to_path.get(rid, "")
        if not sname or ws_path not in names:
            continue

        try:
            ws_root = ET.fromstring(zin.read(ws_path))
        except Exception:
            continue

        sheet_file = ws_path.rsplit("/", 1)[-1]
        rels_path = f"xl/worksheets/_rels/{sheet_file}.rels"
        ws_rels: dict[str, tuple[str, str]] = {}
        if rels_path in names:
            try:
                rroot = ET.fromstring(zin.read(rels_path))
                for rel in rroot.findall(f"{{{_PKG_REL_NS}}}Relationship"):
                    ws_rels[rel.attrib.get("Id") or ""] = (
                        (rel.attrib.get("Type") or "").lower(),
                        (rel.attrib.get("Target") or "").strip(),
                    )
            except Exception:
                pass

        # 1. Embedded Visio `.vsdx` packages linked from this sheet
        for _, (_, target) in ws_rels.items():
            if target.lower().endswith(".vsdx"):
                epath = _resolve_rel_path("xl/worksheets", target)
                if epath in names and epath not in seen_visio:
                    seen_visio.add(epath)
                    parsed_v = _parse_embedded_vsdx(zin.read(epath), epath)
                    if parsed_v is not None:
                        parsed_v["sheet"] = sname
                        embedded_visio.append(parsed_v)

        # 2. Modern `<controls><control .../>` + ctrlProp XML
        ctrl_by_shape_id: dict[str, dict[str, Any]] = {}
        controls_el = ws_root.find(f"{{{_SS_NS}}}controls")
        if controls_el is not None:
            for c_el in controls_el.findall(f"{{{_SS_NS}}}control"):
                shape_id = c_el.attrib.get("shapeId") or ""
                c_rid = c_el.attrib.get(f"{{{_REL_NS}}}id") or ""
                rec: dict[str, Any] = {
                    "sheet": sname,
                    "name": c_el.attrib.get("name") or "",
                    "shape_id": shape_id,
                }
                if c_rid in ws_rels:
                    cpath = _resolve_rel_path("xl/worksheets", ws_rels[c_rid][1])
                    if cpath in names:
                        try:
                            cp_root = ET.fromstring(zin.read(cpath))
                            rec["object_type"] = cp_root.attrib.get("objectType") or ""
                            if cp_root.attrib.get("fmlaLink"):
                                rec["linked_cell"] = cp_root.attrib["fmlaLink"]
                            if cp_root.attrib.get("fmlaRange"):
                                rec["input_range"] = cp_root.attrib["fmlaRange"]
                            if cp_root.attrib.get("sel") is not None:
                                rec["selected_index"] = cp_root.attrib["sel"]
                            if cp_root.attrib.get("checked") is not None:
                                rec["checked"] = cp_root.attrib["checked"]
                            if cp_root.attrib.get("val") is not None:
                                rec["value"] = cp_root.attrib["val"]
                        except Exception:
                            pass
                if shape_id:
                    ctrl_by_shape_id[shape_id] = rec

        # 3. VML Form Controls (`Drop`, `Checkbox`, `Spin`, `Radio`, `List`, `Scroll`, `Button` — skip `Note` & `Pict`)
        sheet_controls: list[dict[str, Any]] = []
        for _, (rtype, target) in ws_rels.items():
            if not rtype.endswith("/relationships/vmldrawing") or not target:
                continue
            vpath = _resolve_rel_path("xl/worksheets", target)
            if vpath not in names:
                continue
            try:
                vroot = ET.fromstring(zin.read(vpath))
            except Exception:
                continue
            for el in vroot.iter():
                if el.tag.split("}")[-1] != "shape":
                    continue
                spid = ""
                for k, v in el.attrib.items():
                    if k.endswith("spid"):
                        spid = v
                        break
                shape_num = spid.rsplit("_s", 1)[-1] if "_s" in spid else ""

                cd = None
                for ch in el:
                    if ch.tag.split("}")[-1] == "ClientData":
                        cd = ch
                        break
                if cd is None:
                    continue
                obj_type = (cd.attrib.get("ObjectType") or "").strip()
                if not obj_type or obj_type.lower() in ("note", "pict"):
                    continue

                rec = dict(ctrl_by_shape_id.pop(shape_num, {"sheet": sname, "shape_id": shape_num}))
                rec.setdefault("object_type", obj_type)

                txt_parts: list[str] = []
                for ch in el:
                    if ch.tag.split("}")[-1] == "textbox":
                        t = " ".join("".join(ch.itertext()).split())
                        if t:
                            txt_parts.append(t)
                if txt_parts:
                    rec["text"] = " ".join(txt_parts)

                for ch in cd:
                    local = ch.tag.split("}")[-1]
                    val = (ch.text or "").strip()
                    if local == "Anchor" and val:
                        addr = _parse_vml_anchor(val)
                        if addr:
                            rec["address"] = addr
                    elif local == "FmlaLink" and val and "linked_cell" not in rec:
                        rec["linked_cell"] = val
                    elif local == "FmlaRange" and val and "input_range" not in rec:
                        rec["input_range"] = val
                    elif local == "Val" and val and "value" not in rec:
                        rec["value"] = val
                    elif local == "Checked" and val and "checked" not in rec:
                        rec["checked"] = val

                sheet_controls.append(rec)

        # Keep any modern controls that had no matching VML shape
        sheet_controls.extend(ctrl_by_shape_id.values())
        if sheet_controls:
            controls_by_sheet[sname] = sheet_controls

    return {
        "controls_by_sheet": controls_by_sheet,
        "embedded_visio": embedded_visio,
    }


def controls_in_range(sheet_controls: list[dict[str, Any]] | None, address: str) -> list[dict[str, Any]]:
    if not sheet_controls or not address:
        return []
    return [c for c in sheet_controls if c.get("address") and _ranges_overlap(c["address"], address)]
