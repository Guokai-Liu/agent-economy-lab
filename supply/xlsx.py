"""Tiny, dependency-free .xlsx reader/writer used by the V2 workbench.

The provided environment has no openpyxl/xlsxwriter.  These helpers write real
Office Open XML workbooks (zip + XML worksheets) and read the same simple layout
back: inline/shared strings, numbers, booleans and formulas (cached value or
formula text).  They intentionally cover the workbook templates we generate,
not every Excel feature.
"""

from __future__ import annotations

import io
import posixpath
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"

_BAD_SHEET = re.compile(r"[\[\]:*?/\\]")
_CELL_REF = re.compile(r"([A-Za-z]+)(\d+)")


@dataclass(frozen=True)
class XlsxFormula:
    """A formula cell. ``cached`` is optional — Excel recalculates on open."""

    formula: str
    cached: int | float | str | None = None


def _col_letter(index: int) -> str:
    """0 -> A, 25 -> Z, 26 -> AA."""
    out = ""
    n = index + 1
    while n:
        n, rem = divmod(n - 1, 26)
        out = chr(65 + rem) + out
    return out


def _safe_sheet_name(name: str, used: set[str]) -> str:
    base = _BAD_SHEET.sub("_", name).strip("' ")[:31] or "Sheet"
    out = base
    i = 2
    while out in used:
        suffix = f"_{i}"
        out = base[: 31 - len(suffix)] + suffix
        i += 1
    used.add(out)
    return out


def _cell_xml(ref: str, value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, XlsxFormula):
        formula = xml_escape(str(value.formula).lstrip("="))
        if value.cached is None:
            return f'<c r="{ref}"><f>{formula}</f></c>'
        if isinstance(value.cached, (int, float)) and not isinstance(value.cached, bool):
            return f'<c r="{ref}"><f>{formula}</f><v>{value.cached}</v></c>'
        text = xml_escape(str(value.cached))
        return f'<c r="{ref}" t="str"><f>{formula}</f><v>{text}</v></c>'
    if isinstance(value, bool):
        return f'<c r="{ref}" t="b"><v>{1 if value else 0}</v></c>'
    if isinstance(value, (int, float)):
        return f'<c r="{ref}"><v>{value}</v></c>'
    text = xml_escape(str(value))
    return f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>'


def _sheet_xml(rows: Sequence[Sequence[Any]]) -> str:
    out = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        f'<worksheet xmlns="{NS_MAIN}"><sheetData>',
    ]
    for r_i, row in enumerate(rows, start=1):
        cells = []
        for c_i, value in enumerate(row):
            ref = f"{_col_letter(c_i)}{r_i}"
            cell = _cell_xml(ref, value)
            if cell:
                cells.append(cell)
        out.append(f'<row r="{r_i}">' + "".join(cells) + "</row>")
    out.append("</sheetData></worksheet>")
    return "".join(out)


def _zip_add(zf: zipfile.ZipFile, name: str, data: str | bytes) -> None:
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = 0o644 << 16
    zf.writestr(info, data.encode("utf-8") if isinstance(data, str) else data)


def _attr(text: str) -> str:
    return xml_escape(str(text), {'"': "&quot;"})


def write_xlsx_bytes(sheets: Mapping[str, Sequence[Sequence[Any]]]) -> bytes:
    """Write ordered sheets to a real .xlsx byte string."""
    if not sheets:
        raise ValueError("at least one sheet is required")
    names: list[str] = []
    used: set[str] = set()
    for raw in sheets:
        names.append(_safe_sheet_name(str(raw), used))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        overrides = "".join(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            for i in range(1, len(names) + 1)
        )
        _zip_add(
            zf,
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            f"{overrides}</Types>",
        )
        _zip_add(
            zf,
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{NS_PKG_REL}">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/></Relationships>',
        )
        sheet_tags = "".join(
            f'<sheet name="{_attr(name)}" sheetId="{i}" r:id="rId{i}"/>'
            for i, name in enumerate(names, start=1)
        )
        _zip_add(
            zf,
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<workbook xmlns="{NS_MAIN}" xmlns:r="{NS_REL}">'
            f"<sheets>{sheet_tags}</sheets>"
            '<calcPr calcId="0" fullCalcOnLoad="1"/></workbook>',
        )
        rels = "".join(
            f'<Relationship Id="rId{i}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, len(names) + 1)
        )
        _zip_add(
            zf,
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="{NS_PKG_REL}">{rels}</Relationships>',
        )
        for i, raw_name in enumerate(sheets, start=1):
            _zip_add(zf, f"xl/worksheets/sheet{i}.xml", _sheet_xml(sheets[raw_name]))
    return buf.getvalue()


