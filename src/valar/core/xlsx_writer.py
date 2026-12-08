"""Core Function 1b: Pure-stdlib deterministic OOXML .xlsx writer with formula neutralization."""

from __future__ import annotations

import hashlib
import io
import os
import re
import tempfile
import zipfile
from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from .guards import assert_no_floats, assert_no_phi_or_samd

_NS_CONTENT_TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
_NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
_NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NS_DOC_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

_REL_TYPE_OFFICE_DOC = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"
)
_REL_TYPE_WORKSHEET = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"
)
_REL_TYPE_STYLES = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles"
)

_XML_ILLEGAL_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_SHEET_NAME_FORBIDDEN_RE = re.compile(r"[:\\/?*\[\]]")

_FORMULA_LEADING_WHITESPACE = ("\t", "\r", "\n")
_FORMULA_TRIGGER_PREFIXES = ("=", "+", "-", "@")

_XLSX_MAX_COLS = 16384
_XLSX_MAX_SHEET_NAME_LEN = 31
_XLSX_MAX_DECIMAL_EXP = 100
_XLSX_MAX_INT_BIT_LENGTH = 400
_FIXED_ZIP_DATE_TIME = (2026, 1, 1, 0, 0, 0)

_MINIMAL_STYLES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    f'<styleSheet xmlns="{_NS_MAIN}">'
    '<fonts count="1"><font><sz val="11"/><name val="Calibri"/></font></fonts>'
    '<fills count="2">'
    '<fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill>'
    "</fills>"
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>'
    "</styleSheet>"
)


def _xml_escape_text(text: str) -> str:
    return escape(text).replace("\r", "&#xD;")


def _xml_escape_attr(text: str) -> str:
    return escape(text, {'"': "&quot;", "'": "&apos;"})


def _index_to_col_letters(index: int) -> str:
    if index < 0 or index >= _XLSX_MAX_COLS:
        raise ValueError("XLSX column index exceeds Excel maximum (XFD)")
    letters: list[str] = []
    n = index + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


def sanitize_spreadsheet_cell(text: str) -> str:
    """Reject illegal XML 1.0 control characters fail-closed and neutralize formula prefixes."""
    if not isinstance(text, str):
        raise TypeError("Spreadsheet cell text must be a string")
    if _XML_ILLEGAL_CTRL_RE.search(text):
        raise ValueError("Illegal XML control character in spreadsheet cell")
    if text.startswith(_FORMULA_LEADING_WHITESPACE) or text.lstrip().startswith(
        _FORMULA_TRIGGER_PREFIXES
    ):
        return f"'{text}"
    return text


def _build_content_types_xml(sheet_count: int) -> bytes:
    sheet_overrides = "".join(
        f'<Override PartName="/xl/worksheets/sheet{idx}.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        for idx in range(1, sheet_count + 1)
    )
    xml_str = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Types xmlns="{_NS_CONTENT_TYPES}">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        f"{sheet_overrides}"
        "</Types>"
    )
    return xml_str.encode("utf-8")


def _build_root_rels_xml() -> bytes:
    xml_str = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_NS_PKG_REL}">'
        f'<Relationship Id="rId1" Type="{_REL_TYPE_OFFICE_DOC}" Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    return xml_str.encode("utf-8")


def _build_workbook_xml(sheet_names: Sequence[str]) -> bytes:
    sheets_xml = "".join(
        f'<sheet name="{_xml_escape_attr(name)}" sheetId="{idx}" r:id="rId{idx}"/>'
        for idx, name in enumerate(sheet_names, start=1)
    )
    xml_str = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<workbook xmlns="{_NS_MAIN}" xmlns:r="{_NS_DOC_REL}">'
        f"<sheets>{sheets_xml}</sheets>"
        "</workbook>"
    )
    return xml_str.encode("utf-8")


def _build_workbook_rels_xml(sheet_count: int) -> bytes:
    sheet_rels = "".join(
        f'<Relationship Id="rId{idx}" Type="{_REL_TYPE_WORKSHEET}" '
        f'Target="worksheets/sheet{idx}.xml"/>'
        for idx in range(1, sheet_count + 1)
    )
    styles_rid = sheet_count + 1
    xml_str = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_NS_PKG_REL}">'
        f"{sheet_rels}"
        f'<Relationship Id="rId{styles_rid}" Type="{_REL_TYPE_STYLES}" Target="styles.xml"/>'
        "</Relationships>"
    )
    return xml_str.encode("utf-8")


