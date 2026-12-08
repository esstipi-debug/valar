"""Tests for the 5 invariant functions of Valar Core (v0.6.0 hardened)."""

from __future__ import annotations

import copy
import csv
import hashlib
import inspect
import json
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

import valar.core.intake as intake_mod
import valar.core.staging as staging_mod
from valar.core import (
    VALID_SIGNOFF_DECISIONS,
    ClinicalBoundaryViolationError,
    DeterministicFloatError,
    assert_no_floats,
    assert_no_phi_or_samd,
    build_safe_staging_draft,
    canonical_sha256,
    detect_capacity_drop_anomalies,
    detect_delimiter,
    detect_stale_nodes,
    list_xlsx_sheets,
    parse_bool_flag,
    parse_decimal_strict,
    quantize_2,
    quantize_4,
    read_csv_safe,
    read_jsonl,
    read_table_headers_safe,
    read_table_safe,
    record_draft_signoff,
    resolve_columns,
    sanitize_spreadsheet_cell,
    score_validation_gate,
    seal_event,
    seal_inputs,
    summarize_draft_signoffs,
    verify_chain,
    write_jsonl,
    write_xlsx_safe,
)

ROOT = Path(__file__).resolve().parents[1]

_NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"


def _build_xlsx(
    path: Path,
    *,
    sheets: dict[str, str],
    rels_targets: dict[str, str] | None = None,
    shared_strings_xml: str | None = None,
    styles_xml: str | None = None,
    extra_members: dict[str, bytes] | None = None,
    workbook_xml_override: str | None = None,
) -> Path:
    """Build a minimal real OOXML .xlsx zip archive using stdlib zipfile only."""
    sheet_entries = list(sheets.items())
    wb_sheets_xml = "".join(
        f'<sheet name="{name}" sheetId="{idx}" r:id="rId{idx}"/>'
        for idx, (name, _) in enumerate(sheet_entries, start=1)
    )
    wb_xml = workbook_xml_override or (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<workbook xmlns="{_NS_MAIN}" xmlns:r="{_NS_REL}">'
        f"<sheets>{wb_sheets_xml}</sheets>"
        "</workbook>"
    )

    rel_items: list[str] = []
    sheet_member_paths: list[tuple[str, str]] = []
    for idx, (name, xml_body) in enumerate(sheet_entries, start=1):
        rid = f"rId{idx}"
        default_target = f"worksheets/sheet{idx}.xml"
        target = (rels_targets or {}).get(name, default_target)
        rel_items.append(
            f'<Relationship Id="{rid}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="{target}"/>'
        )
        member_path = target.lstrip("/")
        if not member_path.startswith("xl/"):
            member_path = f"xl/{member_path}"
        sheet_member_paths.append((member_path, xml_body))

    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<Relationships xmlns="{_NS_PKG_REL}">'
        + "".join(rel_items)
        + "</Relationships>"
    )

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", wb_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml.encode("utf-8"))
        for member_path, sheet_xml in sheet_member_paths:
            zf.writestr(member_path, sheet_xml.encode("utf-8"))
        if shared_strings_xml is not None:
            zf.writestr("xl/sharedStrings.xml", shared_strings_xml.encode("utf-8"))
        if styles_xml is not None:
            zf.writestr("xl/styles.xml", styles_xml.encode("utf-8"))
        for m_name, m_bytes in (extra_members or {}).items():
            zf.writestr(m_name, m_bytes)
    return path


# ---------------------------------------------------------------------------
# 1. Guards: PHI, SaMD, RUT, Corporate RUT, Floats, and Error Sanitization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bad_payload", "secret_token"),
    [
        ({"rut_paciente": "12345678-9"}, "12345678-9"),
        ({"ficha_clinica": "FC-01"}, "FC-01"),
        ({"Ficha Clínica": "FC-99"}, "FC-99"),
        ({"Diagnóstico": "J18.9"}, "J18.9"),
        ({"PatientMRN": "MRN-42"}, "MRN-42"),
        ({"patient_id": "P-99"}, "P-99"),
        ({"mrn": "778899"}, "778899"),
        ({"note": "Ingreso paciente 15432876-K"}, "15432876-K"),
        ({"note": "Ver Ficha Clínica 8821"}, "8821"),
        ({"note": "Nombre Paciente: Juan"}, "Juan"),
        ({"note": "12.345.678-9"}, "12.345.678-9"),
        ({"note": "12345678-9-URG"}, "12345678-9-URG"),
        ({"note": "dob19900101"}, "19900101"),
        ({"note": "mrn88421"}, "88421"),
        ({"note": "diagnostico: sepsis"}, "sepsis"),
        ({"note": "ssn 123"}, "123"),
        ({"resourceType": "Patient", "id": "p1"}, "p1"),
        ({"subject": {"reference": "Patient/123"}}, "Patient/123"),
        ({"triage_score": "0.85"}, "0.85"),
        ({"dosage_recommendation": "10mg IV"}, "10mg IV"),
        ({"Ver Ficha Clínica 8821": "ok"}, "8821"),
    ],
)
def test_guards_fail_closed_and_sanitize_errors(bad_payload: dict, secret_token: str) -> None:
    with pytest.raises(ClinicalBoundaryViolationError) as exc_info:
        assert_no_phi_or_samd(bad_payload)
    assert secret_token not in str(exc_info.value)


def test_guards_as_keys_and_value_allowlist() -> None:
    # Headers / keys with as_keys=True block even with 0 rows
    for bad_header in ("Ficha Clínica", "Diagnóstico", "PatientMRN", "12.345.678-9"):
        with pytest.raises(ClinicalBoundaryViolationError) as exc_info:
            assert_no_phi_or_samd([bad_header], as_keys=True)
        assert bad_header not in str(exc_info.value)

    # Legitimate non-PHI substrings and Mercado Publico codes pass as values
    safe_payload = {
        "descripcion": "Sutura doble capa",
        "proveedor": "INMUNODIAGNOSTICO LTDA.",
        "licitacion_1": "1063538-2-LR22",
        "licitacion_2": "1063538-234-LQ23",
    }
    assert_no_phi_or_samd(safe_payload)


def test_guards_allow_corporate_rut_in_cols_and_block_personal_or_phi() -> None:
    # Normalized column matching: NombreProveedor matches nombreproveedor / nombre_proveedor
    assert_no_phi_or_samd(
        {"NombreProveedor": "PROVEEDOR MEDICO SPA 77.137.860-9"},
        allow_corporate_rut_in_cols=("nombre_proveedor",),
    )
    assert_no_phi_or_samd(
        {"NombreProveedor": "50.000.000-0"},
        allow_corporate_rut_in_cols=("nombreproveedor",),
    )
    assert_no_phi_or_samd(
        {"Nombre Proveedor": "77137860-9"},
        allow_corporate_rut_in_cols=("NombreProveedor",),
    )

    # Mixed corporate + personal RUT in allowed col MUST fail closed
    with pytest.raises(ClinicalBoundaryViolationError) as exc_mixed:
        assert_no_phi_or_samd(
            {"NombreProveedor": "77137860-9 y 12345678-9"},
            allow_corporate_rut_in_cols=("nombre_proveedor",),
        )
    assert "12345678-9" not in str(exc_mixed.value)
    assert "77137860-9" not in str(exc_mixed.value)

    # Personal RUT < 50_000_000 in allowed col MUST fail closed
    with pytest.raises(ClinicalBoundaryViolationError):
        assert_no_phi_or_samd(
            {"NombreProveedor": "49.999.999-K"},
            allow_corporate_rut_in_cols=("nombre_proveedor",),
        )

    # Corporate RUT in non-allowed col MUST fail closed
    with pytest.raises(ClinicalBoundaryViolationError):
        assert_no_phi_or_samd(
            {"comentario": "77.137.860-9"},
            allow_corporate_rut_in_cols=("nombre_proveedor",),
        )

    # PHI inside allowed corporate-RUT col MUST still fail closed
    with pytest.raises(ClinicalBoundaryViolationError):
        assert_no_phi_or_samd(
            {"NombreProveedor": "77.137.860-9 Ver Ficha Clínica 9001"},
            allow_corporate_rut_in_cols=("nombre_proveedor",),
        )


def test_guards_reject_python_floats_in_values_and_dict_keys_sanitized() -> None:
    with pytest.raises(DeterministicFloatError) as exc_val:
        assert_no_floats({"nested": [1, {"bad": 3.14}]})
    assert "3.14" not in str(exc_val.value)

    with pytest.raises(DeterministicFloatError) as exc_key:
        assert_no_floats({1.5: "x"})
    assert "1.5" not in str(exc_key.value)


# ---------------------------------------------------------------------------
# 2. Intake: Decimals, Bools, Delimiter, CSV Decoding, Overflow, Resolve Cols
# ---------------------------------------------------------------------------


def test_intake_decimal_eu_us_bool_and_delimiter() -> None:
    assert parse_decimal_strict("0.500") == Decimal("0.500")
    assert parse_decimal_strict("-0.500") == Decimal("-0.500")
    assert parse_decimal_strict("1.500") == Decimal("1500")
    assert parse_decimal_strict("1.234,50") == Decimal("1234.50")
    assert parse_decimal_strict("997,25") == Decimal("997.25")
    assert parse_decimal_strict("1,250") == Decimal("1.250")
    assert parse_decimal_strict("1,000,000") == Decimal("1000000")
    assert parse_decimal_strict("-1,000,000") == Decimal("-1000000")
    assert parse_decimal_strict("1,234.50") == Decimal("1234.50")
    assert parse_decimal_strict("NaN") is None
    assert parse_decimal_strict("Infinity") is None
    assert parse_decimal_strict("") is None
    assert parse_decimal_strict(None) is None
    assert quantize_2(Decimal("12.345")) == "12.35"
    assert quantize_4(Decimal("0.5")) == "0.5000"

    assert detect_delimiter("col\n1\n") == ","
    assert detect_delimiter("a,b\n1,2\n") == ","
    assert detect_delimiter("a;b\n1;2\n") == ";"
    assert detect_delimiter("a;b\n1,5;2,5\n") == ";"

    for truthy in ("SI", "SÍ", "sí", "si", "1", "true", "TRUE", "yes", "y", "s"):
        assert parse_bool_flag(truthy) is True
    for falsy in ("no", "NO", "0", "false", "FALSE", "n"):
        assert parse_bool_flag(falsy) is False

    with pytest.raises(ValueError) as exc_bool:
        parse_bool_flag("RAW_SECRET_FLAG_991")
    assert str(exc_bool.value) == "Invalid boolean flag"
    assert "RAW_SECRET_FLAG_991" not in str(exc_bool.value)


def test_csv_single_col_cp1252_overflow_and_structural_fallback(tmp_path: Path) -> None:
    # 1-column CSV uses comma delimiter; read_csv_safe[0] preserves delim while read_table_safe[0] == "csv"
    one_col = tmp_path / "one_col.csv"
    one_col.write_text("sku\nSKU_A\nSKU_B\n", encoding="utf-8")
    delim, headers, rows = read_csv_safe(one_col)
    assert delim == ","
    assert headers == ["sku"]
    assert rows == [{"sku": "SKU_A"}, {"sku": "SKU_B"}]

    fmt, t_headers, t_rows = read_table_safe(one_col)
    assert fmt == "csv"
    assert t_headers == headers
    assert t_rows == rows

    # cp1252 CSV with Spanish accents decodes cleanly
    cp_csv = tmp_path / "cp1252_ok.csv"
    cp_csv.write_bytes("código;confirmado;descripción\nSKU1;SÍ;Clínica Región Ñuble\n".encode("cp1252"))
    delim_cp, headers_cp, rows_cp = read_csv_safe(cp_csv)
    assert delim_cp == ";"
    assert headers_cp == ["código", "confirmado", "descripción"]
    assert rows_cp[0]["confirmado"] == "SÍ"
    assert rows_cp[0]["descripción"] == "Clínica Región Ñuble"

    # cp1252 header PHI still blocked even with 0 data rows
    cp_phi = tmp_path / "cp1252_phi.csv"
    cp_phi.write_bytes("sku;Ficha Clínica\n".encode("cp1252"))
    with pytest.raises(ClinicalBoundaryViolationError):
        read_csv_safe(cp_phi)

    # Overflow without PHI fails closed with ValueError
    overflow_clean = tmp_path / "overflow_clean.csv"
    overflow_clean.write_text("sku;qty\nS1;10;EXTRA\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Malformed CSV row: extra columns beyond header"):
        read_csv_safe(overflow_clean)

    # Overflow WITH PHI raises ClinicalBoundaryViolationError before malformed-row error
    overflow_phi = tmp_path / "overflow_phi.csv"
    overflow_phi.write_text("sku;qty\nS1;10;12.345.678-9\n", encoding="utf-8")
    with pytest.raises(ClinicalBoundaryViolationError):
        read_csv_safe(overflow_phi)

    # structural_cols NFKD matching & non-empty scan_slice fallback
    struct_phi = tmp_path / "struct_fallback.csv"
    struct_phi.write_text("col_desconocida\nVer Ficha Clínica 777\n", encoding="utf-8")
    with pytest.raises(ClinicalBoundaryViolationError):
        read_csv_safe(struct_phi, structural_cols=("sku", "monto"))

    # allow_corporate_rut_in_cols through read_csv_safe
    corp_csv = tmp_path / "corp.csv"
    corp_csv.write_text("sku;NombreProveedor\nS1;MEDTECH 77.137.860-9\n", encoding="utf-8")
    _, _, corp_rows = read_csv_safe(corp_csv, allow_corporate_rut_in_cols=("nombre_proveedor",))
    assert corp_rows[0]["NombreProveedor"] == "MEDTECH 77.137.860-9"


