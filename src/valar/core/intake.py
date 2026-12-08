"""Core Function 1: Deterministic Decimal intake, EU/US parsing, and fail-closed CSV/XLSX reading."""

from __future__ import annotations

import csv
import io
import posixpath
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_FLOOR, ROUND_HALF_UP
from pathlib import Path

from .guards import assert_no_phi_or_samd

_EU_THOUS_COMMA_RE = re.compile(r"^-?\d{1,3}(?:\.\d{3})+,\d+$")
_EU_THOUS_INT_RE = re.compile(r"^-?[1-9]\d{0,2}(?:\.\d{3})+$")
_US_THOUS_MULTI_INT_RE = re.compile(r"^-?[1-9]\d{0,2}(?:,\d{3}){2,}$")
_PLAIN_COMMA_RE = re.compile(r"^-?\d+,\d+$")

_COL_SEP_RE = re.compile(r"[\s/-]+")
_CELL_COL_RE = re.compile(r"^([A-Za-z]+)\d+$")
_XML_UNSAFE_DECL_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_FMT_QUOTED_RE = re.compile(r'"[^"]*"')
_FMT_ESCAPED_RE = re.compile(r"\\.")
_FMT_BRACKET_RE = re.compile(r"\[[^\]]*\]")
_FMT_DATE_TOKEN_RE = re.compile(r"[yd]")

_BUILTIN_DATE_NUMFMT_IDS: frozenset[int] = frozenset({*range(14, 23), 45, 46, 47})
_XLSX_MAX_MEMBER_BYTES = 50 * 1024 * 1024
_XLSX_MAX_TOTAL_BYTES = 100 * 1024 * 1024
_XLSX_READ_CHUNK_BYTES = 65536
_XLSX_MAX_DECIMAL_EXP = 100
_XLSX_MAX_COL_INDEX = 16383  # Excel OOXML maximum column XFD (0-based)
_UNSUPPORTED_FORMAT_MSG = (
    "Unsupported or unsafe spreadsheet format: export as UTF-8 .csv or macro-free .xlsx"
)


@dataclass(frozen=True)
class IntakeAccounting:
    raw_rows: int
    valid_rows: int
    quarantined_rows: int

    @property
    def row_delta(self) -> int:
        return abs((self.valid_rows + self.quarantined_rows) - self.raw_rows)


def _strip_diacritics_casefold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def _norm_col_key(name: str) -> str:
    stripped = _strip_diacritics_casefold(name.strip())
    return _COL_SEP_RE.sub("_", stripped)


def detect_delimiter(sample: str) -> str:
    semi = sample.count(";")
    comma = sample.count(",")
    return ";" if semi > 0 and semi >= comma else ","