def _build_worksheet_xml(
    sanitized_headers: Sequence[str],
    prepared_rows: Sequence[Sequence[tuple[str, str]]],
) -> bytes:
    col_letters = [_index_to_col_letters(idx) for idx in range(len(sanitized_headers))]
    parts: list[str] = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>',
        '<row r="1">',
    ]
    for col_ref, header in zip(col_letters, sanitized_headers, strict=True):
        parts.append(
            f'<c r="{col_ref}1" t="inlineStr"><is>'
            f'<t xml:space="preserve">{_xml_escape_text(header)}</t>'
            "</is></c>"
        )
    parts.append("</row>")

    for row_num, cells in enumerate(prepared_rows, start=2):
        parts.append(f'<row r="{row_num}">')
        for col_ref, (cell_kind, cell_val) in zip(col_letters, cells, strict=True):
            if cell_kind == "empty":
                continue
            if cell_kind == "b":
                parts.append(f'<c r="{col_ref}{row_num}" t="b"><v>{cell_val}</v></c>')
            elif cell_kind == "n":
                parts.append(f'<c r="{col_ref}{row_num}" t="n"><v>{cell_val}</v></c>')
            else:
                parts.append(
                    f'<c r="{col_ref}{row_num}" t="inlineStr"><is>'
                    f'<t xml:space="preserve">{_xml_escape_text(cell_val)}</t>'
                    "</is></c>"
                )
        parts.append("</row>")

    parts.append("</sheetData></worksheet>")
    return "".join(parts).encode("utf-8")


def _write_zip_member(zf: zipfile.ZipFile, arcname: str, payload: bytes) -> None:
    zinfo = zipfile.ZipInfo(filename=arcname, date_time=_FIXED_ZIP_DATE_TIME)
    zinfo.compress_type = zipfile.ZIP_DEFLATED
    zinfo.create_system = 3
    zinfo.external_attr = 0o644 << 16
    zf.writestr(zinfo, payload)