def test_resolve_columns_nfkd_required_on_empty_and_collision() -> None:
    alias_map = {
        "sku": ("codigo_producto", "cod_sku"),
        "precio_unitario": ("precio_unit", "valor_unitario"),
        "cantidad": ("cant",),
    }

    # NFKD + separators normalized
    headers = ["Código-Producto", "Valor / Unitario", "Cant", "ColumnaExtra"]
    rows = [{"Código-Producto": "S1", "Valor / Unitario": "4500", "Cant": "2", "ColumnaExtra": "IGNORED"}]
    resolved = resolve_columns(headers, rows, alias_map, required=("sku", "precio_unitario"))
    assert resolved == [{"sku": "S1", "precio_unitario": "4500", "cantidad": "2"}]

    # Fails on rows == [] when a required column is missing
    with pytest.raises(ValueError, match="Missing required columns: precio_unitario"):
        resolve_columns(["Código Producto"], [], alias_map, required=("sku", "precio_unitario"))

    # Fails on alias collision (2 distinct headers mapping to same canonical field)
    with pytest.raises(ValueError, match="Column alias collision for canonical field 'sku'") as exc_col:
        resolve_columns(
            ["SKU", "Código Producto", "Precio Unit"],
            [{"SKU": "SENSITIVE_ROW_99", "Código Producto": "B", "Precio Unit": "10"}],
            alias_map,
            required=("sku",),
        )
    assert "SENSITIVE_ROW_99" not in str(exc_col.value)


# ---------------------------------------------------------------------------
# 3. Pure-Stdlib OOXML .xlsx Reader Edge Cases (AUD-001, AUD-002, AUD-010)
# ---------------------------------------------------------------------------


def test_xlsx_posix_decimals_sci_notation_cell_types_and_sparse_columns(tmp_path: Path) -> None:
    ss_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<sst xmlns="{_NS_MAIN}" count="4" uniqueCount="4">'
        "<si><t>sku</t></si>"
        "<si><r><t>SKU_</t></r><r><t>RICH</t></r><rPh sb=\"0\" eb=\"1\"><t>PHON</t></rPh></si>"
        "<si><t>uf_price</t></si>"
        "<si><t>units</t></si>"
        "</sst>"
    )
    sheet_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        # Leading 100%-empty row dropped
        '<row r="1"><c r="A1" t="inlineStr"><is><t>   </t></is></c></row>'
        # Header row with sparse cells up to ZZ
        '<row r="2">'
        '<c r="A2" t="s"><v>0</v></c>'
        '<c r="B2" t="s"><v>2</v></c>'
        '<c r="C2" t="s"><v>3</v></c>'
        '<c r="D2" t="inlineStr"><is><t>sci_val</t></is></c>'
        '<c r="E2" t="inlineStr"><is><t>flag</t></is></c>'
        '<c r="F2" t="inlineStr"><is><t>formula_str</t></is></c>'
        '<c r="G2" t="inlineStr"><is><t>err_cell</t></is></c>'
        '<c r="ZZ2" t="inlineStr"><is><t>far_col</t></is></c>'
        "</row>"
        # Middle 100%-empty row dropped
        '<row r="3"/>'
        # Data row 1: 12.455 UF & 1.255 units MUST survive parse_decimal_strict without 1000x corruption
        '<row r="4">'
        '<c r="A4" t="s"><v>1</v></c>'
        '<c r="B4"><v>12.455</v></c>'
        '<c r="C4" t="n"><v>1.255</v></c>'
        '<c r="D4"><v>1.5E+3</v></c>'
        '<c r="E4" t="b"><v>1</v></c>'
        '<c r="F4" t="str"><v>FORMULA_OK</v></c>'
        '<c r="G4" t="e"><v>#N/A</v></c>'
        '<c r="ZZ4" t="inlineStr"><is><r><t>FAR_</t></r><r><t>702</t></r></is></c>'
        "</row>"
        # Data row 2: scientific notation expanding to 12.455 and tiny 5E-5, boolean FALSE, sparse omission
        '<row r="5">'
        '<c r="A5" t="inlineStr"><is><t>SKU_2</t></is></c>'
        '<c r="B5"><v>1.2455E+1</v></c>'
        '<c r="C5"><v>5E-5</v></c>'
        '<c r="E5" t="b"><v>0</v></c>'
        "</row>"
        # Trailing empty row dropped
        '<row r="6"><c r="A6"/></row>'
        "</sheetData></worksheet>"
    )
    xlsx_path = _build_xlsx(
        tmp_path / "prices.xlsx",
        sheets={"Datos": sheet_xml},
        rels_targets={"Datos": "/xl/worksheets/sheet1.xml"},
        shared_strings_xml=ss_xml,
        styles_xml=None,  # Missing styles.xml tolerated!
    )

    fmt, headers, rows = read_table_safe(xlsx_path)
    assert fmt == "xlsx"
    assert headers[0] == "sku"
    assert headers[701] == "far_col"
    assert len(rows) == 2

    assert rows[0]["sku"] == "SKU_RICH"
    assert rows[0]["uf_price"] == "12.4550"
    assert parse_decimal_strict(rows[0]["uf_price"]) == Decimal("12.455")
    assert rows[0]["units"] == "1.2550"
    assert parse_decimal_strict(rows[0]["units"]) == Decimal("1.255")
    assert parse_decimal_strict(rows[0]["sci_val"]) == Decimal("1500")
    assert parse_bool_flag(rows[0]["flag"]) is True
    assert rows[0]["formula_str"] == "FORMULA_OK"
    assert rows[0]["err_cell"] == "#N/A"
    assert parse_decimal_strict(rows[0]["err_cell"]) is None
    assert rows[0]["far_col"] == "FAR_702"

    assert rows[1]["sku"] == "SKU_2"
    assert parse_decimal_strict(rows[1]["uf_price"]) == Decimal("12.455")
    assert parse_decimal_strict(rows[1]["units"]) == Decimal("0.00005")
    assert rows[1]["sci_val"] == ""
    assert parse_bool_flag(rows[1]["flag"]) is False
    assert rows[1]["far_col"] == ""


def test_xlsx_missing_shared_strings_and_sheet_selection(tmp_path: Path) -> None:
    s1 = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>col</t></is></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>FIRST</t></is></c></row>'
        "</sheetData></worksheet>"
    )
    s2 = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>col</t></is></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>SECOND</t></is></c></row>'
        "</sheetData></worksheet>"
    )
    xlsx_path = _build_xlsx(
        tmp_path / "minimal.xlsx",
        sheets={"Hoja1": s1, "Hoja2": s2},
        shared_strings_xml=None,
        styles_xml=None,
    )

    _, _, rows_default = read_table_safe(xlsx_path)
    assert rows_default == [{"col": "FIRST"}]

    _, _, rows_s2 = read_table_safe(xlsx_path, sheet_name="Hoja2")
    assert rows_s2 == [{"col": "SECOND"}]

    with pytest.raises(ValueError, match="Requested XLSX sheet not found"):
        read_table_safe(xlsx_path, sheet_name="NoExiste")


def test_xlsx_builtin_and_custom_date_styles_and_1900_leap_bug(tmp_path: Path) -> None:
    # Built-in numFmtId 14, 22, 45 (ABSENT from <numFmts>) + custom date/non-date formats
    styles_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<styleSheet xmlns="{_NS_MAIN}">'
        '<numFmts count="6">'
        '<numFmt numFmtId="164" formatCode="[$-409]dd/mm/yyyy"/>'
        '<numFmt numFmtId="165" formatCode="[$-F800]dddd\\,\\ mmmm\\ dd\\,\\ yyyy"/>'
        '<numFmt numFmtId="166" formatCode="&quot;USD&quot; #,##0.00"/>'
        '<numFmt numFmtId="167" formatCode="[Red]#,##0.00"/>'
        '<numFmt numFmtId="168" formatCode="General"/>'
        '<numFmt numFmtId="169" formatCode="0\\d"/>'
        "</numFmts>"
        '<cellXfs count="10">'
        '<xf numFmtId="0"/>'      # s=0 general
        '<xf numFmtId="14"/>'     # s=1 built-in date
        '<xf numFmtId="22"/>'     # s=2 built-in datetime
        '<xf numFmtId="45"/>'     # s=3 built-in time
        '<xf numFmtId="164"/>'    # s=4 custom [$-409] date
        '<xf numFmtId="165"/>'    # s=5 custom escaped date
        '<xf numFmtId="166"/>'    # s=6 "USD" currency (NOT date despite 'd' in USD)
        '<xf numFmtId="167"/>'    # s=7 [Red] number (NOT date despite 'd' in Red)
        '<xf numFmtId="168"/>'    # s=8 General (NOT date)
        '<xf numFmtId="169"/>'    # s=9 escaped \d (NOT date)
        "</cellXfs>"
        "</styleSheet>"
    )
    sheet_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1">'
        '<c r="A1" t="inlineStr"><is><t>d_builtin</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>dt_frac</t></is></c>'
        '<c r="C1" t="inlineStr"><is><t>d_pre60</t></is></c>'
        '<c r="D1" t="inlineStr"><is><t>d_post60</t></is></c>'
        '<c r="E1" t="inlineStr"><is><t>d_custom1</t></is></c>'
        '<c r="F1" t="inlineStr"><is><t>d_custom2</t></is></c>'
        '<c r="G1" t="inlineStr"><is><t>usd_num</t></is></c>'
        '<c r="H1" t="inlineStr"><is><t>red_num</t></is></c>'
        '<c r="I1" t="inlineStr"><is><t>gen_num</t></is></c>'
        '<c r="J1" t="inlineStr"><is><t>esc_num</t></is></c>'
        '<c r="K1" t="inlineStr"><is><t>t_45</t></is></c>'
        "</row>"
        '<row r="2">'
        '<c r="A2" s="1"><v>46000</v></c>'
        '<c r="B2" s="2"><v>46000.5</v></c>'
        '<c r="C2" s="1"><v>59</v></c>'
        '<c r="D2" s="1"><v>61</v></c>'
        '<c r="E2" s="4"><v>44927</v></c>'
        '<c r="F2" s="5"><v>44927</v></c>'
        '<c r="G2" s="6"><v>12.455</v></c>'
        '<c r="H2" s="7"><v>46000</v></c>'
        '<c r="I2" s="8"><v>46000</v></c>'
        '<c r="J2" s="9"><v>46000</v></c>'
        '<c r="K2" s="3"><v>46000.25</v></c>'
        "</row>"
        "</sheetData></worksheet>"
    )
    xlsx_path = _build_xlsx(
        tmp_path / "dates.xlsx",
        sheets={"Fechas": sheet_xml},
        styles_xml=styles_xml,
    )
    _, _, rows = read_table_safe(xlsx_path)
    assert len(rows) == 1
    r = rows[0]
    assert r["d_builtin"] == "2025-12-09"
    assert r["dt_frac"] == "2025-12-09T12:00:00"
    assert r["d_pre60"] == "1900-02-28"
    assert r["d_post60"] == "1900-03-01"
    assert r["d_custom1"] == "2023-01-01"
    assert r["d_custom2"] == "2023-01-01"
    assert parse_decimal_strict(r["usd_num"]) == Decimal("12.455")
    assert r["red_num"] == "46000"
    assert r["gen_num"] == "46000"
    assert r["esc_num"] == "46000"
    assert r["t_45"] == "2025-12-09T06:00:00"


