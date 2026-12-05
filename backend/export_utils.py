"""
Compact, maximally compressed OpenXML (.xlsx) generator for Finance A/R exports.

Produces standard .xlsx packages using:
- Level-9 DEFLATE compression across all ZIP entries
- Hybrid sharedStrings (only strings appearing >= 2 times; unique strings inline)
- Minimal stylesheet and omission of bloated themes/metadata
- Optional omission of redundant cell coordinate attributes (include_cell_refs=False)
"""
from __future__ import annotations

import datetime
import io
import math
import re
import zipfile
from collections import Counter
from decimal import Decimal
from typing import Any
from xml.sax.saxutils import escape

import numpy as np
import pandas as pd

_INVALID_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_INVALID_SHEET_CHARS_RE = re.compile(r"[\[\]*?/\\:]")
_FIXED_ZIP_TIME = (2020, 1, 1, 0, 0, 0)

_MINIMAL_STYLES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
    '<fills count="2"><fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill></fills>'
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>'
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
    '</styleSheet>'
)

_ROOT_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="xl/workbook.xml"/>'
    '</Relationships>'
)


def _sanitize_sheet_name(sheet_name: str) -> str:
    cleaned = _INVALID_SHEET_CHARS_RE.sub("", str(sheet_name or "")).strip()[:31]
    return cleaned or "Sheet1"


def _xml_text(value: str) -> str:
    return escape(_INVALID_XML_CHARS_RE.sub("", value))


def _text_tag(escaped_text: str, raw_text: str) -> str:
    needs_preserve = bool(
        raw_text
        and (
            raw_text[0].isspace()
            or raw_text[-1].isspace()
            or "\n" in raw_text
            or "\r" in raw_text
            or "\t" in raw_text
        )
    )
    if needs_preserve:
        return f'<t xml:space="preserve">{escaped_text}</t>'
    return f"<t>{escaped_text}</t>"


def _col_letter(col_idx_1_based: int) -> str:
    n = col_idx_1_based
    chars: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(65 + rem))
    return "".join(reversed(chars))


def _normalize_cell(val: Any) -> tuple[str, Any]:
    """
    Classify a single DataFrame value into ('empty' | 'bool' | 'num' | 'str', normalized_value).
    """
    if val is None:
        return ("empty", None)

    if isinstance(val, (bool, np.bool_)):
        return ("bool", bool(val))

    if isinstance(val, (int, np.integer)):
        return ("num", str(int(val)))

    if isinstance(val, Decimal):
        if val.is_nan() or val.is_infinite():
            return ("empty", None)
        if val == val.to_integral_value():
            return ("num", str(int(val)))
        return ("num", str(val))

    if isinstance(val, (float, np.floating)):
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return ("empty", None)
        if f.is_integer():
            return ("num", str(int(f)))
        return ("num", repr(f))

    if isinstance(val, pd.Timestamp):
        if pd.isna(val):
            return ("empty", None)
        return ("str", val.isoformat())

    if isinstance(val, (datetime.datetime, datetime.date)):
        return ("str", val.isoformat())

    try:
        if pd.isna(val):
            return ("empty", None)
    except (TypeError, ValueError):
        pass

    cleaned = _INVALID_XML_CHARS_RE.sub("", str(val))
    return ("str", cleaned)


def _write_zip_text(zf: zipfile.ZipFile, arcname: str, text: str) -> None:
    info = zipfile.ZipInfo(filename=arcname, date_time=_FIXED_ZIP_TIME)
    info.compress_type = zipfile.ZIP_DEFLATED
    zf.writestr(info, text.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)