def write_xlsx(path: str | Path, sheets: Mapping[str, Sequence[Sequence[Any]]]) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(write_xlsx_bytes(sheets))
    return p


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _shared_strings(zf: zipfile.ZipFile) -> list[str]:
    try:
        root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    except KeyError:
        return []
    out = []
    for si in root:
        if _local(si.tag) != "si":
            continue
        parts = [node.text or "" for node in si.iter() if _local(node.tag) == "t"]
        out.append("".join(parts))
    return out


def _workbook_sheets(zf: zipfile.ZipFile) -> list[tuple[str, str]]:
    wb = ET.fromstring(zf.read("xl/workbook.xml"))
    rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
    targets: dict[str, str] = {}
    for rel in rels:
        if _local(rel.tag) == "Relationship":
            targets[rel.attrib.get("Id", "")] = rel.attrib.get("Target", "")
    out: list[tuple[str, str]] = []
    for node in wb.iter():
        if _local(node.tag) != "sheet":
            continue
        rid = next((v for k, v in node.attrib.items() if k.endswith("}id") or k == "id"), "")
        target = targets.get(rid, "")
        if target.startswith("/"):
            path = target.lstrip("/")
        else:
            path = posixpath.normpath(posixpath.join("xl", target))
        out.append((node.attrib.get("name", "Sheet"), path))
    return out


def _parse_cell(cell: ET.Element, shared: list[str]) -> Any:
    ctype = cell.attrib.get("t", "")
    value_node = next((n for n in cell if _local(n.tag) == "v"), None)
    formula_node = next((n for n in cell if _local(n.tag) == "f"), None)
    if ctype == "inlineStr":
        return "".join(n.text or "" for n in cell.iter() if _local(n.tag) == "t")
    if ctype == "s":
        try:
            return shared[int(value_node.text or "")] if value_node is not None else ""
        except (ValueError, IndexError):
            return ""
    raw = value_node.text if value_node is not None else None
    if ctype == "b" and raw is not None:
        return raw in ("1", "true", "TRUE")
    if formula_node is not None and raw is None:
        return "=" + (formula_node.text or "")
    if raw is None:
        return None
    if ctype in ("str", "e"):
        return raw
    try:
        num = float(raw)
    except ValueError:
        return raw
    return int(num) if num.is_integer() else num


def read_xlsx_bytes(data: bytes) -> dict[str, list[list[Any]]]:
    """Read visible cell values; formulas without cache are returned as '=…'."""
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        shared = _shared_strings(zf)
        out: dict[str, list[list[Any]]] = {}
        for name, path in _workbook_sheets(zf):
            root = ET.fromstring(zf.read(path))
            rows: list[list[Any]] = []
            for row_node in (n for n in root.iter() if _local(n.tag) == "row"):
                row: list[Any] = []
                for cell in (n for n in row_node if _local(n.tag) == "c"):
                    ref = cell.attrib.get("r", "A1")
                    match = _CELL_REF.match(ref)
                    if match:
                        letters = match.group(1).upper()
                        col = 0
                        for ch in letters:
                            col = col * 26 + (ord(ch) - 64)
                        col -= 1
                    else:
                        col = len(row)
                    while len(row) <= col:
                        row.append(None)
                    row[col] = _parse_cell(cell, shared)
                rows.append(row)
            out[name] = rows
        return out


def read_xlsx(path: str | Path) -> dict[str, list[list[Any]]]:
    return read_xlsx_bytes(Path(path).read_bytes())