def test_xlsx_rejects_unsafe_formats_bombs_xxe_overflow_and_phi(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Reject .xls, .xlsm, unknown extension
    for bad_ext in ("legacy.xls", "macro.xlsm", "notes.txt"):
        p = tmp_path / bad_ext
        p.write_bytes(b"placeholder")
        with pytest.raises(ValueError, match="Unsupported or unsafe spreadsheet format"):
            read_table_safe(p)

    # Reject .xlsx containing macro project vbaProject.bin
    clean_sheet = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>sku</t></is></c></row>'
        "</sheetData></worksheet>"
    )
    macro_disguised = _build_xlsx(
        tmp_path / "macro_fake.xlsx",
        sheets={"S1": clean_sheet},
        extra_members={"xl/vbaProject.bin": b"VBA"},
    )
    with pytest.raises(ValueError, match="Unsupported or unsafe spreadsheet format"):
        read_table_safe(macro_disguised)

    # Reject <!DOCTYPE and <!ENTITY
    for xml_attack in (
        f'<?xml version="1.0"?><!DOCTYPE foo [<!ELEMENT foo ANY>]><worksheet xmlns="{_NS_MAIN}"><sheetData/></worksheet>',
        f'<?xml version="1.0"?><!ENTITY xxe SYSTEM "file:///etc/passwd"><worksheet xmlns="{_NS_MAIN}"><sheetData/></worksheet>',
    ):
        xxe_xlsx = _build_xlsx(tmp_path / "xxe.xlsx", sheets={"S1": xml_attack})
        with pytest.raises(ValueError, match="Unsafe XML declaration"):
            read_table_safe(xxe_xlsx)

    # Header PHI blocked even with 0 data rows ("Ficha Clínica", "Diagnóstico", "PatientMRN")
    for idx, bad_hdr in enumerate(("Ficha Clínica", "Diagnóstico", "PatientMRN")):
        phi_hdr_sheet = (
            f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
            f'<row r="1"><c r="A1" t="inlineStr"><is><t>sku</t></is></c>'
            f'<c r="B1" t="inlineStr"><is><t>{bad_hdr}</t></is></c></row>'
            "</sheetData></worksheet>"
        )
        p_phi = _build_xlsx(tmp_path / f"hdr_{idx}.xlsx", sheets={"S1": phi_hdr_sheet})
        with pytest.raises(ClinicalBoundaryViolationError):
            read_table_safe(p_phi)

    # allow_corporate_rut_in_cols and structural_cols fallback on .xlsx
    corp_sheet = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1">'
        '<c r="A1" t="inlineStr"><is><t>sku</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>NombreProveedor</t></is></c>'
        "</row>"
        '<row r="2">'
        '<c r="A2" t="inlineStr"><is><t>S1</t></is></c>'
        '<c r="B2" t="inlineStr"><is><t>MEDTECH 77.137.860-9</t></is></c>'
        "</row>"
        "</sheetData></worksheet>"
    )
    p_corp_xlsx = _build_xlsx(tmp_path / "corp.xlsx", sheets={"S1": corp_sheet})
    with pytest.raises(ClinicalBoundaryViolationError):
        read_table_safe(p_corp_xlsx)
    _, _, corp_x_rows = read_table_safe(
        p_corp_xlsx, allow_corporate_rut_in_cols=("nombre_proveedor",)
    )
    assert corp_x_rows == [{"sku": "S1", "NombreProveedor": "MEDTECH 77.137.860-9"}]

    struct_phi_sheet = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>col_x</t></is></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>Ver Ficha Clínica 999</t></is></c></row>'
        "</sheetData></worksheet>"
    )
    p_struct_x = _build_xlsx(tmp_path / "struct_x.xlsx", sheets={"S1": struct_phi_sheet})
    with pytest.raises(ClinicalBoundaryViolationError):
        read_table_safe(p_struct_x, structural_cols=("sku", "monto"))

    # Overflow cells: non-empty clean -> ValueError; non-empty PHI -> ClinicalBoundaryViolationError; empty styled -> OK
    overflow_clean_sheet = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>sku</t></is></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>S1</t></is></c><c r="B2" t="inlineStr"><is><t>EXTRA</t></is></c></row>'
        "</sheetData></worksheet>"
    )
    p_ov_clean = _build_xlsx(tmp_path / "ov_clean.xlsx", sheets={"S1": overflow_clean_sheet})
    with pytest.raises(ValueError, match="Malformed XLSX row: extra columns beyond header"):
        read_table_safe(p_ov_clean)

    overflow_phi_sheet = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>sku</t></is></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>S1</t></is></c><c r="D2" t="inlineStr"><is><t>12.345.678-9</t></is></c></row>'
        "</sheetData></worksheet>"
    )
    p_ov_phi = _build_xlsx(tmp_path / "ov_phi.xlsx", sheets={"S1": overflow_phi_sheet})
    with pytest.raises(ClinicalBoundaryViolationError):
        read_table_safe(p_ov_phi)

    overflow_empty_styled_sheet = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>sku</t></is></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>S1</t></is></c><c r="Z2"/></row>'
        "</sheetData></worksheet>"
    )
    p_ov_empty = _build_xlsx(tmp_path / "ov_empty.xlsx", sheets={"S1": overflow_empty_styled_sheet})
    assert read_table_safe(p_ov_empty)[2] == [{"sku": "S1"}]

    # Zip/XML bomb: single member limit & cumulative limit
    big_sheet = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>sku</t></is></c></row>'
        + (" " * 4096)
        + "</sheetData></worksheet>"
    )
    p_bomb = _build_xlsx(tmp_path / "bomb.xlsx", sheets={"S1": big_sheet})
    monkeypatch.setattr(intake_mod, "_XLSX_MAX_MEMBER_BYTES", 2048)
    with pytest.raises(ValueError, match="XLSX XML member exceeds size limit"):
        read_table_safe(p_bomb)

    monkeypatch.setattr(intake_mod, "_XLSX_MAX_MEMBER_BYTES", 10000)
    monkeypatch.setattr(intake_mod, "_XLSX_MAX_TOTAL_BYTES", 2500)
    with pytest.raises(ValueError, match="XLSX cumulative XML size exceeds limit"):
        read_table_safe(p_bomb)

    # Excel OOXML maximum column boundary: XFD (16383) allowed; XFE (16384) rejected (AUD-005)
    monkeypatch.setattr(intake_mod, "_XLSX_MAX_MEMBER_BYTES", 50 * 1024 * 1024)
    monkeypatch.setattr(intake_mod, "_XLSX_MAX_TOTAL_BYTES", 100 * 1024 * 1024)
    xfd_sheet = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>sku</t></is></c>'
        '<c r="XFD1" t="inlineStr"><is><t>max_col</t></is></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>S1</t></is></c>'
        '<c r="XFD2" t="inlineStr"><is><t>OK_XFD</t></is></c></row>'
        "</sheetData></worksheet>"
    )
    p_xfd = _build_xlsx(tmp_path / "max_xfd.xlsx", sheets={"S1": xfd_sheet})
    _, xfd_headers, xfd_rows = read_table_safe(p_xfd)
    assert len(xfd_headers) == 16384
    assert xfd_headers[16383] == "max_col"
    assert xfd_rows == [{"sku": "S1", "max_col": "OK_XFD"}]

    xfe_sheet = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>sku</t></is></c>'
        '<c r="XFE1" t="inlineStr"><is><t>too_far</t></is></c></row>'
        "</sheetData></worksheet>"
    )
    p_xfe = _build_xlsx(tmp_path / "exceed_xfe.xlsx", sheets={"S1": xfe_sheet})
    with pytest.raises(ValueError, match=r"XLSX column index exceeds Excel maximum \(XFD\)"):
        read_table_safe(p_xfe)


# ---------------------------------------------------------------------------
# 4. Envelope, Integrity, Staging, and Gates
# ---------------------------------------------------------------------------


def test_envelope_signature_org_id_empty_chain_and_bool_seq() -> None:
    sig = inspect.signature(seal_event)
    assert list(sig.parameters.keys()) == ["event", "prev", "org_id"]
    assert sig.parameters["org_id"].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["org_id"].default is None

    e1 = seal_event({"kind": "seal", "payload": {"count": 10}}, None)
    assert "org_id" not in e1
    e2 = seal_event({"kind": "record", "payload": {"status": "ok"}}, e1)
    assert verify_chain([e1, e2]) == []

    # org_id included only when not None
    e_org = seal_event({"kind": "seal", "payload": {"count": 1}}, None, org_id="CLINICA_SUR")
    assert e_org["org_id"] == "CLINICA_SUR"
    assert verify_chain([e_org]) == []

    # Empty event chain MUST return error
    assert verify_chain([]) == ["Empty event chain"]

    # seq: True MUST be rejected even though True == 1 in Python
    bool_seq = copy.deepcopy(e1)
    bool_seq["seq"] = True
    errs_bool = verify_chain([bool_seq])
    assert any("expected int seq 1" in err for err in errs_bool)

    # Tamper detection
    bad = copy.deepcopy([e1, e2])
    bad[1]["payload"]["status"] = "tampered"
    errs = verify_chain(bad)
    assert any("mismatch" in err for err in errs)


def test_integrity_stale_and_drop_detectors() -> None:
    stale = detect_stale_nodes(["N1", "N2"], {"2026-09": {"N1", "N2"}, "2026-10": {"N1"}})
    assert len(stale) == 1
    assert stale[0]["node_id"] == "N2"
    assert stale[0]["alert"] == "STALE_NODE"

    drops = detect_capacity_drop_anomalies(
        {"N1": [("2026-08", Decimal("20")), ("2026-09", Decimal("16"))]},
        drop_threshold=Decimal("0.15"),
    )
    assert len(drops) == 1
    assert drops[0]["drop_pct"] == "20.00"
    assert drops[0]["alert"] == "ANOMALY_DROP"


def test_staging_draft_org_id_and_gates_hardening(tmp_path: Path) -> None:
    draft_no_org = build_safe_staging_draft(
        draft_type="TEST_ACTION",
        scope="UNIT_A",
        summary="Test read-only draft",
        action_payload={"qty": "10"},
        ttl_seconds=900,
    )
    assert "org_id" not in draft_no_org
    assert draft_no_org["mode"] == "READ_ONLY_DRAFT_NO_AUTOWRITE"
    assert draft_no_org["requires_human_signoff"] is True
    assert len(draft_no_org["canonical_sha256"]) == 64

    draft_with_org = build_safe_staging_draft(
        draft_type="TEST_ACTION",
        scope="UNIT_A",
        summary="Test read-only draft with org",
        action_payload={"qty": "10"},
        org_id="CLINICA_SUR",
    )
    assert draft_with_org["org_id"] == "CLINICA_SUR"
    assert len(draft_with_org["canonical_sha256"]) == 64

    f1 = tmp_path / "sample.csv"
    f1.write_text("col\n1\n", encoding="utf-8")
    seal = seal_inputs([f1])
    assert len(seal["inputs"]) == 1

    tracker = ROOT / "plantillas_operador" / "plantilla_tracker_validacion_14d_anon.csv"
    assert score_validation_gate(tracker, as_of="2026-12-01")["decision"] == "HOLD_PENDIENTE"
    assert score_validation_gate(tracker, as_of="2026-12-15")["decision"] == "FREEZE_SCOPE"

    # Compact ISO date "20261207" compared as date object (NOT string > "2026-12-14")
    res_compact = score_validation_gate(tracker, as_of="20261207", cutoff_date="2026-12-14")
    assert res_compact["decision"] == "HOLD_PENDIENTE"
    assert res_compact["as_of_date"] == "2026-12-07"
    assert res_compact["cutoff_date"] == "2026-12-14"

    # Invalid dates fail closed
    with pytest.raises(ValueError):
        score_validation_gate(tracker, as_of="2026-13-45")
    with pytest.raises(ValueError):
        score_validation_gate(tracker, as_of="2026-12-07", cutoff_date="not-a-date")

    # Semicolon tracker with accented "SÍ" and blank flag treated as False -> ADVANCE_STAGE_2
    semi_tracker = tmp_path / "semi_tracker.csv"
    semi_tracker.write_bytes(
        (
            "target_id;estado_envio;exhaust_pasivo_confirmado;csv_anon_recibido;veredicto_hostil_recibido\n"
            "C01;ENVIADO;SÍ;SÍ;\n"
            "C02;PENDIENTE;;NO;NO\n"
        ).encode("cp1252")
    )
    res_semi = score_validation_gate(semi_tracker, as_of="2026-12-05")
    assert res_semi["targets_total"] == 2
    assert res_semi["contacted"] == 1
    assert res_semi["passive_exhaust_confirmed"] == 1
    assert res_semi["csv_received"] == 1
    assert res_semi["verdicts_received"] == 0
    assert res_semi["qualified_passes"] == 1
    assert res_semi["decision"] == "ADVANCE_STAGE_2"

    # Comma tracker passing case
    passing_csv = tmp_path / "pass_tracker.csv"
    with tracker.open("r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
        fieldnames = list(rows[0].keys())
    rows[0]["estado_envio"] = "ENVIADO"
    rows[0]["exhaust_pasivo_confirmado"] = "SI"
    rows[0]["csv_anon_recibido"] = "SI"
    with passing_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    res_pass = score_validation_gate(passing_csv, as_of="2026-12-05")
    assert res_pass["qualified_passes"] == 1
    assert res_pass["decision"] == "ADVANCE_STAGE_2"

    # Gate blocks PHI inside tracker CSV
    phi_tracker = tmp_path / "phi_tracker.csv"
    phi_tracker.write_text(
        "target_id;estado_envio;exhaust_pasivo_confirmado;csv_anon_recibido;veredicto_hostil_recibido;notas\n"
        "C01;PENDIENTE;NO;NO;NO;12.345.678-9\n",
        encoding="utf-8",
    )
    with pytest.raises(ClinicalBoundaryViolationError):
        score_validation_gate(phi_tracker, as_of="2026-12-05")

    # CSV header PHI check
    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text("sku;rut_paciente\nA;12345678-9\n", encoding="utf-8")
    with pytest.raises(ClinicalBoundaryViolationError):
        read_csv_safe(bad_csv)


# ---------------------------------------------------------------------------
# 5. Sheet Listing & Header-Only Safe Intake (v0.6.0: AUD-002, AUD-004)
# ---------------------------------------------------------------------------


def test_list_xlsx_sheets_document_order_security_and_phi_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    minimal_sheet = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>sku</t></is></c></row>'
        "</sheetData></worksheet>"
    )
    # Non-alphabetical document order MUST be preserved verbatim (never sorted)
    ordered_xlsx = _build_xlsx(
        tmp_path / "ordered.xlsx",
        sheets={"Zebra": minimal_sheet, "Alpha": minimal_sheet, "Resumen": minimal_sheet},
    )
    assert list_xlsx_sheets(ordered_xlsx) == ["Zebra", "Alpha", "Resumen"]

    # Reject non-.xlsx extensions (.xlsm, .xls, .csv)
    for bad_name in ("macros.xlsm", "legacy.xls", "table.csv"):
        bad_file = tmp_path / bad_name
        bad_file.write_bytes(b"placeholder")
        with pytest.raises(ValueError, match="Unsupported or unsafe spreadsheet format"):
            list_xlsx_sheets(bad_file)

    # Reject disguised vbaProject.bin inside .xlsx
    vba_xlsx = _build_xlsx(
        tmp_path / "with_vba.xlsx",
        sheets={"Resumen": minimal_sheet},
        extra_members={"xl/vbaProject.bin": b"VBA"},
    )
    with pytest.raises(ValueError, match="Unsupported or unsafe spreadsheet format"):
        list_xlsx_sheets(vba_xlsx)

    # Reject <!DOCTYPE and <!ENTITY in xl/workbook.xml
    for bad_wb in (
        f'<?xml version="1.0"?><!DOCTYPE wb [<!ELEMENT wb ANY>]><workbook xmlns="{_NS_MAIN}" xmlns:r="{_NS_REL}"><sheets><sheet name="S1" sheetId="1" r:id="rId1"/></sheets></workbook>',
        f'<?xml version="1.0"?><!ENTITY xxe SYSTEM "file:///etc/passwd"><workbook xmlns="{_NS_MAIN}" xmlns:r="{_NS_REL}"><sheets><sheet name="S1" sheetId="1" r:id="rId1"/></sheets></workbook>',
    ):
        xxe_wb = _build_xlsx(
            tmp_path / "xxe_wb.xlsx",
            sheets={"S1": minimal_sheet},
            workbook_xml_override=bad_wb,
        )
        with pytest.raises(ValueError, match="Unsafe XML declaration"):
            list_xlsx_sheets(xxe_wb)

    # Enforce Zip/XML size limits on workbook.xml
    padded_wb = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<workbook xmlns="{_NS_MAIN}" xmlns:r="{_NS_REL}">'
        '<sheets><sheet name="S1" sheetId="1" r:id="rId1"/></sheets>'
        + (" " * 4096)
        + "</workbook>"
    )
    bomb_wb = _build_xlsx(
        tmp_path / "bomb_wb.xlsx",
        sheets={"S1": minimal_sheet},
        workbook_xml_override=padded_wb,
    )
    monkeypatch.setattr(intake_mod, "_XLSX_MAX_MEMBER_BYTES", 2048)
    with pytest.raises(ValueError, match="XLSX XML member exceeds size limit"):
        list_xlsx_sheets(bomb_wb)
    monkeypatch.setattr(intake_mod, "_XLSX_MAX_MEMBER_BYTES", 50 * 1024 * 1024)

    # Reject PHI / personal RUT in sheet names (fail-closed, sanitized error)
    for bad_sheet, secret in (
        ("Ficha_Clinica_12345678-9", "12345678-9"),
        ("PatientMRN", "PatientMRN"),
    ):
        phi_xlsx = _build_xlsx(
            tmp_path / f"phi_{secret.replace('-', '_')}.xlsx",
            sheets={"Resumen": minimal_sheet, bad_sheet: minimal_sheet},
        )
        with pytest.raises(ClinicalBoundaryViolationError) as exc_info:
            list_xlsx_sheets(phi_xlsx)
        assert secret not in str(exc_info.value)