def dataframe_to_compressed_excel(
    df: pd.DataFrame,
    sheet_name: str = "Sheet1",
    include_cell_refs: bool = False,
) -> bytes:
    """
    Serialize a pandas DataFrame into a maximally compressed valid .xlsx byte payload.

    Args:
        df: Source DataFrame.
        sheet_name: Worksheet tab name (sanitized to Excel rules).
        include_cell_refs: When False (default), omits repetitive r="A1" cell/row refs
            for maximum compression while remaining 100% compatible with Excel & pandas.
            Set True for strict consumers such as Microsoft Dynamics 365 Data Management.
    """
    safe_sheet = _sanitize_sheet_name(sheet_name)
    headers = [_INVALID_XML_CHARS_RE.sub("", str(c)) for c in df.columns]

    normalized_rows: list[list[tuple[str, Any]]] = []
    str_counts: Counter[str] = Counter()

    for h in headers:
        str_counts[h] += 1

    for row in df.itertuples(index=False, name=None):
        norm_row: list[tuple[str, Any]] = []
        for val in row:
            kind, norm_val = _normalize_cell(val)
            norm_row.append((kind, norm_val))
            if kind == "str":
                str_counts[norm_val] += 1
        normalized_rows.append(norm_row)

    shared_index: dict[str, int] = {}
    shared_list: list[str] = []

    def get_shared_idx(s: str) -> int:
        idx = shared_index.get(s)
        if idx is None:
            idx = len(shared_list)
            shared_index[s] = idx
            shared_list.append(s)
        return idx

    cols = [_col_letter(i + 1) for i in range(len(headers))]

    def encode_string_cell(text_val: str, r_attr: str) -> str:
        if str_counts[text_val] >= 2:
            return f'<c{r_attr} t="s"><v>{get_shared_idx(text_val)}</v></c>'
        return f'<c{r_attr} t="inlineStr"><is>{_text_tag(_xml_text(text_val), text_val)}</is></c>'

    rows_xml: list[str] = []

    # Header row (row 1)
    header_cells: list[str] = []
    for j, h in enumerate(headers):
        r_attr = f' r="{cols[j]}1"' if include_cell_refs else ""
        header_cells.append(encode_string_cell(h, r_attr))
    rows_xml.append(
        ('<row r="1">' if include_cell_refs else "<row>") + "".join(header_cells) + "</row>"
    )

    # Data rows (starting at row 2)
    for row_idx_1, norm_row in enumerate(normalized_rows, start=2):
        # Find last non-empty column to trim trailing empties safely
        last_non_empty = -1
        for j, (kind, _) in enumerate(norm_row):
            if kind != "empty":
                last_non_empty = j

        cells_xml: list[str] = []
        for j in range(last_non_empty + 1):
            kind, norm_val = norm_row[j]
            if kind == "empty":
                if not include_cell_refs:
                    cells_xml.append("<c/>")
                continue

            r_attr = f' r="{cols[j]}{row_idx_1}"' if include_cell_refs else ""
            if kind == "bool":
                cells_xml.append(f'<c{r_attr} t="b"><v>{1 if norm_val else 0}</v></c>')
            elif kind == "num":
                cells_xml.append(f"<c{r_attr}><v>{norm_val}</v></c>")
            else:
                cells_xml.append(encode_string_cell(norm_val, r_attr))

        row_open = f'<row r="{row_idx_1}">' if include_cell_refs else "<row>"
        rows_xml.append(row_open + "".join(cells_xml) + "</row>")

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>" + "".join(rows_xml) + "</sheetData>"
        "</worksheet>"
    )

    has_sst = len(shared_list) > 0
    if has_sst:
        sst_items = "".join(f"<si>{_text_tag(_xml_text(s), s)}</si>" for s in shared_list)
        sst_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            f'count="{len(shared_list)}" uniqueCount="{len(shared_list)}">'
            f"{sst_items}</sst>"
        )
        ct_sst = (
            '<Override PartName="/xl/sharedStrings.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        )
        rel_sst = (
            '<Relationship Id="rId3" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" '
            'Target="sharedStrings.xml"/>'
        )
    else:
        sst_xml = ""
        ct_sst = ""
        rel_sst = ""

    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        f"{ct_sst}</Types>"
    )

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets><sheet name="{escape(safe_sheet)}" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )

    wb_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
        f"{rel_sst}</Relationships>"
    )

    out = io.BytesIO()
    with zipfile.ZipFile(out, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        _write_zip_text(zf, "[Content_Types].xml", content_types_xml)
        _write_zip_text(zf, "_rels/.rels", _ROOT_RELS_XML)
        _write_zip_text(zf, "xl/workbook.xml", workbook_xml)
        _write_zip_text(zf, "xl/_rels/workbook.xml.rels", wb_rels_xml)
        _write_zip_text(zf, "xl/styles.xml", _MINIMAL_STYLES_XML)
        if has_sst:
            _write_zip_text(zf, "xl/sharedStrings.xml", sst_xml)
        _write_zip_text(zf, "xl/worksheets/sheet1.xml", sheet_xml)

    return out.getvalue()