def write_xlsx_safe(
    xlsx_path: Path,
    sheets: Mapping[str, tuple[Sequence[str], Sequence[Sequence[Any]]]],
) -> dict[str, Any]:
    """Validate everything in memory, build a deterministic OOXML .xlsx, and write atomically."""
    out_path = Path(xlsx_path)
    if out_path.suffix.casefold() != ".xlsx":
        raise ValueError("Output workbook path must end with .xlsx")

    assert_no_floats(sheets)

    if not isinstance(sheets, Mapping) or not sheets:
        raise ValueError("XLSX workbook must contain at least one sheet")

    sheet_names: list[str] = []
    for name in sheets:
        if not isinstance(name, str):
            raise ValueError("XLSX sheet names must be strings")
        sheet_names.append(name)

    assert_no_phi_or_samd(sheet_names, as_keys=True)

    seen_names_ci: set[str] = set()
    for name in sheet_names:
        if not name or not name.strip():
            raise ValueError("XLSX sheet name must be non-empty")
        if len(name) > _XLSX_MAX_SHEET_NAME_LEN:
            raise ValueError("XLSX sheet name exceeds 31-character Excel limit")
        if _XML_ILLEGAL_CTRL_RE.search(name) or any(
            ch in name for ch in _FORMULA_LEADING_WHITESPACE
        ):
            raise ValueError("Illegal XML control character in spreadsheet cell")
        if _SHEET_NAME_FORBIDDEN_RE.search(name) or name.startswith("'") or name.endswith("'"):
            raise ValueError("XLSX sheet name contains forbidden Excel characters")
        folded = name.casefold()
        if folded in seen_names_ci:
            raise ValueError("Duplicate XLSX sheet name (case-insensitive)")
        seen_names_ci.add(folded)

    prepared_sheets: list[tuple[str, list[str], list[list[tuple[str, str]]]]] = []
    rows_by_sheet: dict[str, int] = {}

    for sheet_name, table_spec in sheets.items():
        if (
            not isinstance(table_spec, Sequence)
            or isinstance(table_spec, (str, bytes))
            or len(table_spec) != 2
        ):
            raise ValueError("Each XLSX sheet entry must be a (headers, rows) pair")

        raw_headers, raw_rows = table_spec
        if not isinstance(raw_headers, Sequence) or isinstance(raw_headers, (str, bytes)):
            raise ValueError("XLSX headers must be a sequence")
        if not isinstance(raw_rows, Sequence) or isinstance(raw_rows, (str, bytes)):
            raise ValueError("XLSX rows must be a sequence")

        header_count = len(raw_headers)
        if header_count < 1 or header_count > _XLSX_MAX_COLS:
            raise ValueError("XLSX headers count must be between 1 and 16384")

        raw_header_list: list[str] = []
        for hdr in raw_headers:
            if not isinstance(hdr, str) or not hdr.strip():
                raise ValueError("XLSX headers must be non-empty strings")
            raw_header_list.append(hdr)

        assert_no_phi_or_samd(raw_header_list, as_keys=True)
        if len({h.strip().casefold() for h in raw_header_list}) != header_count:
            raise ValueError("Duplicate XLSX header")

        sanitized_headers = [sanitize_spreadsheet_cell(h) for h in raw_header_list]
        if len({h.strip().casefold() for h in sanitized_headers}) != header_count:
            raise ValueError("Duplicate XLSX header after sanitization")
        assert_no_phi_or_samd(sanitized_headers, as_keys=True)

        prepared_rows: list[list[tuple[str, str]]] = []
        for row in raw_rows:
            if not isinstance(row, Sequence) or isinstance(row, (str, bytes)):
                raise ValueError("XLSX row must be a sequence")
            if len(row) != header_count:
                raise ValueError("XLSX row length does not match headers")

            row_values = list(row)
            assert_no_phi_or_samd(row_values)

            prepared_cells: list[tuple[str, str]] = []
            sanitized_row_values: list[Any] = []
            for val in row_values:
                if val is None:
                    prepared_cells.append(("empty", ""))
                    sanitized_row_values.append(None)
                elif isinstance(val, bool):
                    prepared_cells.append(("b", "1" if val else "0"))
                    sanitized_row_values.append(val)
                elif isinstance(val, int):
                    if (
                        val.bit_length() > _XLSX_MAX_INT_BIT_LENGTH
                        or abs(Decimal(val).adjusted()) > _XLSX_MAX_DECIMAL_EXP
                    ):
                        raise ValueError("Integer cell magnitude out of safe bounds for XLSX")
                    prepared_cells.append(("n", str(val)))
                    sanitized_row_values.append(val)
                elif isinstance(val, Decimal):
                    if not val.is_finite():
                        raise ValueError("Non-finite Decimal value forbidden in XLSX")
                    if abs(val.adjusted()) > _XLSX_MAX_DECIMAL_EXP:
                        raise ValueError("Decimal cell magnitude out of safe bounds for XLSX")
                    prepared_cells.append(("n", format(val, "f")))
                    sanitized_row_values.append(val)
                elif isinstance(val, str):
                    assert_no_phi_or_samd(val)
                    safe_text = sanitize_spreadsheet_cell(val)
                    assert_no_phi_or_samd(safe_text)
                    prepared_cells.append(("inlineStr", safe_text))
                    sanitized_row_values.append(safe_text)
                else:
                    raise ValueError(f"Unsupported XLSX cell type: {type(val).__name__}")

            assert_no_phi_or_samd(sanitized_row_values)
            prepared_rows.append(prepared_cells)

        prepared_sheets.append((sheet_name, sanitized_headers, prepared_rows))
        rows_by_sheet[sheet_name] = len(prepared_rows)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        _write_zip_member(zf, "[Content_Types].xml", _build_content_types_xml(len(prepared_sheets)))
        _write_zip_member(zf, "_rels/.rels", _build_root_rels_xml())
        _write_zip_member(zf, "xl/workbook.xml", _build_workbook_xml(sheet_names))
        _write_zip_member(
            zf,
            "xl/_rels/workbook.xml.rels",
            _build_workbook_rels_xml(len(prepared_sheets)),
        )
        _write_zip_member(zf, "xl/styles.xml", _MINIMAL_STYLES_XML.encode("utf-8"))
        for idx, (_, sanitized_headers, prepared_rows) in enumerate(prepared_sheets, start=1):
            _write_zip_member(
                zf,
                f"xl/worksheets/sheet{idx}.xml",
                _build_worksheet_xml(sanitized_headers, prepared_rows),
            )

    zip_bytes = buf.getvalue()
    sha256_hex = hashlib.sha256(zip_bytes).hexdigest()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=out_path.parent,
            prefix=f".{out_path.stem}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_fh:
            tmp_path = Path(tmp_fh.name)
            tmp_fh.write(zip_bytes)
            tmp_fh.flush()
        os.replace(tmp_path, out_path)
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise

    return {
        "schema": "valar-xlsx-artifact/1",
        "path": out_path.name,
        "sheets_count": len(prepared_sheets),
        "rows_by_sheet": rows_by_sheet,
        "sha256": sha256_hex,
    }