def test_read_table_headers_safe_csv_xlsx_and_phi_guards(tmp_path: Path) -> None:
    # UTF-8 BOM CSV: reads headers only (does not fail on data row corporate RUT before profile resolves)
    utf8_csv = tmp_path / "utf8_bom.csv"
    utf8_csv.write_bytes(
        "\ufeffsku;NombreProveedor;monto\nS1;PROVEEDOR SPA 77.137.860-9;1000\n".encode("utf-8")
    )
    fmt_u, hdrs_u = read_table_headers_safe(utf8_csv)
    assert fmt_u == "csv"
    assert hdrs_u == ["sku", "NombreProveedor", "monto"]

    # cp1252 CSV with accents
    cp_csv = tmp_path / "cp1252.csv"
    cp_csv.write_bytes("código,descripción,precio_neto\nS1,Insumo,500\n".encode("cp1252"))
    fmt_c, hdrs_c = read_table_headers_safe(cp_csv)
    assert fmt_c == "csv"
    assert hdrs_c == ["código", "descripción", "precio_neto"]

    # CSV header PHI rejected
    phi_csv = tmp_path / "phi_hdr.csv"
    phi_csv.write_text("sku;Ficha Clínica\nS1;X\n", encoding="utf-8")
    with pytest.raises(ClinicalBoundaryViolationError) as exc_csv:
        read_table_headers_safe(phi_csv)
    assert "Ficha Clínica" not in str(exc_csv.value)

    # Unsupported extension rejected
    bad_ext = tmp_path / "legacy.xls"
    bad_ext.write_bytes(b"xls")
    with pytest.raises(ValueError, match="Unsupported or unsafe spreadsheet format"):
        read_table_headers_safe(bad_ext)

    # XLSX: leading empty row skipped, explicit sheet_name, stops at header row
    s1 = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>   </t></is></c></row>'
        '<row r="2">'
        '<c r="A2" t="inlineStr"><is><t>MATNR</t></is></c>'
        '<c r="B2" t="inlineStr"><is><t>LIFNR</t></is></c>'
        '<c r="C2" t="inlineStr"><is><t>NETPR</t></is></c>'
        "</row>"
        '<row r="3">'
        '<c r="A3" t="inlineStr"><is><t>S1</t></is></c>'
        '<c r="B3" t="inlineStr"><is><t>77.137.860-9</t></is></c>'
        '<c r="C3"><v>1500</v></c>'
        "</row>"
        "</sheetData></worksheet>"
    )
    s2 = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>codigo</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>precio_pactado</t></is></c></row>'
        "</sheetData></worksheet>"
    )
    ok_xlsx = _build_xlsx(tmp_path / "erp_sap.xlsx", sheets={"Compras": s1, "Convenio": s2})
    assert read_table_headers_safe(ok_xlsx) == ("xlsx", ["MATNR", "LIFNR", "NETPR"])
    assert read_table_headers_safe(ok_xlsx, sheet_name="Convenio") == (
        "xlsx",
        ["codigo", "precio_pactado"],
    )

    # XLSX rejects XFE column (> 16383)
    xfe_sheet = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1"><c r="XFE1" t="inlineStr"><is><t>too_far</t></is></c></row>'
        "</sheetData></worksheet>"
    )
    xfe_xlsx = _build_xlsx(tmp_path / "hdr_xfe.xlsx", sheets={"S1": xfe_sheet})
    with pytest.raises(ValueError, match=r"XLSX column index exceeds Excel maximum \(XFD\)"):
        read_table_headers_safe(xfe_xlsx)

    # XLSX rejects PHI in headers AND in any sheet name (even non-selected sheet)
    phi_hdr_sheet = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>PatientMRN</t></is></c></row>'
        "</sheetData></worksheet>"
    )
    p_phi_hdr = _build_xlsx(tmp_path / "x_phi_hdr.xlsx", sheets={"Datos": phi_hdr_sheet})
    with pytest.raises(ClinicalBoundaryViolationError):
        read_table_headers_safe(p_phi_hdr)

    p_phi_sheet = _build_xlsx(
        tmp_path / "x_phi_sheet.xlsx",
        sheets={"Compras": s1, "PatientMRN": s2},
    )
    with pytest.raises(ClinicalBoundaryViolationError):
        read_table_headers_safe(p_phi_sheet, sheet_name="Compras")


# ---------------------------------------------------------------------------
# 6. Pure-Stdlib OOXML .xlsx Writer & Formula Sanitizer (AUD-001, AUD-011, AUD-012)
# ---------------------------------------------------------------------------


def test_sanitize_spreadsheet_cell_control_chars_and_formula_neutralization() -> None:
    # Illegal XML 1.0 control chars MUST fail closed (never stripped silently)
    for bad_ctrl in ("\x00", "abc\x00def", "x\x07y", "x\x0by", "x\x0cy", "x\x1fy", "=1\x00"):
        with pytest.raises(ValueError, match="Illegal XML control character in spreadsheet cell"):
            sanitize_spreadsheet_cell(bad_ctrl)

    # Formula triggers neutralized with leading single quote
    assert sanitize_spreadsheet_cell("=SUM(A1)") == "'=SUM(A1)"
    assert sanitize_spreadsheet_cell("+cmd|' /C calc'!A0") == "'+cmd|' /C calc'!A0"
    assert sanitize_spreadsheet_cell("-1+1") == "'-1+1"
    assert sanitize_spreadsheet_cell("@foo") == "'@foo"
    assert sanitize_spreadsheet_cell("\n=CMD()") == "'\n=CMD()"
    assert sanitize_spreadsheet_cell("\t=1+1") == "'\t=1+1"
    assert sanitize_spreadsheet_cell("\r+2") == "'\r+2"
    assert sanitize_spreadsheet_cell("   =HYPERLINK(\"http://x\")") == "'   =HYPERLINK(\"http://x\")"

    # Safe text and empty string untouched; idempotent on already-quoted formula
    assert sanitize_spreadsheet_cell("") == ""
    assert sanitize_spreadsheet_cell("Normal SKU-001") == "Normal SKU-001"
    assert sanitize_spreadsheet_cell("'=SUM(A1)") == "'=SUM(A1)"


def test_write_xlsx_safe_round_trip_types_styles_and_determinism(tmp_path: Path) -> None:
    out_a = tmp_path / "wb_a.xlsx"
    out_b = tmp_path / "wb_b.xlsx"
    sheets = {
        "Resumen": (
            ["sku", "uf_price", "neg_dec", "neg_int", "big_int", "flag_t", "flag_f", "empty_col", "formula_txt"],
            [
                [
                    "SKU_1",
                    Decimal("12.455"),
                    Decimal("-12.455"),
                    -42,
                    10**100,
                    True,
                    False,
                    None,
                    "=SUM(A1)",
                ],
                [
                    "SKU_2",
                    Decimal("1.255"),
                    Decimal("0.00"),
                    0,
                    -999,
                    False,
                    True,
                    "",
                    "\n=CMD()",
                ],
            ],
        ),
        "Formulas_Header": (
            ["=BAD_HDR", "+PLUS_HDR", "-MINUS_HDR", "@AT_HDR"],
            [["+cmd", "-1+1", "@foo", "safe"]],
        ),
    }

    meta_a = write_xlsx_safe(out_a, sheets)
    meta_b = write_xlsx_safe(out_b, sheets)

    # Deterministic ZIP SHA-256 and artifact schema
    assert meta_a["schema"] == "valar-xlsx-artifact/1"
    assert meta_a["path"] == "wb_a.xlsx"
    assert meta_a["sheets_count"] == 2
    assert meta_a["rows_by_sheet"] == {"Resumen": 2, "Formulas_Header": 1}
    assert meta_a["sha256"] == meta_b["sha256"]
    assert meta_a["sha256"] == hashlib.sha256(out_a.read_bytes()).hexdigest()

    # Exact sheet order preserved
    assert list_xlsx_sheets(out_a) == ["Resumen", "Formulas_Header"]

    # Round-trip with read_table_safe: no 1000x corruption, bool != int, negative int/Decimal NOT prefixed with '
    fmt, headers, rows = read_table_safe(out_a, sheet_name="Resumen")
    assert fmt == "xlsx"
    assert headers == [
        "sku",
        "uf_price",
        "neg_dec",
        "neg_int",
        "big_int",
        "flag_t",
        "flag_f",
        "empty_col",
        "formula_txt",
    ]
    assert len(rows) == 2
    assert parse_decimal_strict(rows[0]["uf_price"]) == Decimal("12.455")
    assert parse_decimal_strict(rows[0]["neg_dec"]) == Decimal("-12.455")
    assert not rows[0]["neg_dec"].startswith("'")
    assert rows[0]["neg_int"] == "-42"
    assert parse_decimal_strict(rows[0]["big_int"]) == Decimal(10**100)
    assert rows[0]["flag_t"] == "TRUE"
    assert parse_bool_flag(rows[0]["flag_t"]) is True
    assert rows[0]["flag_f"] == "FALSE"
    assert parse_bool_flag(rows[0]["flag_f"]) is False
    assert rows[0]["empty_col"] == ""
    assert rows[0]["formula_txt"] == "'=SUM(A1)"
    assert rows[1]["formula_txt"] == "'\n=CMD()"

    # Formula neutralization in BOTH headers and str cells verified in round-trip
    _, f_headers, f_rows = read_table_safe(out_a, sheet_name="Formulas_Header")
    assert f_headers == ["'=BAD_HDR", "'+PLUS_HDR", "'-MINUS_HDR", "'@AT_HDR"]
    assert f_rows[0]["'=BAD_HDR"] == "'+cmd"
    assert f_rows[0]["'+PLUS_HDR"] == "'-1+1"
    assert f_rows[0]["'-MINUS_HDR"] == "'@foo"
    assert f_rows[0]["'@AT_HDR"] == "safe"

    # Desktop Excel OOXML package & minimal xl/styles.xml skeleton (AUD-011)
    with zipfile.ZipFile(out_a, "r") as zf:
        names = set(zf.namelist())
        assert {
            "[Content_Types].xml",
            "_rels/.rels",
            "xl/workbook.xml",
            "xl/_rels/workbook.xml.rels",
            "xl/styles.xml",
            "xl/worksheets/sheet1.xml",
            "xl/worksheets/sheet2.xml",
        }.issubset(names)
        for info in zf.infolist():
            assert info.date_time == (2026, 1, 1, 0, 0, 0)
            assert info.compress_type == zipfile.ZIP_DEFLATED

        wb_xml = zf.read("xl/workbook.xml").decode("utf-8")
        assert "date1904" not in wb_xml

        styles_root = ET.fromstring(zf.read("xl/styles.xml"))
        ns = {"s": _NS_MAIN}
        fonts = styles_root.find("s:fonts", ns)
        fills = styles_root.find("s:fills", ns)
        borders = styles_root.find("s:borders", ns)
        cell_style_xfs = styles_root.find("s:cellStyleXfs", ns)
        cell_xfs = styles_root.find("s:cellXfs", ns)
        assert fonts is not None and fonts.attrib.get("count") == "1"
        assert fills is not None and fills.attrib.get("count") == "2"
        pattern_types = [
            pf.attrib.get("patternType")
            for pf in fills.findall("s:fill/s:patternFill", ns)
        ]
        assert pattern_types == ["none", "gray125"]
        assert borders is not None and borders.attrib.get("count") == "1"
        assert cell_style_xfs is not None and cell_style_xfs.attrib.get("count") == "1"
        assert cell_xfs is not None and cell_xfs.attrib.get("count") == "1"
        xfs = cell_xfs.findall("s:xf", ns)
        assert len(xfs) == 1 and xfs[0].attrib.get("numFmtId") == "0"
        assert styles_root.find("s:numFmts", ns) is None

        # Verify bool cells are emitted with t="b" and ints/Decimals with t="n"
        s1_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        assert 't="b"><v>1</v>' in s1_xml
        assert 't="b"><v>0</v>' in s1_xml
        assert 't="n"><v>-42</v>' in s1_xml
        assert 't="n"><v>12.455</v>' in s1_xml