def quantize_2(val: Decimal) -> str:
    return str(val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def quantize_4(val: Decimal) -> str:
    return str(val.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def parse_decimal_strict(raw: str | None) -> Decimal | None:
    """Parse numeric strings strictly to Decimal (handles EU/US formats; rejects NaN/Inf)."""
    s = (raw or "").strip()
    if not s:
        return None
    if _EU_THOUS_COMMA_RE.fullmatch(s):
        s = s.replace(".", "").replace(",", ".")
    elif _US_THOUS_MULTI_INT_RE.fullmatch(s):
        s = s.replace(",", "")
    elif _PLAIN_COMMA_RE.fullmatch(s):
        s = s.replace(",", ".")
    elif _EU_THOUS_INT_RE.fullmatch(s):
        s = s.replace(".", "")
    elif "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        val = Decimal(s)
    except InvalidOperation:
        return None
    if not val.is_finite():
        return None
    return val


def parse_bool_flag(raw: str | None) -> bool:
    norm = _strip_diacritics_casefold((raw or "").strip())
    if norm in {"true", "1", "si", "yes", "y", "s"}:
        return True
    if norm in {"false", "0", "no", "n"}:
        return False
    raise ValueError("Invalid boolean flag")


def _read_text_with_fallback(path: Path) -> str:
    raw = path.read_bytes()
    try:
        return raw.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        try:
            return raw.decode("cp1252", errors="strict")
        except UnicodeDecodeError:
            return raw.decode("utf-8-sig", errors="replace")


def _scan_row_cleaned(
    cleaned: dict[str, str],
    struct_norm_set: frozenset[str] | None,
    skip_norm_set: frozenset[str],
    allow_corporate_rut_in_cols: Iterable[str],
    *,
    extra_unkeyed_vals: Sequence[str] = (),
) -> None:
    if struct_norm_set is not None:
        scan_slice = {k: v for k, v in cleaned.items() if _norm_col_key(k) in struct_norm_set}
        if not scan_slice and any(k or v for k, v in cleaned.items()):
            scan_slice = cleaned
    elif skip_norm_set:
        scan_slice = {k: v for k, v in cleaned.items() if _norm_col_key(k) not in skip_norm_set}
        if not scan_slice and any(k or v for k, v in cleaned.items()):
            scan_slice = cleaned
    else:
        scan_slice = cleaned
    assert_no_phi_or_samd(
        scan_slice,
        allow_corporate_rut_in_cols=allow_corporate_rut_in_cols,
    )
    if extra_unkeyed_vals:
        assert_no_phi_or_samd(extra_unkeyed_vals)


def read_csv_safe(
    csv_path: Path,
    *,
    structural_cols: Iterable[str] | None = None,
    skip_row_phi_cols: Iterable[str] = (),
    allow_corporate_rut_in_cols: Iterable[str] = (),
) -> tuple[str, list[str], list[dict[str, str]]]:
    """Read CSV with UTF-8/cp1252 fallback, delimiter detection, and fail-closed boundary scanning."""
    text = _read_text_with_fallback(Path(csv_path))
    delim = detect_delimiter(text[:4096])
    struct_norm_set = (
        frozenset(_norm_col_key(c) for c in structural_cols if c and c.strip())
        if structural_cols is not None
        else None
    )
    skip_norm_set = frozenset(_norm_col_key(c) for c in skip_row_phi_cols if c and c.strip())
    corp_cols = tuple(allow_corporate_rut_in_cols)

    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delim)
    raw_headers = next(reader, None)
    if raw_headers is None:
        return delim, [], []

    headers = [str(h).strip() for h in raw_headers]
    assert_no_phi_or_samd(headers, as_keys=True)
    header_count = len(headers)

    rows: list[dict[str, str]] = []
    for raw_cells in reader:
        if not raw_cells:
            continue
        cleaned: dict[str, str] = {}
        shadowed_or_blank: list[str] = []
        for idx in range(header_count):
            val = raw_cells[idx].strip() if idx < len(raw_cells) else ""
            col = headers[idx]
            if not col:
                if val:
                    shadowed_or_blank.append(val)
                continue
            if col in cleaned and cleaned[col]:
                shadowed_or_blank.append(cleaned[col])
            cleaned[col] = val

        _scan_row_cleaned(
            cleaned,
            struct_norm_set,
            skip_norm_set,
            corp_cols,
            extra_unkeyed_vals=shadowed_or_blank,
        )

        if len(raw_cells) > header_count:
            overflow_vals = [c.strip() for c in raw_cells[header_count:]]
            assert_no_phi_or_samd(overflow_vals)
            raise ValueError("Malformed CSV row: extra columns beyond header")

        rows.append(cleaned)
    return delim, headers, rows


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _get_rel_id(elem: ET.Element) -> str:
    for k, v in elem.attrib.items():
        if _local_name(k) == "id" and ("relationships" in k or k == "r:id"):
            return v
    return elem.attrib.get("id", "")


def _read_zip_xml_bounded(
    zf: zipfile.ZipFile,
    member: str,
    cumulative_bytes: list[int],
) -> ET.Element:
    try:
        info = zf.getinfo(member)
    except KeyError as exc:
        raise ValueError("Required XLSX XML part not found") from exc

    if info.file_size > _XLSX_MAX_MEMBER_BYTES:
        raise ValueError("XLSX XML member exceeds size limit")

    chunks: list[bytes] = []
    member_bytes = 0
    with zf.open(info, "r") as fh:
        while True:
            chunk = fh.read(_XLSX_READ_CHUNK_BYTES)
            if not chunk:
                break
            member_bytes += len(chunk)
            cumulative_bytes[0] += len(chunk)
            if member_bytes > _XLSX_MAX_MEMBER_BYTES:
                raise ValueError("XLSX XML member exceeds size limit")
            if cumulative_bytes[0] > _XLSX_MAX_TOTAL_BYTES:
                raise ValueError("XLSX cumulative XML size exceeds limit")
            chunks.append(chunk)

    raw = b"".join(chunks)
    if _XML_UNSAFE_DECL_RE.search(raw.replace(b"\x00", b"")):
        raise ValueError("Unsafe XML declaration rejected in XLSX")
    try:
        return ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValueError("Malformed XML part in XLSX") from exc


def _normalize_xlsx_target(target: str) -> str:
    cleaned = target.replace("\\", "/").strip()
    if not cleaned:
        raise ValueError("Empty XLSX sheet target path")
    if cleaned.startswith("/"):
        norm = posixpath.normpath(cleaned.lstrip("/"))
    elif cleaned.startswith("xl/"):
        norm = posixpath.normpath(cleaned)
    else:
        norm = posixpath.normpath(posixpath.join("xl", cleaned))
    if norm.startswith("..") or norm.startswith("/"):
        raise ValueError("Invalid XLSX sheet target path")
    return norm


def _extract_rich_text(container: ET.Element) -> str:
    parts: list[str] = []
    for child in container:
        name = _local_name(child.tag)
        if name == "t":
            parts.append(child.text or "")
        elif name == "r":
            for grand in child:
                if _local_name(grand.tag) == "t":
                    parts.append(grand.text or "")
    return "".join(parts)


def _is_date_format_code(fmt_code: str) -> bool:
    cleaned = _FMT_QUOTED_RE.sub("", fmt_code)
    cleaned = _FMT_ESCAPED_RE.sub("", cleaned)
    cleaned = _FMT_BRACKET_RE.sub("", cleaned)
    low = cleaned.strip().casefold().replace("general", "")
    if not low or low == "0":
        return False
    return _FMT_DATE_TOKEN_RE.search(low) is not None


def _parse_styles_date_flags(styles_root: ET.Element) -> list[bool]:
    custom_numfmts: dict[int, str] = {}
    for child in styles_root:
        if _local_name(child.tag) != "numFmts":
            continue
        for nf in child:
            if _local_name(nf.tag) != "numFmt":
                continue
            nf_id_raw = nf.attrib.get("numFmtId")
            fmt_code = nf.attrib.get("formatCode", "")
            if nf_id_raw is not None:
                try:
                    custom_numfmts[int(nf_id_raw)] = fmt_code
                except ValueError:
                    continue

    xf_is_date: list[bool] = []
    for child in styles_root:
        if _local_name(child.tag) != "cellXfs":
            continue
        for xf in child:
            if _local_name(xf.tag) != "xf":
                continue
            nf_id_raw = xf.attrib.get("numFmtId", "0")
            try:
                nf_id = int(nf_id_raw)
            except ValueError:
                nf_id = 0
            is_date = nf_id in _BUILTIN_DATE_NUMFMT_IDS or (
                nf_id in custom_numfmts and _is_date_format_code(custom_numfmts[nf_id])
            )
            xf_is_date.append(is_date)
    return xf_is_date


def _excel_serial_to_iso(serial: Decimal, *, date1904: bool = False) -> str:
    if not serial.is_finite() or serial < Decimal("0"):
        raise ValueError("Invalid Excel date serial")
    whole_days = int(serial.to_integral_value(rounding=ROUND_FLOOR))
    frac = serial - Decimal(whole_days)
    total_seconds = int((frac * Decimal("86400")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if total_seconds >= 86400:
        whole_days += 1
        total_seconds -= 86400
    if date1904:
        base = date(1904, 1, 1)
    else:
        base = date(1899, 12, 30) if whole_days >= 60 else date(1899, 12, 31)
    try:
        target_date = base + timedelta(days=whole_days)
    except OverflowError as exc:
        raise ValueError("Excel date serial out of range") from exc
    if total_seconds == 0:
        return target_date.isoformat()
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"{target_date.isoformat()}T{hours:02d}:{minutes:02d}:{seconds:02d}"


def _format_xlsx_numeric(raw_v: str) -> str:
    try:
        val = Decimal(raw_v)
    except InvalidOperation as exc:
        raise ValueError("Invalid numeric cell value in XLSX") from exc
    if not val.is_finite():
        raise ValueError("Non-finite numeric cell value in XLSX")
    if abs(val.adjusted()) > _XLSX_MAX_DECIMAL_EXP:
        raise ValueError("Numeric cell magnitude out of safe bounds in XLSX")
    fixed = format(val, "f")
    if _EU_THOUS_INT_RE.fullmatch(fixed):
        fixed = f"{fixed}0"
    return fixed


def _col_letters_to_index(ref: str) -> int | None:
    m = _CELL_COL_RE.match(ref.strip())
    if not m:
        return None
    idx = 0
    for ch in m.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
        if idx - 1 > _XLSX_MAX_COL_INDEX:
            raise ValueError("XLSX column index exceeds Excel maximum (XFD)")
    return idx - 1


def _decode_xlsx_cell(
    cell: ET.Element,
    shared_strings: Sequence[str],
    xf_is_date: Sequence[bool],
    *,
    date1904: bool,
) -> str:
    cell_type = cell.attrib.get("t", "")
    v_elem: ET.Element | None = None
    is_elem: ET.Element | None = None
    for child in cell:
        cname = _local_name(child.tag)
        if cname == "v":
            v_elem = child
        elif cname == "is":
            is_elem = child

    if cell_type == "inlineStr":
        return _extract_rich_text(is_elem).strip() if is_elem is not None else ""

    raw_v = (v_elem.text or "").strip() if v_elem is not None else ""
    if not raw_v:
        return ""

    if cell_type == "s":
        try:
            s_idx = int(raw_v)
        except ValueError as exc:
            raise ValueError("Invalid shared string index in XLSX") from exc
        if s_idx < 0 or s_idx >= len(shared_strings):
            raise ValueError("Shared string index out of range in XLSX")
        return shared_strings[s_idx].strip()

    if cell_type in {"str", "e", "d"}:
        return raw_v

    if cell_type == "b":
        low = raw_v.casefold()
        if low in {"1", "true"}:
            return "TRUE"
        if low in {"0", "false"}:
            return "FALSE"
        return raw_v

    # Default numeric / date cell (t in {"", "n"})
    s_attr = cell.attrib.get("s")
    if s_attr is not None:
        try:
            style_idx = int(s_attr)
        except ValueError:
            style_idx = -1
        if 0 <= style_idx < len(xf_is_date) and xf_is_date[style_idx]:
            try:
                serial = Decimal(raw_v)
            except InvalidOperation as exc:
                raise ValueError("Invalid Excel date serial") from exc
            return _excel_serial_to_iso(serial, date1904=date1904)

    return _format_xlsx_numeric(raw_v)


def _open_xlsx_checked(xlsx_path: Path) -> zipfile.ZipFile:
    path = Path(xlsx_path)
    if path.suffix.casefold() != ".xlsx":
        raise ValueError(_UNSUPPORTED_FORMAT_MSG)
    try:
        return zipfile.ZipFile(path, "r")
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid or corrupted XLSX archive") from exc


def _find_zip_member(
    member_lookup: Mapping[str, str],
    member_lookup_ci: Mapping[str, str],
    norm_path: str,
) -> str | None:
    return member_lookup.get(norm_path) or member_lookup_ci.get(norm_path.casefold())


def _load_xlsx_workbook_meta(
    zf: zipfile.ZipFile,
    cumulative_bytes: list[int],
) -> tuple[dict[str, str], dict[str, str], bool, list[tuple[str, str]], ET.Element]:
    member_names = zf.namelist()
    if any(name.casefold().endswith("vbaproject.bin") for name in member_names):
        raise ValueError(_UNSUPPORTED_FORMAT_MSG)
    member_lookup = {name.replace("\\", "/").lstrip("/"): name for name in member_names}
    member_lookup_ci = {k.casefold(): v for k, v in member_lookup.items()}

    wb_member = _find_zip_member(member_lookup, member_lookup_ci, "xl/workbook.xml")
    rels_member = _find_zip_member(member_lookup, member_lookup_ci, "xl/_rels/workbook.xml.rels")
    if wb_member is None or rels_member is None:
        raise ValueError("Missing workbook metadata in XLSX archive")

    wb_root = _read_zip_xml_bounded(zf, wb_member, cumulative_bytes)
    rels_root = _read_zip_xml_bounded(zf, rels_member, cumulative_bytes)

    date1904 = False
    all_sheet_names: list[str] = []
    sheets: list[tuple[str, str]] = []
    for elem in wb_root.iter():
        ename = _local_name(elem.tag)
        if ename == "workbookPr":
            val_1904 = elem.attrib.get("date1904", "").strip().casefold()
            if val_1904 in {"1", "true"}:
                date1904 = True
        elif ename == "sheet":
            s_name = elem.attrib.get("name", "")
            all_sheet_names.append(s_name)
            rid = _get_rel_id(elem)
            if rid:
                sheets.append((s_name, rid))

    if all_sheet_names:
        assert_no_phi_or_samd(all_sheet_names, as_keys=True)
    if not sheets:
        raise ValueError("XLSX workbook contains no sheets")

    return member_lookup, member_lookup_ci, date1904, sheets, rels_root


def _resolve_xlsx_sheet_context(
    zf: zipfile.ZipFile,
    member_lookup: Mapping[str, str],
    member_lookup_ci: Mapping[str, str],
    sheets: Sequence[tuple[str, str]],
    rels_root: ET.Element,
    cumulative_bytes: list[int],
    *,
    sheet_name: str | None = None,
) -> tuple[ET.Element, list[str], list[bool]]:
    selected_rid: str | None = None
    if sheet_name is None:
        selected_rid = sheets[0][1]
    else:
        for s_name, rid in sheets:
            if s_name == sheet_name:
                selected_rid = rid
                break
        if selected_rid is None:
            raise ValueError("Requested XLSX sheet not found")

    rel_map: dict[str, str] = {}
    for elem in rels_root.iter():
        if _local_name(elem.tag) == "Relationship":
            rid = elem.attrib.get("Id", "")
            target = elem.attrib.get("Target", "")
            if rid and target:
                rel_map[rid] = target

    raw_target = rel_map.get(selected_rid)
    if not raw_target:
        raise ValueError("XLSX sheet relationship not found")
    sheet_norm_path = _normalize_xlsx_target(raw_target)
    sheet_member = _find_zip_member(member_lookup, member_lookup_ci, sheet_norm_path)
    if sheet_member is None:
        raise ValueError("XLSX worksheet part not found")

    shared_strings: list[str] = []
    ss_member = _find_zip_member(member_lookup, member_lookup_ci, "xl/sharedStrings.xml")
    if ss_member is not None:
        ss_root = _read_zip_xml_bounded(zf, ss_member, cumulative_bytes)
        for child in ss_root:
            if _local_name(child.tag) == "si":
                shared_strings.append(_extract_rich_text(child))

    xf_is_date: list[bool] = []
    styles_member = _find_zip_member(member_lookup, member_lookup_ci, "xl/styles.xml")
    if styles_member is not None:
        styles_root = _read_zip_xml_bounded(zf, styles_member, cumulative_bytes)
        xf_is_date = _parse_styles_date_flags(styles_root)

    sheet_root = _read_zip_xml_bounded(zf, sheet_member, cumulative_bytes)
    return sheet_root, shared_strings, xf_is_date


def _parse_xlsx_row_cells(
    row_elem: ET.Element,
    shared_strings: Sequence[str],
    xf_is_date: Sequence[bool],
    *,
    date1904: bool,
) -> dict[int, str]:
    row_cells: dict[int, str] = {}
    next_col = 0
    for cell in row_elem:
        if _local_name(cell.tag) != "c":
            continue
        ref = cell.attrib.get("r", "")
        parsed_idx = _col_letters_to_index(ref) if ref else None
        col_idx = parsed_idx if parsed_idx is not None else next_col
        if col_idx > _XLSX_MAX_COL_INDEX:
            raise ValueError("XLSX column index exceeds Excel maximum (XFD)")
        next_col = col_idx + 1
        row_cells[col_idx] = _decode_xlsx_cell(
            cell,
            shared_strings,
            xf_is_date,
            date1904=date1904,
        )
    return row_cells


def list_xlsx_sheets(xlsx_path: Path) -> list[str]:
    """List worksheet names in exact xl/workbook.xml document order with fail-closed security checks."""
    with _open_xlsx_checked(xlsx_path) as zf:
        cumulative_bytes = [0]
        _, _, _, sheets, _ = _load_xlsx_workbook_meta(zf, cumulative_bytes)
    sheet_names = [s_name for s_name, _ in sheets]
    assert_no_phi_or_samd(sheet_names, as_keys=True)
    return sheet_names


def _read_xlsx_headers_safe(
    xlsx_path: Path,
    *,
    sheet_name: str | None = None,
) -> list[str]:
    with _open_xlsx_checked(xlsx_path) as zf:
        cumulative_bytes = [0]
        member_lookup, member_lookup_ci, date1904, sheets, rels_root = _load_xlsx_workbook_meta(
            zf, cumulative_bytes
        )
        sheet_root, shared_strings, xf_is_date = _resolve_xlsx_sheet_context(
            zf,
            member_lookup,
            member_lookup_ci,
            sheets,
            rels_root,
            cumulative_bytes,
            sheet_name=sheet_name,
        )

    sheet_data: ET.Element | None = None
    for child in sheet_root:
        if _local_name(child.tag) == "sheetData":
            sheet_data = child
            break

    header_cells: dict[int, str] | None = None
    if sheet_data is not None:
        for row_elem in sheet_data:
            if _local_name(row_elem.tag) != "row":
                continue
            row_cells = _parse_xlsx_row_cells(
                row_elem,
                shared_strings,
                xf_is_date,
                date1904=date1904,
            )
            if any(val for val in row_cells.values()):
                header_cells = row_cells
                break

    if not header_cells:
        return []

    max_header_col = max(idx for idx, val in header_cells.items() if val)
    headers = [header_cells.get(i, "").strip() for i in range(max_header_col + 1)]
    assert_no_phi_or_samd(headers, as_keys=True)
    return headers


def read_table_headers_safe(
    path: Path,
    *,
    sheet_name: str | None = None,
) -> tuple[str, list[str]]:
    """Read only the header row of a .csv or macro-free .xlsx with fail-closed boundary scanning."""
    table_path = Path(path)
    suffix = table_path.suffix.casefold()
    if suffix == ".csv":
        text = _read_text_with_fallback(table_path)
        delim = detect_delimiter(text[:4096])
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delim)
        raw_headers = next(reader, None)
        if raw_headers is None:
            return "csv", []
        headers = [str(h).strip() for h in raw_headers]
        assert_no_phi_or_samd(headers, as_keys=True)
        return "csv", headers
    if suffix == ".xlsx":
        headers = _read_xlsx_headers_safe(table_path, sheet_name=sheet_name)
        return "xlsx", headers
    raise ValueError(_UNSUPPORTED_FORMAT_MSG)


def _read_xlsx_safe(
    xlsx_path: Path,
    *,
    structural_cols: Iterable[str] | None = None,
    skip_row_phi_cols: Iterable[str] = (),
    allow_corporate_rut_in_cols: Iterable[str] = (),
    sheet_name: str | None = None,
) -> tuple[list[str], list[dict[str, str]]]:
    struct_norm_set = (
        frozenset(_norm_col_key(c) for c in structural_cols if c and c.strip())
        if structural_cols is not None
        else None
    )
    skip_norm_set = frozenset(_norm_col_key(c) for c in skip_row_phi_cols if c and c.strip())
    corp_cols = tuple(allow_corporate_rut_in_cols)

    with _open_xlsx_checked(xlsx_path) as zf:
        cumulative_bytes = [0]
        member_lookup, member_lookup_ci, date1904, sheets, rels_root = _load_xlsx_workbook_meta(
            zf, cumulative_bytes
        )
        sheet_root, shared_strings, xf_is_date = _resolve_xlsx_sheet_context(
            zf,
            member_lookup,
            member_lookup_ci,
            sheets,
            rels_root,
            cumulative_bytes,
            sheet_name=sheet_name,
        )

    raw_rows: list[dict[int, str]] = []
    sheet_data: ET.Element | None = None
    for child in sheet_root:
        if _local_name(child.tag) == "sheetData":
            sheet_data = child
            break

    if sheet_data is not None:
        for row_elem in sheet_data:
            if _local_name(row_elem.tag) != "row":
                continue
            row_cells = _parse_xlsx_row_cells(
                row_elem,
                shared_strings,
                xf_is_date,
                date1904=date1904,
            )
            if any(val for val in row_cells.values()):
                raw_rows.append(row_cells)

    if not raw_rows:
        return [], []

    header_cells = raw_rows[0]
    max_header_col = max(idx for idx, val in header_cells.items() if val)
    headers = [header_cells.get(i, "").strip() for i in range(max_header_col + 1)]
    assert_no_phi_or_samd(headers, as_keys=True)

    rows: list[dict[str, str]] = []
    for row_cells in raw_rows[1:]:
        cleaned: dict[str, str] = {}
        shadowed_or_blank: list[str] = []
        for idx, col in enumerate(headers):
            val = row_cells.get(idx, "")
            if not col:
                if val:
                    shadowed_or_blank.append(val)
                continue
            if col in cleaned and cleaned[col]:
                shadowed_or_blank.append(cleaned[col])
            cleaned[col] = val

        _scan_row_cleaned(
            cleaned,
            struct_norm_set,
            skip_norm_set,
            corp_cols,
            extra_unkeyed_vals=shadowed_or_blank,
        )

        overflow_vals = [
            val
            for idx, val in sorted(row_cells.items())
            if idx >= len(headers) and val
        ]
        if overflow_vals:
            assert_no_phi_or_samd(overflow_vals)
            raise ValueError("Malformed XLSX row: extra columns beyond header")

        rows.append(cleaned)

    return headers, rows


def read_table_safe(
    path: Path,
    *,
    structural_cols: Iterable[str] | None = None,
    skip_row_phi_cols: Iterable[str] = (),
    allow_corporate_rut_in_cols: Iterable[str] = (),
    sheet_name: str | None = None,
) -> tuple[str, list[str], list[dict[str, str]]]:
    """Read UTF-8/cp1252 .csv or macro-free OOXML .xlsx with fail-closed boundary scanning."""
    table_path = Path(path)
    suffix = table_path.suffix.casefold()
    if suffix == ".csv":
        _, headers, rows = read_csv_safe(
            table_path,
            structural_cols=structural_cols,
            skip_row_phi_cols=skip_row_phi_cols,
            allow_corporate_rut_in_cols=allow_corporate_rut_in_cols,
        )
        return "csv", headers, rows
    if suffix == ".xlsx":
        headers, rows = _read_xlsx_safe(
            table_path,
            structural_cols=structural_cols,
            skip_row_phi_cols=skip_row_phi_cols,
            allow_corporate_rut_in_cols=allow_corporate_rut_in_cols,
            sheet_name=sheet_name,
        )
        return "xlsx", headers, rows
    raise ValueError(_UNSUPPORTED_FORMAT_MSG)


def resolve_columns(
    headers: Sequence[str],
    rows: Sequence[Mapping[str, str]],
    alias_map: Mapping[str, Iterable[str]],
    required: Iterable[str] = (),
) -> list[dict[str, str]]:
    """Map heterogeneous normalized column headers to canonical fields with collision/required checks."""
    norm_to_canonical: dict[str, str] = {}
    for canonical, aliases in alias_map.items():
        canon_key = canonical.strip()
        if not canon_key:
            continue
        candidates = [canon_key, *aliases]
        for alias in candidates:
            norm_alias = _norm_col_key(alias)
            if not norm_alias:
                continue
            prev_canon = norm_to_canonical.get(norm_alias)
            if prev_canon is not None and prev_canon != canon_key:
                raise ValueError(f"Ambiguous alias_map definition for canonical field '{canon_key}'")
            norm_to_canonical[norm_alias] = canon_key

    req_list = [r.strip() for r in required if r and r.strip()]
    for req in req_list:
        norm_req = _norm_col_key(req)
        if norm_req and norm_req not in norm_to_canonical:
            norm_to_canonical[norm_req] = req

    canonical_to_header: dict[str, str] = {}
    for raw_h in headers:
        h_norm = _norm_col_key(raw_h)
        if not h_norm:
            continue
        mapped_canon = norm_to_canonical.get(h_norm)
        if mapped_canon is None:
            continue
        if mapped_canon in canonical_to_header:
            raise ValueError(f"Column alias collision for canonical field '{mapped_canon}'")
        canonical_to_header[mapped_canon] = raw_h

    missing = sorted({req for req in req_list if req not in canonical_to_header})
    if missing:
        raise ValueError(f"Missing required columns: {', '.join(missing)}")

    projected: list[dict[str, str]] = []
    for row in rows:
        item: dict[str, str] = {}
        for canonical, raw_h in canonical_to_header.items():
            if raw_h in row:
                val = row[raw_h]
            else:
                val = row.get(raw_h.strip(), "")
            item[canonical] = (val or "").strip()
        projected.append(item)
    return projected