def test_write_xlsx_safe_rejections_and_zero_disk_residue(tmp_path: Path) -> None:
    # 1. Non-.xlsx extension rejected with zero file created
    bad_ext = tmp_path / "never_dir_ext" / "report.xlsm"
    with pytest.raises(ValueError, match=r"\.xlsx"):
        write_xlsx_safe(bad_ext, {"S1": (["col"], [["ok"]])})
    assert not bad_ext.parent.exists()

    # 2. Float rejected with DeterministicFloatError and zero residue
    bad_float = tmp_path / "never_dir_float" / "report.xlsx"
    with pytest.raises(DeterministicFloatError):
        write_xlsx_safe(bad_float, {"S1": (["col"], [[3.14]])})
    assert not bad_float.parent.exists()

    # 3. Decimal NaN / Inf / out-of-bounds and int > 10**100 rejected
    for bad_num in (Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity"), Decimal("1E+101"), 10**101, -(10**101)):
        p_num = tmp_path / "never_dir_num" / "report.xlsx"
        with pytest.raises(ValueError):
            write_xlsx_safe(p_num, {"S1": (["col"], [[bad_num]])})
        assert not p_num.parent.exists()

    # 4. Unsupported cell type rejected
    p_type = tmp_path / "never_dir_type" / "report.xlsx"
    with pytest.raises(ValueError, match="Unsupported XLSX cell type"):
        write_xlsx_safe(p_type, {"S1": (["col"], [[{"k": "v"}]])})
    assert not p_type.parent.exists()

    # 5. Duplicate headers rejected BOTH raw AND after sanitize_spreadsheet_cell (AUD-012)
    for dup_hdrs in (["sku", "SKU"], ["sku", " sku "], ["=A1", "'=A1"]):
        p_dup = tmp_path / "never_dir_dup" / "report.xlsx"
        with pytest.raises(ValueError, match="Duplicate XLSX header"):
            write_xlsx_safe(p_dup, {"S1": (dup_hdrs, [["a", "b"]])})
        assert not p_dup.parent.exists()

    # 6. Illegal XML control character rejected fail-closed in cell and header
    p_ctrl = tmp_path / "never_dir_ctrl" / "report.xlsx"
    with pytest.raises(ValueError, match="Illegal XML control character in spreadsheet cell"):
        write_xlsx_safe(p_ctrl, {"S1": (["col"], [["abc\x00def"]])})
    assert not p_ctrl.parent.exists()

    # 7. Sheet name validation: PHI ("PatientMRN", RUT), forbidden chars, > 31 chars, case-insensitive dup
    p_phi_sheet = tmp_path / "never_dir_phi_sheet" / "report.xlsx"
    with pytest.raises(ClinicalBoundaryViolationError) as exc_sheet:
        write_xlsx_safe(p_phi_sheet, {"PatientMRN": (["col"], [["ok"]])})
    assert "PatientMRN" not in str(exc_sheet.value)
    assert not p_phi_sheet.parent.exists()

    for bad_sheet_name in ("", "A" * 32, "Bad:Name", "Bad/Name", "'Leading", "Trailing'"):
        p_sname = tmp_path / "never_dir_sname" / "report.xlsx"
        with pytest.raises(ValueError):
            write_xlsx_safe(p_sname, {bad_sheet_name: (["col"], [["ok"]])})
        assert not p_sname.parent.exists()

    p_dup_sheet = tmp_path / "never_dir_dupsheet" / "report.xlsx"
    with pytest.raises(ValueError, match="Duplicate XLSX sheet name"):
        write_xlsx_safe(
            p_dup_sheet,
            {"Datos": (["col"], [["a"]]), "datos": (["col"], [["b"]])},
        )
    assert not p_dup_sheet.parent.exists()

    # 8. PHI in cell or header -> ClinicalBoundaryViolationError and ZERO directory/file on disk
    p_phi_cell = tmp_path / "never_dir_phi_cell" / "report.xlsx"
    with pytest.raises(ClinicalBoundaryViolationError) as exc_cell:
        write_xlsx_safe(p_phi_cell, {"Resumen": (["col"], [["Ingreso 12.345.678-9"]])})
    assert "12.345.678-9" not in str(exc_cell.value)
    assert not p_phi_cell.parent.exists()

    p_phi_hdr = tmp_path / "never_dir_phi_hdr" / "report.xlsx"
    with pytest.raises(ClinicalBoundaryViolationError):
        write_xlsx_safe(p_phi_hdr, {"Resumen": (["Ficha Clínica"], [["ok"]])})
    assert not p_phi_hdr.parent.exists()

    # 9. Row length mismatch rejected with zero residue
    p_len = tmp_path / "never_dir_len" / "report.xlsx"
    with pytest.raises(ValueError, match="row length"):
        write_xlsx_safe(p_len, {"Resumen": (["a", "b"], [["only_one"]])})
    assert not p_len.parent.exists()


# ---------------------------------------------------------------------------
# 7. Safe-Staging v0.6.0 & Chained Human Signoff (AUD-003, AUD-009)
# ---------------------------------------------------------------------------


def _build_signoff_chain(
    tmp_path: Path,
    drafts: list[dict],
    *,
    org_id: str | None = None,
    stream: str | None = "valar-test/audit",
    stem: str = "chain",
) -> tuple[Path, Path, dict]:
    bundle: dict = {
        "schema": "valar-safe-staging-bundle/1",
        "mode": "READ_ONLY_DRAFT_NO_AUTOWRITE",
        "drafts_count": len(drafts),
        "drafts": drafts,
    }
    if org_id is not None:
        bundle["org_id"] = org_id
    bundle["canonical_sha256"] = canonical_sha256(bundle)

    seal_item: dict = {"kind": "seal", "payload": {"inputs": []}}
    staging_item: dict = {"kind": "record", "module": "SAFE_STAGING", "payload": bundle}
    if stream is not None:
        seal_item["stream"] = stream
        staging_item["stream"] = stream

    ev1 = seal_event(seal_item, None, org_id=org_id)
    ev2 = seal_event(staging_item, ev1, org_id=org_id)

    events_path = tmp_path / f"{stem}_events.jsonl"
    drafts_path = tmp_path / f"{stem}_drafts.json"
    write_jsonl(events_path, [ev1, ev2])
    drafts_path.write_text(
        json.dumps(bundle, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return events_path, drafts_path, bundle


def test_staging_draft_id_expires_and_signoff_lifecycle(tmp_path: Path) -> None:
    assert VALID_SIGNOFF_DECISIONS == frozenset({"APPROVE", "REJECT", "DEFER"})

    t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
    t_offset = datetime(2026, 12, 8, 7, 0, 0, tzinfo=timezone(timedelta(hours=-3)))

    d1 = build_safe_staging_draft(
        draft_type="PRICE_DISPUTE",
        scope="UNIT_A/SKU_1",
        summary="Review unit price deviation",
        action_payload={"sku": "SKU_1", "delta_clp": "12000"},
        ttl_seconds=900,
        created_at_utc=t0,
    )
    d1_same = build_safe_staging_draft(
        draft_type="PRICE_DISPUTE",
        scope="UNIT_A/SKU_1",
        summary="Review unit price deviation",
        action_payload={"sku": "SKU_1", "delta_clp": "12000"},
        ttl_seconds=900,
        created_at_utc=t_offset,
    )
    assert d1["draft_id"].startswith("DRF-") and len(d1["draft_id"]) == 16
    assert d1["created_at_utc"] == "2026-12-08T10:00:00Z"
    assert d1["expires_at_utc"] == "2026-12-08T10:15:00Z"
    assert d1["draft_id"] == d1_same["draft_id"]
    assert d1["canonical_sha256"] == d1_same["canonical_sha256"]
    assert "org_id" not in d1

    # Naive created_at_utc rejected; PHI in caller draft_id rejected
    with pytest.raises(ValueError, match="created_at_utc must be timezone-aware"):
        build_safe_staging_draft(
            draft_type="T",
            scope="S",
            summary="M",
            action_payload={},
            created_at_utc=datetime(2026, 12, 8, 10, 0, 0),
        )
    with pytest.raises(ClinicalBoundaryViolationError):
        build_safe_staging_draft(
            draft_type="T",
            scope="S",
            summary="M",
            action_payload={},
            draft_id="DRF-12345678-9",
        )

    d2 = build_safe_staging_draft(
        draft_type="LOT_ACTION",
        scope="UNIT_B/SKU_2",
        summary="Review short-dated lot",
        action_payload={"sku": "SKU_2"},
        ttl_seconds=900,
        draft_id="DRF-CUSTOM-002",
        created_at_utc=t0,
    )
    d3 = build_safe_staging_draft(
        draft_type="LOT_ACTION",
        scope="UNIT_C/SKU_3",
        summary="Pending review item",
        action_payload={"sku": "SKU_3"},
        ttl_seconds=900,
        draft_id="DRF-CUSTOM-003",
        created_at_utc=t0,
    )
    d4 = build_safe_staging_draft(
        draft_type="LOT_ACTION",
        scope="UNIT_D/SKU_4",
        summary="Deferred review item",
        action_payload={"sku": "SKU_4"},
        ttl_seconds=900,
        draft_id="DRF-CUSTOM-004",
        created_at_utc=t0,
    )

    events_path, drafts_path, _ = _build_signoff_chain(tmp_path, [d1, d2, d3, d4])

    # 1. DEFER -> APPROVE within TTL succeeds + drafts_json verified + verify_chain == []
    r_defer = record_draft_signoff(
        events_path,
        draft_id=d1["draft_id"],
        decision="DEFER",
        actor_id="OPS_LEAD_01",
        reason="Pending finance review",
        as_of_utc=t0 + timedelta(minutes=5),
        drafts_json=drafts_path,
    )
    assert r_defer["decision"] == "DEFER"
    assert r_defer["expired_at_decision"] is False
    assert verify_chain(read_jsonl(events_path)) == []

    # Retrograde timestamp (< prior DEFER) MUST be rejected
    with pytest.raises(ValueError, match="precedes prior signoff event"):
        record_draft_signoff(
            events_path,
            draft_id=d1["draft_id"],
            decision="APPROVE",
            actor_id="OPS_LEAD_01",
            reason="Backdated approval",
            as_of_utc=t0 + timedelta(minutes=4),
        )

    # DEFER -> APPROVE within TTL succeeds
    r_approve = record_draft_signoff(
        events_path,
        draft_id=d1["draft_id"],
        decision="APPROVE",
        actor_id="CFO_01",
        reason="Approved after contract verification",
        as_of_utc=t0 + timedelta(minutes=10),
        drafts_json=drafts_path,
    )
    assert r_approve["decision"] == "APPROVE"
    assert r_approve["expired_at_decision"] is False
    assert r_approve["chain_valid"] is True
    assert verify_chain(read_jsonl(events_path)) == []

    # Duplicate / conflicting signoff after terminal decision blocked
    for follow_dec in ("APPROVE", "REJECT", "DEFER"):
        with pytest.raises(ValueError, match="already finalized with terminal decision"):
            record_draft_signoff(
                events_path,
                draft_id=d1["draft_id"],
                decision=follow_dec,
                actor_id="CFO_01",
                reason="Second attempt",
                as_of_utc=t0 + timedelta(minutes=11),
            )

    # 2. Expired draft: APPROVE blocked, REJECT allowed with expired_at_decision=True
    with pytest.raises(ValueError, match="Draft TTL expired: APPROVE blocked"):
        record_draft_signoff(
            events_path,
            draft_id="DRF-CUSTOM-002",
            decision="APPROVE",
            actor_id="CFO_01",
            reason="Late approval",
            as_of_utc=t0 + timedelta(minutes=16),
        )

    r_reject = record_draft_signoff(
        events_path,
        draft_id="DRF-CUSTOM-002",
        decision="REJECT",
        actor_id="CFO_01",
        reason="Rejected after TTL window",
        as_of_utc=t0 + timedelta(minutes=16),
    )
    assert r_reject["decision"] == "REJECT"
    assert r_reject["expired_at_decision"] is True
    chain_after_rej = read_jsonl(events_path)
    assert verify_chain(chain_after_rej) == []
    assert chain_after_rej[-1]["payload"]["expired_at_decision"] is True

    # Leave d4 DEFERRED and d3 PENDING/EXPIRED_PENDING
    record_draft_signoff(
        events_path,
        draft_id="DRF-CUSTOM-004",
        decision="DEFER",
        actor_id="OPS_02",
        reason="Hold for supplier quote",
        as_of_utc=t0 + timedelta(minutes=8),
    )

    # 3. summarize_draft_signoffs: before TTL (d3=PENDING) and after TTL (d3=EXPIRED_PENDING)
    sum_before = summarize_draft_signoffs(events_path, as_of_utc=t0 + timedelta(minutes=12))
    assert sum_before["total_drafts"] == 4
    assert sum(sum_before["status_counts"].values()) == 4
    assert sum_before["status_counts"] == {
        "PENDING": 1,
        "EXPIRED_PENDING": 0,
        "DEFERRED": 1,
        "APPROVED": 1,
        "REJECTED": 1,
    }

    sum_after = summarize_draft_signoffs(events_path, as_of_utc=t0 + timedelta(minutes=20))
    assert sum(sum_after["status_counts"].values()) == 4
    assert sum_after["status_counts"] == {
        "PENDING": 0,
        "EXPIRED_PENDING": 1,
        "DEFERRED": 1,
        "APPROVED": 1,
        "REJECTED": 1,
    }


def test_staging_signoff_security_tamper_legacy_org_and_stream_edge_cases(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
    d1 = build_safe_staging_draft(
        draft_type="ACTION_A",
        scope="UNIT_1",
        summary="Check item",
        action_payload={"qty": "5"},
        ttl_seconds=900,
        org_id="CLINICA_SUR",
        created_at_utc=t0,
    )
    events_path, drafts_path, bundle = _build_signoff_chain(
        tmp_path, [d1], org_id="CLINICA_SUR", stem="org"
    )

    # Naive as_of_utc rejected in both record_draft_signoff and summarize_draft_signoffs
    with pytest.raises(ValueError, match="as_of_utc must be timezone-aware"):
        record_draft_signoff(
            events_path,
            draft_id=d1["draft_id"],
            decision="APPROVE",
            actor_id="OPS_1",
            reason="ok",
            as_of_utc=datetime(2026, 12, 8, 10, 5, 0),
        )
    with pytest.raises(ValueError, match="as_of_utc must be timezone-aware"):
        summarize_draft_signoffs(events_path, as_of_utc=datetime(2026, 12, 8, 10, 5, 0))

    # Decision timestamp < created_dt rejected
    with pytest.raises(ValueError, match="precedes draft creation"):
        record_draft_signoff(
            events_path,
            draft_id=d1["draft_id"],
            decision="APPROVE",
            actor_id="OPS_1",
            reason="ok",
            as_of_utc=t0 - timedelta(seconds=1),
        )

    # PHI / personal RUT in actor_id, reason, or draft_id rejected with sanitized error
    for kw, secret in (
        ({"draft_id": d1["draft_id"], "actor_id": "12.345.678-9", "reason": "ok"}, "12.345.678-9"),
        ({"draft_id": d1["draft_id"], "actor_id": "OPS_1", "reason": "Ver Ficha Clínica 991"}, "991"),
        ({"draft_id": "DRF-mrn88421", "actor_id": "OPS_1", "reason": "ok"}, "88421"),
        ({"draft_id": "DRF-12345678-9", "actor_id": "OPS_1", "reason": "ok"}, "12345678-9"),
    ):
        with pytest.raises(ClinicalBoundaryViolationError) as exc_phi:
            record_draft_signoff(
                events_path,
                decision="APPROVE",
                as_of_utc=t0 + timedelta(minutes=2),
                **kw,
            )
        assert secret not in str(exc_phi.value)

    # Invalid decision, empty actor_id, empty reason rejected
    with pytest.raises(ValueError, match="Invalid signoff decision"):
        record_draft_signoff(
            events_path,
            draft_id=d1["draft_id"],
            decision="CANCEL",
            actor_id="OPS_1",
            reason="ok",
            as_of_utc=t0 + timedelta(minutes=2),
        )
    with pytest.raises(ValueError, match="actor_id must be a non-empty string"):
        record_draft_signoff(
            events_path,
            draft_id=d1["draft_id"],
            decision="APPROVE",
            actor_id="   ",
            reason="ok",
            as_of_utc=t0 + timedelta(minutes=2),
        )
    with pytest.raises(ValueError, match="reason must be a non-empty string"):
        record_draft_signoff(
            events_path,
            draft_id=d1["draft_id"],
            decision="APPROVE",
            actor_id="OPS_1",
            reason="   ",
            as_of_utc=t0 + timedelta(minutes=2),
        )

    # Tampered event chain rejected by both record_draft_signoff and summarize_draft_signoffs
    tampered_chain = copy.deepcopy(read_jsonl(events_path))
    tampered_chain[0]["payload"]["tampered"] = True
    tampered_chain_path = tmp_path / "tampered_chain.jsonl"
    tampered_chain_path.write_text(
        "\n".join(json.dumps(x) for x in tampered_chain) + "\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="Invalid event chain"):
        record_draft_signoff(
            tampered_chain_path,
            draft_id=d1["draft_id"],
            decision="APPROVE",
            actor_id="OPS_1",
            reason="ok",
            as_of_utc=t0 + timedelta(minutes=2),
        )
    with pytest.raises(ValueError, match="Invalid event chain"):
        summarize_draft_signoffs(tampered_chain_path, as_of_utc=t0 + timedelta(minutes=2))

    # Tampered drafts_json keeping old canonical_sha256 MUST fail closed (AUD-003)
    tampered_bundle = copy.deepcopy(bundle)
    tampered_bundle["drafts"][0]["summary"] = "TAMPERED SUMMARY"
    tampered_path = tmp_path / "tampered_drafts.json"
    tampered_path.write_text(json.dumps(tampered_bundle), encoding="utf-8")
    with pytest.raises(ValueError, match="drafts_json cryptographic integrity mismatch"):
        record_draft_signoff(
            events_path,
            draft_id=d1["draft_id"],
            decision="APPROVE",
            actor_id="OPS_1",
            reason="Verify tampered disk bundle",
            as_of_utc=t0 + timedelta(minutes=2),
            drafts_json=tampered_path,
        )

    # Tampered drafts_json with re-signed canonical_sha256 ALSO fails closed
    resigned_bundle = copy.deepcopy(tampered_bundle)
    resigned_bundle.pop("canonical_sha256")
    resigned_bundle["canonical_sha256"] = canonical_sha256(resigned_bundle)
    resigned_path = tmp_path / "resigned_drafts.json"
    resigned_path.write_text(json.dumps(resigned_bundle), encoding="utf-8")
    with pytest.raises(ValueError, match="drafts_json cryptographic integrity mismatch"):
        record_draft_signoff(
            events_path,
            draft_id=d1["draft_id"],
            decision="APPROVE",
            actor_id="OPS_1",
            reason="Verify re-signed tampered bundle",
            as_of_utc=t0 + timedelta(minutes=2),
            drafts_json=resigned_path,
        )

    # Matching org_id succeeds and propagates org_id to HUMAN_SIGNOFF
    receipt = record_draft_signoff(
        events_path,
        draft_id=d1["draft_id"],
        decision="APPROVE",
        actor_id="OPS_1",
        reason="Verified against sealed bundle",
        as_of_utc=t0 + timedelta(minutes=3),
        drafts_json=drafts_path,
    )
    assert receipt["org_id"] == "CLINICA_SUR"
    updated_org = read_jsonl(events_path)
    assert updated_org[-1]["org_id"] == "CLINICA_SUR"
    assert verify_chain(updated_org) == []

    # Inconsistent org_id between SAFE_STAGING, target draft, and chain tail rejected (AUD-009)
    mismatch_ev1 = seal_event({"kind": "seal", "stream": "s", "payload": {}}, None, org_id="ORG_A")
    mismatch_ev2 = seal_event(
        {"kind": "record", "stream": "s", "module": "SAFE_STAGING", "payload": bundle},
        mismatch_ev1,
        org_id="ORG_A",  # draft inside bundle has org_id="CLINICA_SUR"
    )
    mismatch_path = tmp_path / "org_mismatch.jsonl"
    write_jsonl(mismatch_path, [mismatch_ev1, mismatch_ev2])
    with pytest.raises(ValueError, match="Inconsistent org_id"):
        record_draft_signoff(
            mismatch_path,
            draft_id=d1["draft_id"],
            decision="APPROVE",
            actor_id="OPS_1",
            reason="Should fail org_id mismatch",
            as_of_utc=t0 + timedelta(minutes=2),
        )
    with pytest.raises(ValueError, match="Inconsistent org_id"):
        summarize_draft_signoffs(mismatch_path, as_of_utc=t0 + timedelta(minutes=2))

    tail_ev1 = seal_event({"kind": "seal", "stream": "s", "payload": {}}, None, org_id="CLINICA_SUR")
    tail_ev2 = seal_event(
        {"kind": "record", "stream": "s", "module": "SAFE_STAGING", "payload": bundle},
        tail_ev1,
        org_id="CLINICA_SUR",
    )
    tail_ev3 = seal_event(
        {"kind": "note", "stream": "s", "payload": {"k": "v"}},
        tail_ev2,
        org_id="OTHER_ORG",
    )
    tail_mismatch_path = tmp_path / "org_tail_mismatch.jsonl"
    write_jsonl(tail_mismatch_path, [tail_ev1, tail_ev2, tail_ev3])
    with pytest.raises(ValueError, match="Inconsistent org_id"):
        record_draft_signoff(
            tail_mismatch_path,
            draft_id=d1["draft_id"],
            decision="APPROVE",
            actor_id="OPS_1",
            reason="Should fail tail org_id mismatch",
            as_of_utc=t0 + timedelta(minutes=2),
        )
    with pytest.raises(ValueError, match="Inconsistent org_id"):
        summarize_draft_signoffs(tail_mismatch_path, as_of_utc=t0 + timedelta(minutes=2))

    # DEFER allowed on expired draft (expired_at_decision=True)
    exp_defer_events, _, _ = _build_signoff_chain(
        tmp_path, [d1], org_id="CLINICA_SUR", stem="exp_defer"
    )
    r_exp_defer = record_draft_signoff(
        exp_defer_events,
        draft_id=d1["draft_id"],
        decision="DEFER",
        actor_id="OPS_1",
        reason="Deferred post-expiry for double-pack review",
        as_of_utc=t0 + timedelta(minutes=25),
    )
    assert r_exp_defer["decision"] == "DEFER"
    assert r_exp_defer["expired_at_decision"] is True
    assert verify_chain(read_jsonl(exp_defer_events)) == []

    # Legacy v0.5.0 draft WITHOUT draft_id or expires_at_utc resolves deterministically (AUD-003)
    legacy_draft: dict = {
        "schema": "valar-safe-staging-draft/1",
        "mode": "READ_ONLY_DRAFT_NO_AUTOWRITE",
        "requires_human_signoff": True,
        "ttl_seconds": 600,
        "created_at_utc": "2026-12-08T10:00:00Z",
        "draft_type": "LEGACY_ACTION",
        "scope": "UNIT_L",
        "summary": "Legacy v0.5.0 draft without draft_id",
        "action_payload": {"sku": "SKU_OLD"},
        "human_boundary_notice": "READ ONLY",
    }
    legacy_draft["canonical_sha256"] = canonical_sha256(legacy_draft)
    expected_legacy_id = f"DRF-{legacy_draft['canonical_sha256'][:12]}"

    # Also test envelope WITHOUT "stream" key -> defaults safely to "valar-signoff/1" (AUD-009)
    legacy_events, _, _ = _build_signoff_chain(
        tmp_path, [legacy_draft], org_id=None, stream=None, stem="legacy"
    )
    leg_sum = summarize_draft_signoffs(legacy_events, as_of_utc=t0 + timedelta(minutes=5))
    assert leg_sum["drafts"][0]["draft_id"] == expected_legacy_id
    assert leg_sum["drafts"][0]["expires_at_utc"] == "2026-12-08T10:10:00Z"
    assert leg_sum["drafts"][0]["status"] == "PENDING"

    leg_rec = record_draft_signoff(
        legacy_events,
        draft_id=expected_legacy_id,
        decision="APPROVE",
        actor_id="LEGACY_APPROVER",
        reason="Signed legacy draft",
        as_of_utc=t0 + timedelta(minutes=5),
    )
    assert leg_rec["draft_id"] == expected_legacy_id
    leg_chain = read_jsonl(legacy_events)
    assert leg_chain[-1]["stream"] == "valar-signoff/1"
    assert "org_id" not in leg_chain[-1]
    assert verify_chain(leg_chain) == []

    # Reject 0 SAFE_STAGING envelopes
    zero_path = tmp_path / "zero_staging.jsonl"
    write_jsonl(zero_path, [seal_event({"kind": "seal", "payload": {}}, None)])
    with pytest.raises(ValueError, match="exactly 1 SAFE_STAGING envelope"):
        record_draft_signoff(
            zero_path,
            draft_id=expected_legacy_id,
            decision="APPROVE",
            actor_id="OPS_1",
            reason="ok",
            as_of_utc=t0 + timedelta(minutes=2),
        )

    # Reject 2 SAFE_STAGING envelopes
    d_plain = build_safe_staging_draft(
        draft_type="A", scope="S", summary="M", action_payload={}, created_at_utc=t0
    )
    b_plain = {"drafts": [d_plain]}
    b_plain["canonical_sha256"] = canonical_sha256(b_plain)
    e1 = seal_event({"kind": "record", "module": "SAFE_STAGING", "payload": b_plain}, None)
    e2 = seal_event({"kind": "record", "module": "SAFE_STAGING", "payload": b_plain}, e1)
    two_path = tmp_path / "two_staging.jsonl"
    write_jsonl(two_path, [e1, e2])
    with pytest.raises(ValueError, match="exactly 1 SAFE_STAGING envelope"):
        record_draft_signoff(
            two_path,
            draft_id=d_plain["draft_id"],
            decision="APPROVE",
            actor_id="OPS_1",
            reason="ok",
            as_of_utc=t0 + timedelta(minutes=2),
        )

    # Reject duplicate draft_id inside SAFE_STAGING bundle
    dup_events, _, _ = _build_signoff_chain(
        tmp_path, [d_plain, copy.deepcopy(d_plain)], stem="dup_did"
    )
    with pytest.raises(ValueError, match="Duplicate draft_id in SAFE_STAGING bundle"):
        record_draft_signoff(
            dup_events,
            draft_id=d_plain["draft_id"],
            decision="APPROVE",
            actor_id="OPS_1",
            reason="ok",
            as_of_utc=t0 + timedelta(minutes=2),
        )


def test_staging_aud201_subsecond_utc_alignment_and_roundtrip(tmp_path: Path) -> None:
    """AUD-201: Lossless sub-second ISO-8601 UTC serialization and TTL consistency."""
    t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
    tz_m3 = timezone(timedelta(hours=-3))
    t0_subsec_m3 = datetime(2026, 12, 8, 7, 0, 0, 500_000, tzinfo=tz_m3)

    # build_safe_staging_draft keeps .replace(microsecond=0) -> zero hash drift
    d_whole = build_safe_staging_draft(
        draft_type="ACTION_TTL",
        scope="UNIT_1",
        summary="Whole-second draft",
        action_payload={"qty": "1"},
        ttl_seconds=900,
        created_at_utc=t0,
    )
    d_subsec_input = build_safe_staging_draft(
        draft_type="ACTION_TTL",
        scope="UNIT_1",
        summary="Whole-second draft",
        action_payload={"qty": "1"},
        ttl_seconds=900,
        created_at_utc=t0_subsec_m3,
    )
    assert d_whole["created_at_utc"] == "2026-12-08T10:00:00Z"
    assert d_whole["expires_at_utc"] == "2026-12-08T10:15:00Z"
    assert d_whole["draft_id"] == d_subsec_input["draft_id"]
    assert d_whole["canonical_sha256"] == d_subsec_input["canonical_sha256"]

    expires_dt = t0 + timedelta(seconds=900)
    assert staging_mod._format_utc(expires_dt) == "2026-12-08T10:15:00Z"
    assert staging_mod._format_utc(expires_dt + timedelta(microseconds=1)) == "2026-12-08T10:15:00.000001Z"
    assert (
        staging_mod._format_utc(datetime(2026, 12, 8, 7, 15, 0, 500_000, tzinfo=tz_m3))
        == "2026-12-08T10:15:00.500000Z"
    )
    assert staging_mod._parse_iso_utc(
        staging_mod._format_utc(expires_dt + timedelta(microseconds=500_000)),
        "rt",
    ) == expires_dt + timedelta(microseconds=500_000)

    drafts = [
        build_safe_staging_draft(
            draft_type="ACTION_TTL",
            scope=f"UNIT_{i}",
            summary=f"Draft {i}",
            action_payload={"idx": i},
            ttl_seconds=900,
            draft_id=f"DRF-AUD201-{i:02d}",
            created_at_utc=t0,
        )
        for i in range(1, 8)
    ]
    events_path, _, _ = _build_signoff_chain(tmp_path, drafts, stem="aud201")

    # 1. Naive as_of_utc rejected in both record_draft_signoff and summarize_draft_signoffs
    with pytest.raises(ValueError, match="as_of_utc must be timezone-aware"):
        record_draft_signoff(
            events_path,
            draft_id="DRF-AUD201-01",
            decision="APPROVE",
            actor_id="OPS_1",
            reason="Naive timestamp",
            as_of_utc=datetime(2026, 12, 8, 10, 15, 0, 500_000),
        )
    with pytest.raises(ValueError, match="as_of_utc must be timezone-aware"):
        summarize_draft_signoffs(
            events_path,
            as_of_utc=datetime(2026, 12, 8, 10, 15, 0, 500_000),
        )

    # 2. Exact boundary (0us past expires_dt): APPROVE allowed, whole-second format, expired=False
    sum_exact = summarize_draft_signoffs(events_path, as_of_utc=expires_dt)
    assert sum_exact["as_of_utc"] == "2026-12-08T10:15:00Z"
    assert sum_exact["status_counts"]["PENDING"] == 7
    assert sum_exact["status_counts"]["EXPIRED_PENDING"] == 0
    assert all(d["expired"] is False for d in sum_exact["drafts"])

    rec_exact = record_draft_signoff(
        events_path,
        draft_id="DRF-AUD201-01",
        decision="APPROVE",
        actor_id="OPS_1",
        reason="Exact TTL boundary",
        as_of_utc=expires_dt,
    )
    assert rec_exact["decided_at_utc"] == "2026-12-08T10:15:00Z"
    assert rec_exact["expired_at_decision"] is False

    # 3. +1us past expires_dt: APPROVE blocked; REJECT succeeds with .000001Z and expired_at_decision=True
    t_plus_1us = expires_dt + timedelta(microseconds=1)
    before_bytes = events_path.read_bytes()
    with pytest.raises(ValueError, match="Draft TTL expired: APPROVE blocked"):
        record_draft_signoff(
            events_path,
            draft_id="DRF-AUD201-02",
            decision="APPROVE",
            actor_id="OPS_1",
            reason="One microsecond late",
            as_of_utc=t_plus_1us,
        )
    assert events_path.read_bytes() == before_bytes

    rec_1us = record_draft_signoff(
        events_path,
        draft_id="DRF-AUD201-02",
        decision="REJECT",
        actor_id="OPS_1",
        reason="Rejected at +1us",
        as_of_utc=t_plus_1us,
    )
    assert rec_1us["decided_at_utc"] == "2026-12-08T10:15:00.000001Z"
    assert rec_1us["expired_at_decision"] is True
    chain_1us = read_jsonl(events_path)
    assert verify_chain(chain_1us) == []
    assert staging_mod._parse_iso_utc(chain_1us[-1]["payload"]["decided_at_utc"], "d") > (
        staging_mod._parse_iso_utc(chain_1us[-1]["payload"]["draft_expires_at_utc"], "e")
    )

    # 4. -03:00 offset with +500ms past expires_dt: APPROVE blocked; REJECT & DEFER emit .500000Z + round-trip
    t_plus_500ms_m3 = datetime(2026, 12, 8, 7, 15, 0, 500_000, tzinfo=tz_m3)
    before_bytes = events_path.read_bytes()
    with pytest.raises(ValueError, match="Draft TTL expired: APPROVE blocked"):
        record_draft_signoff(
            events_path,
            draft_id="DRF-AUD201-03",
            decision="APPROVE",
            actor_id="OPS_1",
            reason="500ms late in -03:00",
            as_of_utc=t_plus_500ms_m3,
        )
    assert events_path.read_bytes() == before_bytes

    rec_rej_500 = record_draft_signoff(
        events_path,
        draft_id="DRF-AUD201-03",
        decision="REJECT",
        actor_id="OPS_1",
        reason="Rejected at +500ms (-03:00)",
        as_of_utc=t_plus_500ms_m3,
    )
    assert rec_rej_500["decided_at_utc"] == "2026-12-08T10:15:00.500000Z"
    assert rec_rej_500["expired_at_decision"] is True

    rec_def_500 = record_draft_signoff(
        events_path,
        draft_id="DRF-AUD201-04",
        decision="DEFER",
        actor_id="OPS_1",
        reason="Deferred at +500ms (-03:00)",
        as_of_utc=t_plus_500ms_m3,
    )
    assert rec_def_500["decided_at_utc"] == "2026-12-08T10:15:00.500000Z"
    assert rec_def_500["expired_at_decision"] is True
    chain_500 = read_jsonl(events_path)
    assert verify_chain(chain_500) == []
    for env in chain_500[-2:]:
        sp = env["payload"]
        assert sp["decided_at_utc"] == "2026-12-08T10:15:00.500000Z"
        assert sp["expired_at_decision"] is True
        assert staging_mod._parse_iso_utc(sp["decided_at_utc"], "d") > staging_mod._parse_iso_utc(
            sp["draft_expires_at_utc"], "e"
        )

    # 5. +1s whole-second omits .000000
    t_plus_1s = expires_dt + timedelta(seconds=1)
    rec_1s = record_draft_signoff(
        events_path,
        draft_id="DRF-AUD201-05",
        decision="REJECT",
        actor_id="OPS_1",
        reason="Rejected at +1s whole second",
        as_of_utc=t_plus_1s,
    )
    assert rec_1s["decided_at_utc"] == "2026-12-08T10:15:01Z"
    assert rec_1s["expired_at_decision"] is True

    # 6. Sub-second monotonicity within same second: +800ms -> +200ms rejected; +800ms (==) & +900ms accepted
    t_base = t0 + timedelta(minutes=5)
    r_800 = record_draft_signoff(
        events_path,
        draft_id="DRF-AUD201-06",
        decision="DEFER",
        actor_id="OPS_1",
        reason="Defer at +800ms",
        as_of_utc=t_base + timedelta(microseconds=800_000),
    )
    assert r_800["decided_at_utc"] == "2026-12-08T10:05:00.800000Z"

    before_bytes = events_path.read_bytes()
    with pytest.raises(ValueError, match="precedes prior signoff event"):
        record_draft_signoff(
            events_path,
            draft_id="DRF-AUD201-06",
            decision="APPROVE",
            actor_id="OPS_1",
            reason="Retrograde +200ms",
            as_of_utc=t_base + timedelta(microseconds=200_000),
        )
    assert events_path.read_bytes() == before_bytes

    r_eq = record_draft_signoff(
        events_path,
        draft_id="DRF-AUD201-06",
        decision="DEFER",
        actor_id="OPS_1",
        reason="Equal timestamp +800ms allowed",
        as_of_utc=t_base + timedelta(microseconds=800_000),
    )
    assert r_eq["decided_at_utc"] == "2026-12-08T10:05:00.800000Z"

    r_900 = record_draft_signoff(
        events_path,
        draft_id="DRF-AUD201-06",
        decision="APPROVE",
        actor_id="OPS_1",
        reason="Approve at +900ms",
        as_of_utc=t_base + timedelta(microseconds=900_000),
    )
    assert r_900["decided_at_utc"] == "2026-12-08T10:05:00.900000Z"
    assert r_900["expired_at_decision"] is False

    # 7. summarize_draft_signoffs parity across +1us, -03:00 +500ms, and +1s
    for ref_dt, expected_str in (
        (t_plus_1us, "2026-12-08T10:15:00.000001Z"),
        (t_plus_500ms_m3, "2026-12-08T10:15:00.500000Z"),
        (t_plus_1s, "2026-12-08T10:15:01Z"),
    ):
        summary = summarize_draft_signoffs(events_path, as_of_utc=ref_dt)
        assert summary["as_of_utc"] == expected_str
        parsed_as_of = staging_mod._parse_iso_utc(summary["as_of_utc"], "as_of")
        assert parsed_as_of == ref_dt.astimezone(timezone.utc)
        assert summary["status_counts"] == {
            "PENDING": 0,
            "EXPIRED_PENDING": 1,
            "DEFERRED": 1,
            "APPROVED": 2,
            "REJECTED": 3,
        }
        by_id = {d["draft_id"]: d for d in summary["drafts"]}
        for d in summary["drafts"]:
            parsed_exp = staging_mod._parse_iso_utc(d["expires_at_utc"], "exp")
            assert d["expired"] is (parsed_as_of > parsed_exp)
        assert by_id["DRF-AUD201-02"]["last_decided_at_utc"] == "2026-12-08T10:15:00.000001Z"
        assert by_id["DRF-AUD201-03"]["last_decided_at_utc"] == "2026-12-08T10:15:00.500000Z"
        assert by_id["DRF-AUD201-04"]["last_decided_at_utc"] == "2026-12-08T10:15:00.500000Z"
        assert by_id["DRF-AUD201-05"]["last_decided_at_utc"] == "2026-12-08T10:15:01Z"
        assert by_id["DRF-AUD201-06"]["last_decided_at_utc"] == "2026-12-08T10:05:00.900000Z"
        assert by_id["DRF-AUD201-07"]["status"] == "EXPIRED_PENDING"


def test_staging_aud202_aud306_semantic_chain_validation(tmp_path: Path) -> None:
    """AUD-202 + AUD-306: Reject semantically tampered external chains even when verify_chain == []."""
    t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc)
    expires_dt = t0 + timedelta(seconds=900)

    def _make_draft(did: str, *, org_id: str | None = "CLINICA_SUR") -> dict:
        return build_safe_staging_draft(
            draft_type="DISPUTE_ACTION",
            scope=f"UNIT/{did}",
            summary=f"Summary {did}",
            action_payload={"id": did},
            ttl_seconds=900,
            org_id=org_id,
            draft_id=did,
            created_at_utc=t0,
        )

    def _make_signoff_payload(
        draft: dict,
        *,
        decision: str = "DEFER",
        actor_id: object = "OPS_1",
        reason: object = "Reviewed",
        decided_at_utc: str = "2026-12-08T10:05:00Z",
        expired_at_decision: object = False,
        org_id: str | None = "CLINICA_SUR",
        draft_sha: object | None = None,
        include_expired_key: bool = True,
        include_org_key: bool = True,
        include_sha_key: bool = True,
    ) -> dict:
        payload: dict = {
            "schema": "valar-human-signoff/1",
            "mode": "READ_ONLY_HUMAN_SIGNOFF_NO_AUTOWRITE",
            "draft_id": draft["draft_id"],
            "draft_type": draft["draft_type"],
            "decision": decision,
            "actor_id": actor_id,
            "reason": reason,
            "decided_at_utc": decided_at_utc,
            "draft_created_at_utc": draft["created_at_utc"],
            "draft_expires_at_utc": draft["expires_at_utc"],
        }
        if include_sha_key:
            payload["draft_canonical_sha256"] = (
                draft["canonical_sha256"] if draft_sha is None else draft_sha
            )
        if include_expired_key:
            payload["expired_at_decision"] = expired_at_decision
        if include_org_key and org_id is not None:
            payload["org_id"] = org_id
        return payload

    def _write_and_assert_rejected(
        name: str,
        chain: list[dict],
        *,
        target_draft_id: str,
        match: str,
    ) -> None:
        assert verify_chain(chain) == []
        path = tmp_path / f"{name}.jsonl"
        write_jsonl(path, chain)
        before_bytes = path.read_bytes()
        with pytest.raises(ValueError, match=match):
            record_draft_signoff(
                path,
                draft_id=target_draft_id,
                decision="DEFER",
                actor_id="OPS_CHECK",
                reason="Check fail-closed",
                as_of_utc=t0 + timedelta(minutes=10),
            )
        assert path.read_bytes() == before_bytes
        with pytest.raises(ValueError, match=match):
            summarize_draft_signoffs(path, as_of_utc=t0 + timedelta(minutes=10))

    d1 = _make_draft("DRF-SEC-01", org_id="CLINICA_SUR")
    d2 = _make_draft("DRF-SEC-02", org_id="CLINICA_SUR")
    d3 = _make_draft("DRF-SEC-03", org_id="CLINICA_SUR")

    def _base_chain(
        drafts: list[dict] | None = None,
        *,
        env_org: object = "CLINICA_SUR",
        bundle_org: object = "CLINICA_SUR",
        include_bundle_org: bool = True,
    ) -> list[dict]:
        chosen = drafts if drafts is not None else [d1, d2]
        bundle: dict = {
            "schema": "valar-safe-staging-bundle/1",
            "mode": "READ_ONLY_DRAFT_NO_AUTOWRITE",
            "drafts_count": len(chosen),
            "drafts": chosen,
        }
        if include_bundle_org and bundle_org is not None:
            bundle["org_id"] = bundle_org
        bundle["canonical_sha256"] = canonical_sha256(bundle)
        ev1 = seal_event({"kind": "seal", "stream": "s", "payload": {}}, None, org_id=env_org)  # type: ignore[arg-type]
        ev2 = seal_event(
            {"kind": "record", "stream": "s", "module": "SAFE_STAGING", "payload": bundle},
            ev1,
            org_id=env_org,  # type: ignore[arg-type]
        )
        return [ev1, ev2]

    def _append_signoff(
        chain: list[dict],
        payload: dict,
        *,
        env_org: str | None = "CLINICA_SUR",
    ) -> list[dict]:
        ev = seal_event(
            {"kind": "decision", "stream": "s", "module": "HUMAN_SIGNOFF", "payload": payload},
            chain[-1],
            org_id=env_org,
        )
        return [*chain, ev]

    # (a) draft_canonical_sha256 altered / missing / non-string
    for case_name, kw in (
        ("bad_sha_hex", {"draft_sha": "0" * 64}),
        ("missing_sha", {"include_sha_key": False}),
        ("non_str_sha", {"draft_sha": 12345}),
    ):
        chain = _append_signoff(_base_chain(), _make_signoff_payload(d1, **kw))
        _write_and_assert_rejected(
            case_name,
            chain,
            target_draft_id="DRF-SEC-02",
            match="HUMAN_SIGNOFF draft_canonical_sha256 mismatch",
        )

    # (b) Post-terminal HUMAN_SIGNOFF after APPROVE or REJECT
    for first_dec, second_dec in (
        ("APPROVE", "DEFER"),
        ("APPROVE", "REJECT"),
        ("REJECT", "APPROVE"),
        ("REJECT", "DEFER"),
    ):
        c1 = _append_signoff(
            _base_chain(),
            _make_signoff_payload(
                d1, decision=first_dec, decided_at_utc="2026-12-08T10:04:00Z", expired_at_decision=False
            ),
        )
        c2 = _append_signoff(
            c1,
            _make_signoff_payload(
                d1, decision=second_dec, decided_at_utc="2026-12-08T10:05:00Z", expired_at_decision=False
            ),
        )
        _write_and_assert_rejected(
            f"post_terminal_{first_dec}_{second_dec}",
            c2,
            target_draft_id="DRF-SEC-02",
            match="HUMAN_SIGNOFF event follows terminal signoff decision",
        )

    # (c) External expired APPROVE (+1us and +60s)
    for cname, ts in (
        ("ext_expired_approve_1us", "2026-12-08T10:15:00.000001Z"),
        ("ext_expired_approve_60s", "2026-12-08T10:16:00Z"),
    ):
        c_exp = _append_signoff(
            _base_chain(),
            _make_signoff_payload(
                d1, decision="APPROVE", decided_at_utc=ts, expired_at_decision=True
            ),
        )
        _write_and_assert_rejected(
            cname,
            c_exp,
            target_draft_id="DRF-SEC-02",
            match="HUMAN_SIGNOFF APPROVE exceeds draft TTL",
        )

    # (d) expired_at_decision missing, inverted, or non-bool (including int 0/1 trap)
    for cname, kw in (
        ("exp_flag_missing", {"include_expired_key": False}),
        (
            "exp_flag_inverted_true_before_ttl",
            {"decision": "DEFER", "decided_at_utc": "2026-12-08T10:05:00Z", "expired_at_decision": True},
        ),
        (
            "exp_flag_inverted_false_after_ttl",
            {"decision": "REJECT", "decided_at_utc": "2026-12-08T10:15:00.500000Z", "expired_at_decision": False},
        ),
        (
            "exp_flag_int_zero",
            {"decision": "DEFER", "decided_at_utc": "2026-12-08T10:05:00Z", "expired_at_decision": 0},
        ),
        (
            "exp_flag_int_one",
            {"decision": "REJECT", "decided_at_utc": "2026-12-08T10:16:00Z", "expired_at_decision": 1},
        ),
        (
            "exp_flag_str_false",
            {"decision": "DEFER", "decided_at_utc": "2026-12-08T10:05:00Z", "expired_at_decision": "false"},
        ),
    ):
        c_flag = _append_signoff(_base_chain(), _make_signoff_payload(d1, **kw))
        _write_and_assert_rejected(
            cname,
            c_flag,
            target_draft_id="DRF-SEC-02",
            match="HUMAN_SIGNOFF expired_at_decision mismatch",
        )

    # (e) Retrograde timestamps: < created_dt and < prior signoff on same draft_id
    c_before_created = _append_signoff(
        _base_chain(),
        _make_signoff_payload(
            d1,
            decision="DEFER",
            decided_at_utc="2026-12-08T09:59:59.999999Z",
            expired_at_decision=False,
        ),
    )
    _write_and_assert_rejected(
        "retro_before_created",
        c_before_created,
        target_draft_id="DRF-SEC-02",
        match="HUMAN_SIGNOFF decided_at_utc precedes draft creation",
    )

    c_d1_p1 = _append_signoff(
        _base_chain(),
        _make_signoff_payload(
            d1,
            decision="DEFER",
            decided_at_utc="2026-12-08T10:05:00.500000Z",
            expired_at_decision=False,
        ),
    )
    c_d1_retro = _append_signoff(
        c_d1_p1,
        _make_signoff_payload(
            d1,
            decision="APPROVE",
            decided_at_utc="2026-12-08T10:05:00.100000Z",
            expired_at_decision=False,
        ),
    )
    _write_and_assert_rejected(
        "retro_before_prior",
        c_d1_retro,
        target_draft_id="DRF-SEC-02",
        match="HUMAN_SIGNOFF decided_at_utc precedes prior signoff event",
    )

    # (f) org_id validation: invalid type/blank, bundle mismatch, non-target draft mismatch,
    #     HUMAN_SIGNOFF envelope/payload mismatch, non-tenant injection, and chain tail mismatch
    for cname, bad_org in (
        ("invalid_org_empty", ""),
        ("invalid_org_spaces", "   "),
        ("invalid_org_int", 123),
        ("invalid_org_bool", True),
    ):
        d_plain = _make_draft("DRF-BAD-ORG", org_id=None)
        c_bad_org = _base_chain([d_plain], env_org=bad_org, bundle_org=None, include_bundle_org=False)
        _write_and_assert_rejected(
            cname,
            c_bad_org,
            target_draft_id="DRF-BAD-ORG",
            match="Invalid org_id type in event chain",
        )

    # Bundle org_id diverges from SAFE_STAGING envelope & drafts
    c_bundle_org_mismatch = _base_chain([d1, d2], env_org="CLINICA_SUR", bundle_org="OTHER_ORG")
    _write_and_assert_rejected(
        "org_bundle_mismatch",
        c_bundle_org_mismatch,
        target_draft_id="DRF-SEC-01",
        match="Inconsistent org_id across SAFE_STAGING envelope, bundle, draft, and chain tail",
    )

    # Non-target draft inside bundle has mismatched org_id (signing d1 must STILL fail)
    d2_other_org = _make_draft("DRF-SEC-OTHER", org_id="OTHER_ORG")
    c_draft_org_mismatch = _base_chain([d1, d2_other_org], env_org="CLINICA_SUR", bundle_org="CLINICA_SUR")
    _write_and_assert_rejected(
        "org_other_draft_mismatch",
        c_draft_org_mismatch,
        target_draft_id="DRF-SEC-01",
        match="Inconsistent org_id across SAFE_STAGING envelope, bundle, draft, and chain tail",
    )

    # HUMAN_SIGNOFF envelope org_id mismatch
    c_hs_env_org = _append_signoff(
        _base_chain(),
        _make_signoff_payload(d1, org_id="CLINICA_SUR"),
        env_org="OTHER_ORG",
    )
    _write_and_assert_rejected(
        "org_hs_env_mismatch",
        c_hs_env_org,
        target_draft_id="DRF-SEC-02",
        match="Inconsistent org_id in HUMAN_SIGNOFF envelope",
    )

    # HUMAN_SIGNOFF payload org_id mismatch and missing payload org_id
    c_hs_sp_org = _append_signoff(
        _base_chain(),
        _make_signoff_payload(d1, org_id="OTHER_ORG"),
        env_org="CLINICA_SUR",
    )
    _write_and_assert_rejected(
        "org_hs_payload_mismatch",
        c_hs_sp_org,
        target_draft_id="DRF-SEC-02",
        match="Inconsistent org_id in HUMAN_SIGNOFF envelope",
    )

    c_hs_sp_missing_org = _append_signoff(
        _base_chain(),
        _make_signoff_payload(d1, include_org_key=False),
        env_org="CLINICA_SUR",
    )
    _write_and_assert_rejected(
        "org_hs_payload_missing",
        c_hs_sp_missing_org,
        target_draft_id="DRF-SEC-02",
        match="Inconsistent org_id in HUMAN_SIGNOFF envelope",
    )

    # Non-tenant chain with injected org_id on HUMAN_SIGNOFF
    d_noorg = _make_draft("DRF-NOORG-01", org_id=None)
    c_noorg = _base_chain([d_noorg], env_org=None, bundle_org=None, include_bundle_org=False)
    c_noorg_injected = _append_signoff(
        c_noorg,
        _make_signoff_payload(d_noorg, org_id="INJECTED_ORG"),
        env_org=None,
    )
    _write_and_assert_rejected(
        "org_hs_noorg_injected",
        c_noorg_injected,
        target_draft_id="DRF-NOORG-01",
        match="Inconsistent org_id in HUMAN_SIGNOFF envelope",
    )

    # Chain tail non-signoff envelope org_id mismatch
    c_base = _base_chain()
    ev_tail = seal_event({"kind": "note", "stream": "s", "payload": {"k": "v"}}, c_base[-1], org_id="TAIL_ORG")
    _write_and_assert_rejected(
        "org_chain_tail_mismatch",
        [*c_base, ev_tail],
        target_draft_id="DRF-SEC-01",
        match="Inconsistent org_id across SAFE_STAGING envelope, bundle, draft, and chain tail",
    )

    # (g) Whitespace / empty / non-string actor_id or reason in external HUMAN_SIGNOFF
    for cname, kw in (
        ("ws_actor", {"actor_id": "   "}),
        ("empty_actor", {"actor_id": ""}),
        ("non_str_actor", {"actor_id": 99}),
        ("ws_reason", {"reason": "   "}),
        ("empty_reason", {"reason": ""}),
        ("non_str_reason", {"reason": None}),
    ):
        c_ar = _append_signoff(_base_chain(), _make_signoff_payload(d1, **kw))
        _write_and_assert_rejected(
            cname,
            c_ar,
            target_draft_id="DRF-SEC-02",
            match="HUMAN_SIGNOFF actor_id and reason must be non-empty strings",
        )

    # (h) Valid interleaved multi-draft timestamps (and == boundary) MUST STILL PASS
    c_inter = _base_chain([d1, d2, d3], env_org="CLINICA_SUR", bundle_org="CLINICA_SUR")
    # d1 at T+10m, then d2 at T+3m (earlier than d1), then d1 at T+10m (==), then d2 at T+4m
    c_inter = _append_signoff(
        c_inter,
        _make_signoff_payload(
            d1, decision="DEFER", decided_at_utc="2026-12-08T10:10:00Z", expired_at_decision=False
        ),
    )
    c_inter = _append_signoff(
        c_inter,
        _make_signoff_payload(
            d2, decision="DEFER", decided_at_utc="2026-12-08T10:03:00Z", expired_at_decision=False
        ),
    )
    c_inter = _append_signoff(
        c_inter,
        _make_signoff_payload(
            d1, decision="APPROVE", decided_at_utc="2026-12-08T10:10:00Z", expired_at_decision=False
        ),
    )
    c_inter = _append_signoff(
        c_inter,
        _make_signoff_payload(
            d2, decision="REJECT", decided_at_utc="2026-12-08T10:04:00Z", expired_at_decision=False
        ),
    )
    inter_path = tmp_path / "interleaved_ok.jsonl"
    write_jsonl(inter_path, c_inter)
    assert verify_chain(read_jsonl(inter_path)) == []

    sum_inter = summarize_draft_signoffs(inter_path, as_of_utc=expires_dt)
    assert sum_inter["org_id"] == "CLINICA_SUR"
    assert sum_inter["status_counts"] == {
        "PENDING": 1,
        "EXPIRED_PENDING": 0,
        "DEFERRED": 0,
        "APPROVED": 1,
        "REJECTED": 1,
    }

    # Signing d3 at T+0 (exact created_dt, earlier than d1/d2) MUST succeed
    rec_d3 = record_draft_signoff(
        inter_path,
        draft_id="DRF-SEC-03",
        decision="APPROVE",
        actor_id="CFO_01",
        reason="Independent draft signed at creation boundary",
        as_of_utc=t0,
    )
    assert rec_d3["decision"] == "APPROVE"
    assert rec_d3["decided_at_utc"] == "2026-12-08T10:00:00Z"
    assert rec_d3["org_id"] == "CLINICA_SUR"
    assert verify_chain(read_jsonl(inter_path)) == []
