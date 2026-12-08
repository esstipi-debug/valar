"""Exhaustive Tests for Module A3 (or_block_sync): Conservation, Time Math, Quarantine, Inspector, & E2E."""

from __future__ import annotations

import ast
import hashlib
import json
import sys
import unicodedata
import zipfile
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from valar.core import (
    ClinicalBoundaryViolationError,
    DeterministicFloatError,
    assert_no_floats,
    assert_no_phi_or_samd,
    list_xlsx_sheets,
    read_jsonl,
    read_table_safe,
    record_draft_signoff,
    resolve_columns,
    summarize_draft_signoffs,
    verify_chain,
)
from valar.modules.or_block_sync import (
    OR_BLOCK_INSPECTABLE_TABLE_KINDS,
    OR_BLOCK_TABLE_KINDS,
    OR_BLOCK_XLSX_SHEETS,
    OR_QUARANTINE_REASON_PRECEDENCE,
    SUPPORTED_ERP_PROFILES,
    OrQuarantineRecorder,
    audit_or_blocks,
    classify_suspension_cause,
    get_profile_spec,
    inspect_or_block_file,
    normalize_case_status,
    parse_iso_date_strict,
    parse_time_cell,
    resolve_erp_profile,
    run_or_block_audit,
)

ROOT = Path(__file__).resolve().parents[1]
A3_DIR = ROOT / "src" / "valar" / "modules" / "or_block_sync"
TPL_DIR = ROOT / "plantillas_operador"
TPL_BLOCKS = TPL_DIR / "plantilla_bloques_pabellon_anon.csv"
TPL_CALENDAR = TPL_DIR / "plantilla_calendario_bloques_pabellon_anon.csv"

_NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"


def _write_csv(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _strip_accents_lower(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def _build_real_xlsx(
    path: Path,
    *,
    sheets: dict[str, str],
    styles_xml: str | None = None,
    date1904: bool = False,
) -> Path:
    """Create a real OOXML .xlsx zip archive using stdlib zipfile only."""
    sheet_entries = list(sheets.items())
    wb_sheets_xml = "".join(
        f'<sheet name="{name}" sheetId="{idx}" r:id="rId{idx}"/>'
        for idx, (name, _) in enumerate(sheet_entries, start=1)
    )
    wb_pr = '<workbookPr date1904="1"/>' if date1904 else ""
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<workbook xmlns="{_NS_MAIN}" xmlns:r="{_NS_REL}">'
        f"{wb_pr}<sheets>{wb_sheets_xml}</sheets>"
        "</workbook>"
    )
    rel_items = [
        f'<Relationship Id="rId{idx}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{idx}.xml"/>'
        for idx in range(1, len(sheet_entries) + 1)
    ]
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<Relationships xmlns="{_NS_PKG_REL}">'
        + "".join(rel_items)
        + "</Relationships>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", wb_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml.encode("utf-8"))
        for idx, (_, xml_body) in enumerate(sheet_entries, start=1):
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", xml_body.encode("utf-8"))
        if styles_xml is not None:
            zf.writestr("xl/styles.xml", styles_xml.encode("utf-8"))
    return path


# ---------------------------------------------------------------------------
# 1. AST Isolation, Zero-Float, Zero total_seconds & Lexical Prohibition
# ---------------------------------------------------------------------------


def test_a3_ast_isolation_zero_float_and_lexical_prohibition() -> None:
    py_files = sorted(A3_DIR.glob("*.py"))
    assert len(py_files) == 7

    stdlib_names = set(sys.stdlib_module_names)
    for py_file in py_files:
        src = py_file.read_text(encoding="utf-8")
        assert "diagnostico" not in _strip_accents_lower(src), (
            f"Forbidden lexical marker in {py_file.name}"
        )
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    assert top in stdlib_names or alias.name == "valar.core" or alias.name.startswith("valar.core."), (
                        f"Disallowed import {alias.name!r} in {py_file.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    continue
                mod = node.module or ""
                top = mod.split(".", 1)[0]
                assert top in stdlib_names or mod == "valar.core" or mod.startswith("valar.core."), (
                    f"Disallowed import-from {mod!r} in {py_file.name}"
                )
            elif isinstance(node, ast.Constant) and isinstance(node.value, float):
                raise AssertionError(f"Float literal {node.value!r} in {py_file.name}")
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id == "float":
                    raise AssertionError(f"float() call in {py_file.name}")
                if isinstance(node.func, ast.Attribute) and node.func.attr == "total_seconds":
                    raise AssertionError(f".total_seconds() call in {py_file.name}")


# ---------------------------------------------------------------------------
# 2. ERP Profiles, Auto-Detection, Strict No-RUT & No-PHI Headers
# ---------------------------------------------------------------------------


def test_a3_erp_profiles_no_phi_and_strict_no_rut() -> None:
    assert SUPPORTED_ERP_PROFILES == ("auto", "generic", "medisyn", "trakcare", "sap")
    assert OR_BLOCK_TABLE_KINDS == ("or_blocks", "or_block_calendar")

    for profile in ("generic", "medisyn", "trakcare", "sap"):
        for table_kind in OR_BLOCK_TABLE_KINDS:
            spec = get_profile_spec(table_kind, profile)
            assert spec.structural_cols is None
            assert spec.corporate_rut_cols == ()

            all_keys: list[str] = []
            for canon, aliases in spec.alias_map.items():
                all_keys.append(canon)
                all_keys.extend(aliases)
            assert_no_phi_or_samd(all_keys, as_keys=True)
            resolve_columns([], [], spec.alias_map, required=())

    assert resolve_erp_profile(["fecha_pabellon_medisyn", "pabellon_medisyn"], "or_blocks", "auto") == "medisyn"
    assert resolve_erp_profile(["or_date_tc", "or_theatre_tc"], "or_blocks", "auto") == "trakcare"
    assert resolve_erp_profile(["op_datum_sap", "op_saal_sap"], "or_blocks", "auto") == "sap"
    assert resolve_erp_profile(["fecha", "pabellon", "bloque_id"], "or_blocks", "auto") == "generic"
    # Tie breaks deterministically to generic
    assert resolve_erp_profile(["pabellon_medisyn", "op_saal_sap"], "or_blocks", "auto") == "generic"

    with pytest.raises(ValueError):
        resolve_erp_profile(["fecha"], "or_blocks", "oracle")
    with pytest.raises(ValueError):
        resolve_erp_profile(["fecha"], "unknown_table", "auto")
    with pytest.raises(ValueError):
        get_profile_spec("or_blocks", "auto")


@pytest.mark.parametrize(
    ("erp_name", "header_line"),
    [
        (
            "medisyn",
            "fecha_pabellon_medisyn;pabellon_medisyn;bloque_medisyn;hora_ini_bloque_medisyn;hora_fin_bloque_medisyn;folio_pabellon_anon;estado_pabellon_medisyn;hora_real_ini_medisyn;hora_real_fin_medisyn",
        ),
        (
            "trakcare",
            "or_date_tc;or_theatre_tc;session_id_tc;session_start_tc;session_end_tc;theatre_case_anon;theatre_status_tc;wheels_in_tc;wheels_out_tc",
        ),
        (
            "sap",
            "op_datum_sap;op_saal_sap;op_block_sap;block_von_sap;block_bis_sap;falnr_anon;op_status_sap;ist_von_sap;ist_bis_sap",
        ),
    ],
)
def test_a3_erp_profile_auto_detection_end_to_end(
    tmp_path: Path, erp_name: str, header_line: str
) -> None:
    csv_path = _write_csv(
        tmp_path / f"{erp_name}_blocks.csv",
        [
            header_line,
            "2026-10-05;PAB_01;BLK_1;08:00;12:00;CASE_ERP_1;COMPLETED;08:05;10:05",
        ],
    )
    res = audit_or_blocks(csv_path, erp_profile="auto")
    assert res["erp_profile_resolved"] == erp_name
    assert res["blocks_audited"] == 1
    assert res["summary_minutes"]["minutos_asignados"] == "240"
    assert res["summary_minutes"]["tiempo_ocupado_en_bloque_min"] == "120"
    assert res["conservation"]["conserved"] is True


# ---------------------------------------------------------------------------
# 3. Conservation Identities I1..I5 Across All Edge Cases (AUD-303, AUD-311)
# ---------------------------------------------------------------------------


def test_conservation_empty_blocks_calendar_and_100pct_quarantined(tmp_path: Path) -> None:
    # A. Explicit BLOQUE_VACIO (blank case_id and timestamps)
    empty_csv = _write_csv(
        tmp_path / "empty_marker.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin",
            "2026-10-05;PAB_01;BLK_AM;08:00;16:00;;BLOQUE_VACIO;;",
        ],
    )
    res_empty = audit_or_blocks(empty_csv)
    assert res_empty["blocks_audited"] == 1
    assert res_empty["valid_rows"] == 1
    assert res_empty["quarantined_rows"] == 0
    assert res_empty["summary_minutes"]["minutos_asignados"] == "480"
    assert res_empty["summary_minutes"]["tiempo_muerto_min"] == "480"
    assert res_empty["conservation"]["conserved"] is True
    assert any(a["alert"] == "EMPTY_ASSIGNED_BLOCK" for a in res_empty["alerts"])

    # B. 100% quarantined block WITHOUT calendar -> excluded from bloques_dia, I5 conserved
    all_bad_csv = _write_csv(
        tmp_path / "all_bad.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin",
            "2026-10-05;PAB_01;BLK_AM;08:00;16:00;CASE_BAD;REALIZADA;11:00;09:00",
        ],
    )
    res_no_cal = audit_or_blocks(all_bad_csv)
    assert res_no_cal["blocks_audited"] == 0
    assert res_no_cal["valid_rows"] == 0
    assert res_no_cal["quarantined_rows"] == 1
    assert res_no_cal["quarantine_reasons"] == {"INVERTED_TIMESTAMP": 1}
    assert res_no_cal["conservation"]["I5_row_delta"] == 0
    assert res_no_cal["conservation"]["conserved"] is True

    # C. 100% quarantined block WITH calendar -> audited as 100% dead time + separate calendar_accounting
    cal_csv = _write_csv(
        tmp_path / "cal.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;especialidad",
            "2026-10-05;PAB_01;BLK_AM;08:00;16:00;UROLOGIA",
            "2026-10-05;PAB_02;BLK_PM;14:00;20:00;GINECOLOGIA",
        ],
    )
    res_with_cal = audit_or_blocks(all_bad_csv, block_calendar_file=cal_csv)
    assert res_with_cal["blocks_audited"] == 2
    assert res_with_cal["quarantined_rows"] == 1
    assert res_with_cal["calendar_accounting"]["raw_rows"] == 2
    assert res_with_cal["calendar_accounting"]["quarantined_rows"] == 0
    assert res_with_cal["calendar_accounting"]["row_delta"] == 0
    assert res_with_cal["summary_minutes"]["minutos_asignados"] == "840"
    assert res_with_cal["summary_minutes"]["tiempo_muerto_min"] == "840"
    assert res_with_cal["conservation"]["conserved"] is True


def test_conservation_early_overtime_boundary_turnover_and_2_and_3_overlaps(tmp_path: Path) -> None:
    csv_path = _write_csv(
        tmp_path / "complex_conservation.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_prog_inicio;hora_prog_fin;hora_real_inicio;hora_real_fin",
            # Block 1: Early start (07:30-08:30), turnover crossing end boundary (15:50 -> 16:10-17:00)
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;C1;REALIZADA;08:00;09:00;07:30;08:30",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;C2;REALIZADA;09:00;15:50;09:00;15:50",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;C3;REALIZADA;15:55;16:50;16:10;17:00",
            # Block 2: 2 overlapping executed cases: [08:00, 10:00) and [09:00, 11:00) -> union [08:00, 11:00)=180, raw=240, overlap=60
            "2026-10-05;PAB_02;BLK_1;08:00;12:00;C4;REALIZADA;;;08:00;10:00",
            "2026-10-05;PAB_02;BLK_1;08:00;12:00;C5;REALIZADA;;;09:00;11:00",
            # Block 3: 3 overlapping executed cases: [08:00, 10:00), [08:30, 09:30), [09:00, 11:00) -> union=180, raw=120+60+120=300, overlap=120
            "2026-10-05;PAB_03;BLK_1;08:00;12:00;C6;REALIZADA;;;08:00;10:00",
            "2026-10-05;PAB_03;BLK_1;08:00;12:00;C7;REALIZADA;;;08:30;09:30",
            "2026-10-05;PAB_03;BLK_1;08:00;12:00;C8;REALIZADA;;;09:00;11:00",
            # Block 4: Early case with pre-block gap [07:00, 07:30) and in-block case [08:15, 09:00) -> pre-block gap 30 min
            "2026-10-05;PAB_04;BLK_1;08:00;10:00;C9;REALIZADA;;;07:00;07:30",
            "2026-10-05;PAB_04;BLK_1;08:00;10:00;C10;REALIZADA;;;08:15;09:00",
        ],
    )
    res = audit_or_blocks(csv_path)
    assert res["conservation"]["conserved"] is True
    assert res["conservation"]["I1_delta_min"] == "0"
    assert res["conservation"]["I2_delta_min"] == "0"
    assert res["conservation"]["I3_delta_min"] == "0"
    assert res["conservation"]["I4_delta_min"] == "0"

    by_room = {b["pabellon"]: b for b in res["bloques_dia"]}
    b1 = by_room["PAB_01"]
    assert b1["minutos_asignados"] == "480"
    assert b1["tiempo_ocupado_anticipado_min"] == "30"
    assert b1["tiempo_ocupado_en_bloque_min"] == "440"  # [08:00,08:30)=30 + [09:00,15:50)=410
    assert b1["recambio_en_bloque_min"] == "40"  # [08:30,09:00)=30 + [15:50,16:00)=10
    assert b1["sobretiempo_no_ocupado_min"] == "10"  # [16:00,16:10)
    assert b1["sobretiempo_ocupado_min"] == "50"  # [16:10,17:00)
    assert b1["fcots_raw_delay_min"] == "0"

    b2 = by_room["PAB_02"]
    assert b2["tiempo_ocupado_en_bloque_min"] == "180"
    assert b2["solapamiento_raw_min"] == "60"

    b3 = by_room["PAB_03"]
    assert b3["tiempo_ocupado_en_bloque_min"] == "180"
    assert b3["solapamiento_raw_min"] == "120"

    b4 = by_room["PAB_04"]
    assert b4["tiempo_ocupado_anticipado_min"] == "30"
    assert b4["tiempo_no_ocupado_anticipado_min"] == "30"
    assert b4["recambio_en_bloque_min"] == "15"  # [08:00,08:15) is between t_first_any(07:00) and t_last_any(09:00)

    overlap_alerts = [a for a in res["alerts"] if a["alert"] == "OVERLAPPING_EXECUTED_CASES"]
    assert len(overlap_alerts) == 2


def test_suspensions_recovery_overlap_precedence_and_zero_raw_text_leak(tmp_path: Path) -> None:
    # Direct NFKD taxonomy unit tests (AUD-311)
    assert classify_suspension_cause("Caja no estéril / falla autoclave") == "CEYE_ESTERILIZACION"
    assert classify_suspension_cause("Biológico positivo en CSSD") == "CEYE_ESTERILIZACION"
    # Multi-signal precedence: CEYE > INSUMO > OTRA
    assert (
        classify_suspension_cause("Falta prótesis de consignación y paquete húmedo CEYE")
        == "CEYE_ESTERILIZACION"
    )
    assert classify_suspension_cause("Quiebre stock implante osteosíntesis") == "INSUMO_CAJA_CONSIGNACION"
    assert classify_suspension_cause("Proveedor no entregó caja quirúrgica") == "INSUMO_CAJA_CONSIGNACION"
    assert classify_suspension_cause("Reprogramacion operativa de tabla") == "OTRA_OPERATIVA"
    assert classify_suspension_cause("") == "OTRA_OPERATIVA"

    secret_ceye = "RAW_SECRET_CEYE_TOKEN_919 autoclave caido"
    secret_ins = "RAW_SECRET_INSUMO_TOKEN_828 falta protesis consignacion"
    secret_otra = "RAW_SECRET_OTRA_TOKEN_737 motivo operativo interno"

    csv_path = _write_csv(
        tmp_path / "suspensions.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_prog_inicio;hora_prog_fin;hora_real_inicio;hora_real_fin;causa_suspension",
            # Unrecovered CEYE [08:00, 09:00) overlapped with INSUMO [08:30, 09:30) and OTRA [09:00, 10:00)
            # Precedence inside [08:00, 10:00): [08:00,09:00)=60 CEYE, [09:00,09:30)=30 INSUMO, [09:30,10:00)=30 OTRA
            f"2026-10-05;PAB_01;BLK_1;08:00;14:00;S1;SUSPENDIDA;08:00;09:00;;;{secret_ceye}",
            f"2026-10-05;PAB_01;BLK_1;08:00;14:00;S2;SUSPENDIDA;08:30;09:30;;;{secret_ins}",
            f"2026-10-05;PAB_01;BLK_1;08:00;14:00;S3;SUSPENDIDA;09:00;10:00;;;{secret_otra}",
            # Partially recovered INSUMO [10:00, 11:00) with executed case [10:30, 11:30) -> 30 unrecovered, 30 recovered
            f"2026-10-05;PAB_01;BLK_1;08:00;14:00;S4;SUSPENDIDA;10:00;11:00;;;{secret_ins}",
            "2026-10-05;PAB_01;BLK_1;08:00;14:00;E1;REALIZADA;10:30;11:30;10:30;11:30;",
            # 100% recovered OTRA [12:00, 13:00) completely covered by executed case [12:00, 13:00)
            f"2026-10-05;PAB_01;BLK_1;08:00;14:00;S5;SUSPENDIDA;12:00;13:00;;;{secret_otra}",
            "2026-10-05;PAB_01;BLK_1;08:00;14:00;E2;REALIZADA;12:00;13:00;12:00;13:00;",
        ],
    )
    out_dir = tmp_path / "out_susp"
    report = run_or_block_audit(or_blocks_csv=csv_path, out_dir=out_dir)
    sm = report["or_block_audit"]["summary_minutes"]
    assert sm["minutos_suspendidos_ceye_min"] == "60"
    assert sm["minutos_suspendidos_insumo_caja_min"] == "60"  # 30 from S2 + 30 unrecovered from S4
    assert sm["minutos_suspendidos_otra_min"] == "30"  # 30 from S3 + 0 from S5
    assert sm["minutos_suspendidos_recuperados_min"] == "90"  # 30 from S4 + 60 from S5
    assert report["or_block_audit"]["conservation"]["conserved"] is True
    assert report["or_block_audit"]["conservation"]["I4_delta_min"] == "0"

    # Zero raw causa_suspension text anywhere on disk (including XLSX XML members)
    for fname in (
        "or_block_audit_report.json",
        "or_block_audit_events.jsonl",
        "or_block_safe_staging_drafts.json",
        "acciones_productividad_pabellon.csv",
        "informe_ejecutivo_pabellon_bloques.md",
    ):
        body = (out_dir / fname).read_text(encoding="utf-8")
        for secret in ("RAW_SECRET_CEYE_TOKEN_919", "RAW_SECRET_INSUMO_TOKEN_828", "RAW_SECRET_OTRA_TOKEN_737"):
            assert secret not in body, f"Raw suspension text leaked into {fname}"
    with zipfile.ZipFile(out_dir / "informe_ejecutivo_pabellon_bloques.xlsx", "r") as zf:
        for member in zf.namelist():
            xml_txt = zf.read(member).decode("utf-8", errors="replace")
            for secret in ("RAW_SECRET_CEYE_TOKEN_919", "RAW_SECRET_INSUMO_TOKEN_828", "RAW_SECRET_OTRA_TOKEN_737"):
                assert secret not in xml_txt, f"Raw suspension text leaked into xlsx:{member}"


def test_bloque_vacio_coexistence_and_window_conflicts_fail_closed(tmp_path: Path) -> None:
    # BLOQUE_VACIO before case -> ValueError
    coex_1 = _write_csv(
        tmp_path / "coex1.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;;BLOQUE_VACIO;;",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;C1;REALIZADA;08:05;09:30",
        ],
    )
    with pytest.raises(ValueError, match="BLOQUE_VACIO cannot coexist"):
        audit_or_blocks(coex_1)

    # Case before BLOQUE_VACIO -> ValueError
    coex_2 = _write_csv(
        tmp_path / "coex2.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_prog_inicio;hora_prog_fin",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;S1;SUSPENDIDA;08:00;09:00",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;;EMPTY_BLOCK;;",
        ],
    )
    with pytest.raises(ValueError, match="BLOQUE_VACIO cannot coexist"):
        audit_or_blocks(coex_2)

    # Calendar vs or_blocks window mismatch -> ValueError("Inconsistent block window")
    cal_csv = _write_csv(
        tmp_path / "cal_mismatch.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00",
        ],
    )
    blk_mismatch = _write_csv(
        tmp_path / "blk_mismatch.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin",
            "2026-10-05;PAB_01;BLK_1;08:00;15:00;C1;REALIZADA;08:05;09:30",
        ],
    )
    with pytest.raises(ValueError, match="Inconsistent block window"):
        audit_or_blocks(blk_mismatch, block_calendar_file=cal_csv)

    # Two valid rows in same block with conflicting windows -> ValueError
    conflict_rows = _write_csv(
        tmp_path / "conflict_rows.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;C1;REALIZADA;08:05;09:30",
            "2026-10-05;PAB_01;BLK_1;08:00;17:00;C2;REALIZADA;10:00;11:00",
        ],
    )
    with pytest.raises(ValueError, match="Inconsistent block window"):
        audit_or_blocks(conflict_rows)

    # Quarantined row with different window does NOT poison valid row
    quarantined_diff = _write_csv(
        tmp_path / "quar_diff.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;C1;REALIZADA;08:05;09:30",
            "2026-10-05;PAB_01;BLK_1;09:00;17:00;C_BAD;REALIZADA;12:00;11:00",
        ],
    )
    res_q = audit_or_blocks(quarantined_diff)
    assert res_q["valid_rows"] == 1
    assert res_q["quarantined_rows"] == 1
    assert res_q["quarantine_reasons"] == {"INVERTED_TIMESTAMP": 1}

    # Duplicate key in calendar fails closed
    dup_cal = _write_csv(
        tmp_path / "dup_cal.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00",
        ],
    )
    with pytest.raises(ValueError, match="Duplicate block key"):
        audit_or_blocks(blk_mismatch, block_calendar_file=dup_cal)


# ---------------------------------------------------------------------------
# 4. Temporal Pipeline: Overnight, Buffers, ISO Aware, Subminute, Real XLSX
# ---------------------------------------------------------------------------


def test_temporal_overnight_overtime_buffers_iso_aware_and_rejections(tmp_path: Path) -> None:
    assert parse_iso_date_strict("2026-10-05") is not None
    assert parse_iso_date_strict("05/10/2026") is None
    assert parse_iso_date_strict("20261005") is None
    # CSV rejects raw integers "0", "1", "830" while accepting fractional serials
    assert parse_time_cell("0", source_format="csv") is None
    assert parse_time_cell("1", source_format="csv") is None
    assert parse_time_cell("830", source_format="csv") is None
    assert parse_time_cell("0.3333333333", source_format="csv") is not None
    assert parse_time_cell("1.0", source_format="csv") is not None
    assert parse_time_cell("0", source_format="xlsx") is not None
    assert parse_time_cell("1", source_format="xlsx") is not None

    csv_path = _write_csv(
        tmp_path / "temporal_cases.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_prog_inicio;hora_prog_fin;hora_real_inicio;hora_real_fin;hora_liberacion_ceye;hora_check_consignacion",
            # Overnight 20:00->04:00: midnight crossing sub-minute 23:30:20->01:15:40 (106 min) + post-midnight 00:30->02:00 (CEYE 21:30 -> 210 min for 01:00)
            "2026-10-05;PAB_NOC;BLK_N;20:00;04:00;C_CROSS;REALIZADA;23:30;01:15;23:30:20;01:15:40;19:30;21:00",
            "2026-10-05;PAB_NOC;BLK_N;20:00;04:00;C_POST;REALIZADA;01:00;02:00;01:30;02:30;21:30;BAD_BUFFER_RAW_888",
            # Overtime 00:10->01:00 after 16:00->24:00
            "2026-10-05;PAB_PM;BLK_P;16:00;24:00;C_OT1;REALIZADA;23:00;23:55;00:10;01:00;;",
            # Overtime 00:10->01:00 after 16:00->23:00
            "2026-10-05;PAB_PM2;BLK_P2;16:00;23:00;C_OT2;REALIZADA;22:00;22:55;00:10;01:00;;",
            # Morning block with prior-evening CEYE=22:00 for 08:00 case -> lead 600 min ON_TIME
            "2026-10-05;PAB_AM;BLK_A;08:00;16:00;C_AM;REALIZADA;08:00;09:30;08:05;09:35;22:00;05:30",
            # ISO-8601 tz-aware block (-03:00) with Z case timestamps (11:05Z = 08:05-03:00, 12:35Z = 09:35-03:00)
            "2026-10-05;PAB_TZ;BLK_TZ;2026-10-05T08:00:00-03:00;2026-10-05T16:00:00-03:00;C_TZ;REALIZADA;2026-10-05T11:00:00Z;2026-10-05T12:30:00Z;2026-10-05T11:05:00Z;2026-10-05T12:35:00Z;2026-10-05T08:00:00Z;",
            # Rejections:
            # 1) Mixed TOD + ISO_AWARE in block window -> INVALID_BLOCK_WINDOW
            "2026-10-05;PAB_ERR;BLK_E1;08:00;2026-10-05T16:00:00-03:00;E_MIX_W;REALIZADA;;;08:05;09:00;;",
            # 2) Mixed ISO_AWARE case inside TOD block -> INVALID_TIMESTAMP
            "2026-10-05;PAB_AM;BLK_A;08:00;16:00;E_MIX_C;REALIZADA;;;2026-10-05T08:05:00-03:00;2026-10-05T09:00:00-03:00;;",
            # 3) Daytime inverted 11:00->09:30 -> INVERTED_TIMESTAMP
            "2026-10-05;PAB_AM;BLK_A;08:00;16:00;E_INV1;REALIZADA;;;11:00;09:30;;",
            # 4) Evening inverted 21:00->19:00 -> INVERTED_TIMESTAMP
            "2026-10-05;PAB_PM;BLK_P;16:00;24:00;E_INV2;REALIZADA;;;21:00;19:00;;",
            # 5) Post-midnight inverted 02:00->01:00 in overnight 20:00->04:00 -> INVERTED_TIMESTAMP
            "2026-10-05;PAB_NOC;BLK_N;20:00;04:00;E_INV3;REALIZADA;;;02:00;01:00;;",
            # 6) Block 23:59:40->24:00:00 collapses to [1440, 1440) after rounding -> INVALID_BLOCK_WINDOW
            "2026-10-05;PAB_ERR;BLK_E2;23:59:40;24:00:00;E_ROUND_W;REALIZADA;;;23:59:45;23:59:55;;",
            # 7) 20-second case duration collapses to 0 min after rounding -> ZERO_DURATION_CASE
            "2026-10-05;PAB_AM;BLK_A;08:00;16:00;E_ZERO;REALIZADA;;;10:00:00;10:00:20;;",
        ],
    )
    res = audit_or_blocks(csv_path)
    assert res["conservation"]["conserved"] is True
    assert res["valid_rows"] == 6
    assert res["quarantined_rows"] == 7
    assert res["quarantine_reasons"] == {
        "INVALID_BLOCK_WINDOW": 2,
        "INVALID_TIMESTAMP": 1,
        "INVERTED_TIMESTAMP": 3,
        "ZERO_DURATION_CASE": 1,
    }
    assert res["subminute_normalized_timestamps"] == 2
    assert res["invalid_buffer_timestamps_count"] == 1
    assert "BAD_BUFFER_RAW_888" not in json.dumps(res)

    by_room = {b["pabellon"]: b for b in res["bloques_dia"]}
    assert by_room["PAB_NOC"]["minutos_asignados"] == "480"
    assert by_room["PAB_NOC"]["tiempo_ocupado_en_bloque_min"] == "166"  # 106 + 60
    assert by_room["PAB_PM"]["sobretiempo_ocupado_min"] == "50"
    assert by_room["PAB_PM"]["sobretiempo_no_ocupado_min"] == "10"
    assert by_room["PAB_PM2"]["sobretiempo_ocupado_min"] == "50"
    assert by_room["PAB_PM2"]["sobretiempo_no_ocupado_min"] == "70"
    assert by_room["PAB_TZ"]["tiempo_ocupado_en_bloque_min"] == "90"
    assert by_room["PAB_TZ"]["fcots_raw_delay_min"] == "5"

    buf_by_case = {(b["case_id_anon"], b["buffer_type"]): b for b in res["dbr_buffers"]}
    assert buf_by_case[("C_POST", "CEYE_T_MINUS_180")]["actual_lead_min"] == "210"
    assert buf_by_case[("C_POST", "CEYE_T_MINUS_180")]["status"] == "ON_TIME"
    assert buf_by_case[("C_AM", "CEYE_T_MINUS_180")]["actual_lead_min"] == "600"
    assert buf_by_case[("C_AM", "CEYE_T_MINUS_180")]["status"] == "ON_TIME"
    assert buf_by_case[("C_TZ", "CEYE_T_MINUS_180")]["actual_lead_min"] == "180"
    assert buf_by_case[("C_TZ", "CEYE_T_MINUS_180")]["status"] == "ON_TIME"


def test_real_xlsx_numfmt20_date1904_2400_and_custom_hhmm(tmp_path: Path) -> None:
    # A. Real .xlsx with built-in numFmtId=20 (HH:MM) and date1904=False:
    #    serial=0 (00:00), serial=0.3333333333 (08:00), serial=1.0 (1900-01-01 -> 24:00), serial=0.999999 (1900-01-01 -> 24:00)
    styles_numfmt20 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<styleSheet xmlns="{_NS_MAIN}">'
        '<cellXfs count="2">'
        '<xf numFmtId="0"/>'
        '<xf numFmtId="20"/>'
        "</cellXfs></styleSheet>"
    )
    sheet_1900 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1">'
        '<c r="A1" t="inlineStr"><is><t>fecha</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>pabellon</t></is></c>'
        '<c r="C1" t="inlineStr"><is><t>bloque_id</t></is></c>'
        '<c r="D1" t="inlineStr"><is><t>hora_inicio_bloque</t></is></c>'
        '<c r="E1" t="inlineStr"><is><t>hora_fin_bloque</t></is></c>'
        '<c r="F1" t="inlineStr"><is><t>case_id_anon</t></is></c>'
        '<c r="G1" t="inlineStr"><is><t>estado_caso</t></is></c>'
        '<c r="H1" t="inlineStr"><is><t>hora_real_inicio</t></is></c>'
        '<c r="I1" t="inlineStr"><is><t>hora_real_fin</t></is></c>'
        "</row>"
        # Row 1: 00:00 (serial=0) -> 24:00 (serial=1.0 -> 1900-01-01), case 08:00 (0.3333333333) -> 12:00 (0.5)
        '<row r="2">'
        '<c r="A2" t="inlineStr"><is><t>2026-10-05</t></is></c>'
        '<c r="B2" t="inlineStr"><is><t>PAB_X1</t></is></c>'
        '<c r="C2" t="inlineStr"><is><t>BLK_24</t></is></c>'
        '<c r="D2" s="1"><v>0</v></c>'
        '<c r="E2" s="1"><v>1.0</v></c>'
        '<c r="F2" t="inlineStr"><is><t>CX_1</t></is></c>'
        '<c r="G2" t="inlineStr"><is><t>REALIZADA</t></is></c>'
        '<c r="H2" s="1"><v>0.3333333333</v></c>'
        '<c r="I2" s="1"><v>0.5</v></c>'
        "</row>"
        # Row 2: 16:00 (0.6666666667) -> 24:00 (serial=0.999999 -> 1900-01-01), case 22:00 (0.9166666667) -> 24:00 (0.999999)
        '<row r="3">'
        '<c r="A3" t="inlineStr"><is><t>2026-10-05</t></is></c>'
        '<c r="B3" t="inlineStr"><is><t>PAB_X2</t></is></c>'
        '<c r="C3" t="inlineStr"><is><t>BLK_PM</t></is></c>'
        '<c r="D3" s="1"><v>0.6666666667</v></c>'
        '<c r="E3" s="1"><v>0.999999</v></c>'
        '<c r="F3" t="inlineStr"><is><t>CX_2</t></is></c>'
        '<c r="G3" t="inlineStr"><is><t>REALIZADA</t></is></c>'
        '<c r="H3" s="1"><v>0.9166666667</v></c>'
        '<c r="I3" s="1"><v>0.999999</v></c>'
        "</row>"
        "</sheetData></worksheet>"
    )
    xlsx_1900 = _build_real_xlsx(
        tmp_path / "or_numfmt20_1900.xlsx",
        sheets={"Bloques": sheet_1900},
        styles_xml=styles_numfmt20,
        date1904=False,
    )
    res_1900 = audit_or_blocks(xlsx_1900)
    assert res_1900["file_format"] == "xlsx"
    assert res_1900["valid_rows"] == 2
    assert res_1900["quarantined_rows"] == 0
    by_r1900 = {b["pabellon"]: b for b in res_1900["bloques_dia"]}
    assert by_r1900["PAB_X1"]["minutos_asignados"] == "1440"
    assert by_r1900["PAB_X1"]["tiempo_ocupado_en_bloque_min"] == "240"
    assert by_r1900["PAB_X2"]["minutos_asignados"] == "480"
    assert by_r1900["PAB_X2"]["tiempo_ocupado_en_bloque_min"] == "120"

    # B. Real .xlsx with date1904=True (macOS Excel: 1904-01-01 & 1904-01-02)
    xlsx_1904 = _build_real_xlsx(
        tmp_path / "or_numfmt20_1904.xlsx",
        sheets={"Bloques": sheet_1900},
        styles_xml=styles_numfmt20,
        date1904=True,
    )
    res_1904 = audit_or_blocks(xlsx_1904)
    assert res_1904["valid_rows"] == 2
    assert res_1904["quarantined_rows"] == 0
    by_r1904 = {b["pabellon"]: b for b in res_1904["bloques_dia"]}
    assert by_r1904["PAB_X1"]["minutos_asignados"] == "1440"
    assert by_r1904["PAB_X2"]["minutos_asignados"] == "480"

    # C. Real .xlsx with custom "hh:mm" style (numFmtId=164 -> raw numeric strings "0", "1", "0.3333333333")
    styles_custom_hhmm = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<styleSheet xmlns="{_NS_MAIN}">'
        '<numFmts count="1"><numFmt numFmtId="164" formatCode="hh:mm"/></numFmts>'
        '<cellXfs count="2">'
        '<xf numFmtId="0"/>'
        '<xf numFmtId="164"/>'
        "</cellXfs></styleSheet>"
    )
    sheet_custom = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1">'
        '<c r="A1" t="inlineStr"><is><t>fecha</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>pabellon</t></is></c>'
        '<c r="C1" t="inlineStr"><is><t>bloque_id</t></is></c>'
        '<c r="D1" t="inlineStr"><is><t>hora_inicio_bloque</t></is></c>'
        '<c r="E1" t="inlineStr"><is><t>hora_fin_bloque</t></is></c>'
        '<c r="F1" t="inlineStr"><is><t>case_id_anon</t></is></c>'
        '<c r="G1" t="inlineStr"><is><t>estado_caso</t></is></c>'
        '<c r="H1" t="inlineStr"><is><t>hora_real_inicio</t></is></c>'
        '<c r="I1" t="inlineStr"><is><t>hora_real_fin</t></is></c>'
        "</row>"
        '<row r="2">'
        '<c r="A2" t="inlineStr"><is><t>2026-10-05</t></is></c>'
        '<c r="B2" t="inlineStr"><is><t>PAB_C</t></is></c>'
        '<c r="C2" t="inlineStr"><is><t>BLK_C</t></is></c>'
        '<c r="D2" s="1"><v>0</v></c>'
        '<c r="E2" s="1"><v>1</v></c>'
        '<c r="F2" t="inlineStr"><is><t>CC_1</t></is></c>'
        '<c r="G2" t="inlineStr"><is><t>REALIZADA</t></is></c>'
        '<c r="H2" s="1"><v>0.3333333333</v></c>'
        '<c r="I2" s="1"><v>0.5</v></c>'
        "</row>"
        "</sheetData></worksheet>"
    )
    xlsx_custom = _build_real_xlsx(
        tmp_path / "or_custom_hhmm.xlsx",
        sheets={"Bloques": sheet_custom},
        styles_xml=styles_custom_hhmm,
    )
    res_custom = audit_or_blocks(xlsx_custom)
    assert res_custom["valid_rows"] == 1
    assert res_custom["quarantined_rows"] == 0
    assert res_custom["bloques_dia"][0]["minutos_asignados"] == "1440"
    assert res_custom["bloques_dia"][0]["tiempo_ocupado_en_bloque_min"] == "240"


# ---------------------------------------------------------------------------
# 5. Quarantine (14 Reasons, Exact Precedence, Zero Poisoning, Cap 200)
# ---------------------------------------------------------------------------


def test_quarantine_all_14_reasons_precedence_no_poisoning_and_cap_200(tmp_path: Path) -> None:
    assert len(OR_QUARANTINE_REASON_PRECEDENCE) == 14
    assert OR_QUARANTINE_REASON_PRECEDENCE[-1] == "DUPLICATE_CASE_ID"

    csv_path = _write_csv(
        tmp_path / "all_14_quarantine.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_prog_inicio;hora_prog_fin;hora_real_inicio;hora_real_fin",
            # 1. MISSING_DATE
            ";PAB_01;BLK_1;08:00;16:00;Q1;REALIZADA;;;08:00;09:00",
            # 2. INVALID_DATE (DD/MM/YYYY)
            "05/10/2026;PAB_01;BLK_1;08:00;16:00;Q2;REALIZADA;;;08:00;09:00",
            # 3. MISSING_ROOM
            "2026-10-05;;BLK_1;08:00;16:00;Q3;REALIZADA;;;08:00;09:00",
            # 4. MISSING_BLOCK_ID
            "2026-10-05;PAB_01;;08:00;16:00;Q4;REALIZADA;;;08:00;09:00",
            # 5. MISSING_CASE_ID (non-BLOQUE_VACIO, even with invalid status -> Rule 5 wins over Rule 7)
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;;INVALID_ST;;;08:00;09:00",
            # 6. INVALID_BLOCK_WINDOW
            "2026-10-05;PAB_01;BLK_1;16:00;08:00;Q6;REALIZADA;;;08:00;09:00",
            # 7. INVALID_CASE_STATUS
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;Q7;UNKNOWN_STATE;;;08:00;09:00",
            # 8. MISSING_ACTUAL_TIMESTAMPS (REALIZADA)
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;Q8;REALIZADA;08:00;09:00;;",
            # 9. MISSING_SCHEDULED_WINDOW (SUSPENDIDA)
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;Q9;SUSPENDIDA;;;;",
            # 10. INVALID_TIMESTAMP
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;Q10;REALIZADA;;;SECRET_TS_XYZ;09:00",
            # 11. INVERTED_TIMESTAMP (uses CASE_RECOVERED to prove zero poisoning of subsequent valid row!)
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;CASE_RECOVERED;REALIZADA;;;11:00;09:00",
            # 12. ZERO_DURATION_CASE
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;Q12;REALIZADA;;;09:00;09:00",
            # 13. TIMESTAMP_OUT_OF_BLOCK_RANGE (start 01:00 < 08:00 - 6h = 02:00)
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;Q13;REALIZADA;;;01:00;02:30",
            # Valid row with CASE_RECOVERED (MUST NOT be poisoned by row 11!)
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;CASE_RECOVERED;REALIZADA;;;08:10;09:10",
            # 14. DUPLICATE_CASE_ID (same fecha, pabellon, bloque_id, case_id_anon)
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;CASE_RECOVERED;REALIZADA;;;09:30;10:30",
            # Rescheduled same case_id_anon on Day 2 -> VALID (not duplicate!)
            "2026-10-06;PAB_01;BLK_1;08:00;16:00;CASE_RECOVERED;REALIZADA;;;08:10;09:10",
        ],
    )
    res = audit_or_blocks(csv_path)
    assert res["valid_rows"] == 2
    assert res["quarantined_rows"] == 14
    assert list(res["quarantine_reasons"].keys()) == list(OR_QUARANTINE_REASON_PRECEDENCE)
    assert all(v == 1 for v in res["quarantine_reasons"].values())
    assert "SECRET_TS_XYZ" not in json.dumps(res)
    assert res["conservation"]["I5_row_delta"] == 0

    # Cap at 200 details
    rec = OrQuarantineRecorder("or_blocks")
    for idx in range(1, 206):
        rec.record(idx, "INVALID_TIMESTAMP", "hora_real_inicio")
    assert rec.total == 205
    assert len(rec.details_list()) == 200
    assert rec.truncated is True
    assert sum(rec.reasons_dict().values()) == 205


# ---------------------------------------------------------------------------
# 6. Strict No-PHI / No-RUT (Personal & Corporate) & Parameter Validation
# ---------------------------------------------------------------------------


def test_strict_no_rut_personal_and_corporate_and_param_validation(tmp_path: Path) -> None:
    # Personal RUT (<50M) blocked
    personal_rut = _write_csv(
        tmp_path / "personal_rut.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;12.345.678-9;REALIZADA;08:00;09:00",
        ],
    )
    with pytest.raises(ClinicalBoundaryViolationError):
        audit_or_blocks(personal_rut)

    # Corporate RUT (>=50M) ALSO blocked in Module A3 (no exception!)
    corp_rut = _write_csv(
        tmp_path / "corp_rut.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin;equipo_anon",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;CASE_1;REALIZADA;08:00;09:00;77.137.860-9",
        ],
    )
    with pytest.raises(ClinicalBoundaryViolationError):
        audit_or_blocks(corp_rut)

    # PHI in sheet_name blocked before I/O
    with pytest.raises(ClinicalBoundaryViolationError):
        audit_or_blocks(TPL_BLOCKS, sheet_name="Diagnóstico_Pabellon")
    with pytest.raises(ClinicalBoundaryViolationError):
        inspect_or_block_file(TPL_BLOCKS, table_kind="or_blocks", sheet_name="Ficha_Clinica")

    # Parameter validation (AUD-312)
    with pytest.raises(ValueError):
        audit_or_blocks(TPL_BLOCKS, fcots_tolerance_min=Decimal("-1"))
    with pytest.raises(ValueError):
        audit_or_blocks(TPL_BLOCKS, turnover_target_min=Decimal("-1"))
    with pytest.raises(ValueError):
        audit_or_blocks(
            TPL_BLOCKS,
            turnover_target_min=Decimal("30"),
            turnover_alert_min=Decimal("20"),
        )
    with pytest.raises(ValueError):
        audit_or_blocks(TPL_BLOCKS, idle_cost_clp_hr=Decimal("0"))
    with pytest.raises(ValueError):
        audit_or_blocks(TPL_BLOCKS, overtime_cost_clp_hr=Decimal("-100"))
    with pytest.raises(DeterministicFloatError):
        audit_or_blocks(TPL_BLOCKS, fcots_tolerance_min=10.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        run_or_block_audit(or_blocks_csv=TPL_BLOCKS, org_id="   ", out_dir=tmp_path / "never")
    assert not (tmp_path / "never").exists()
    with pytest.raises(ValueError):
        run_or_block_audit(
            or_blocks_csv=TPL_BLOCKS,
            calendar_sheet_name="Hoja1",
            out_dir=tmp_path / "never2",
        )
    assert not (tmp_path / "never2").exists()


# ---------------------------------------------------------------------------
# 7. Core Integrity Checks (AUD-308)
# ---------------------------------------------------------------------------


def test_integrity_stale_nodes_and_capacity_drop_on_assigned_minutes(tmp_path: Path) -> None:
    # With calendar: PAB_01 scheduled Day 1 only (not Day 2 -> NO false STALE_NODE on Day 2);
    # PAB_02 scheduled Day 1 (480m) and Day 2 (360m -> -25% ANOMALY_DROP);
    # PAB_03 scheduled Day 2 only, missing from or_blocks -> STALE_NODE on Day 2;
    # PAB_SMALL drops 45m -> 30m (<60m min_baseline -> NO ANOMALY_DROP)
    cal = _write_csv(
        tmp_path / "cal_int.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque",
            "2026-10-05;PAB_01;B1;08:00;16:00",
            "2026-10-05;PAB_02;B1;08:00;16:00",
            "2026-10-05;PAB_SMALL;B1;08:00;08:45",
            "2026-10-06;PAB_02;B1;08:00;14:00",
            "2026-10-06;PAB_03;B1;08:00;16:00",
            "2026-10-06;PAB_SMALL;B1;08:00;08:30",
        ],
    )
    blks = _write_csv(
        tmp_path / "blks_int.csv",
        [
            "fecha;pabellon;bloque_id;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin",
            "2026-10-05;PAB_01;B1;C1;REALIZADA;08:00;10:00",
            "2026-10-05;PAB_02;B1;C2;REALIZADA;08:00;10:00",
            "2026-10-05;PAB_SMALL;B1;C3;REALIZADA;08:00;08:30",
            "2026-10-06;PAB_02;B1;C4;REALIZADA;08:00;10:00",
            "2026-10-06;PAB_SMALL;B1;C5;REALIZADA;08:00;08:20",
        ],
    )
    res = audit_or_blocks(blks, block_calendar_file=cal)
    stale = res["integrity"]["stale_node_alerts"]
    assert [(a["period"], a["node_id"]) for a in stale] == [("2026-10-06", "PAB_03")]

    drops = res["integrity"]["capacity_drop_alerts"]
    assert [(a["period"], a["node_id"], a["drop_pct"]) for a in drops] == [
        ("2026-10-06", "PAB_02", "25.00")
    ]

    # Without calendar and only 1 date -> stale_node_alerts is empty
    one_day = _write_csv(
        tmp_path / "one_day.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin",
            "2026-10-05;PAB_01;B1;08:00;16:00;C1;REALIZADA;08:00;10:00",
        ],
    )
    res_1d = audit_or_blocks(one_day)
    assert res_1d["integrity"]["stale_node_alerts"] == []


# ---------------------------------------------------------------------------
# 8. Pre-Flight Inspector (AUD-304)
# ---------------------------------------------------------------------------


def test_inspector_needs_calendar_partial_window_calendar_fail_closed_and_phi_sheet(
    tmp_path: Path,
) -> None:
    assert OR_BLOCK_INSPECTABLE_TABLE_KINDS == ("or_blocks", "or_block_calendar")

    # A. or_blocks missing BOTH window cols -> needs_block_calendar_file=True, ready_for_audit=True
    no_win = _write_csv(
        tmp_path / "or_no_win.csv",
        [
            "fecha;pabellon;bloque_id;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin",
            "2026-10-05;PAB_01;BLK_1;C1;REALIZADA;08:05;09:30",
        ],
    )
    r_no_win = inspect_or_block_file(no_win, table_kind="or_blocks")
    assert r_no_win["schema"] == "valar-or-block-inspector/1"
    assert r_no_win["needs_block_calendar_file"] is True
    assert r_no_win["missing_required_columns"] == []
    assert r_no_win["ready_for_audit"] is True
    assert r_no_win["currencies_detected"] == []
    assert r_no_win["needs_fx_rates"] == []
    assert r_no_win["unrecognized_currency_rows"] == 0
    assert r_no_win["needs_movements_file"] is False
    assert "canonical_sha256" in r_no_win

    # B. or_blocks missing ONLY ONE window col -> missing_required_columns=['hora_fin_bloque'], ready_for_audit=False
    half_win = _write_csv(
        tmp_path / "or_half_win.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin",
            "2026-10-05;PAB_01;BLK_1;08:00;C1;REALIZADA;08:05;09:30",
        ],
    )
    r_half = inspect_or_block_file(half_win, table_kind="or_blocks")
    assert r_half["needs_block_calendar_file"] is False
    assert r_half["missing_required_columns"] == ["hora_fin_bloque"]
    assert r_half["ready_for_audit"] is False

    # C. or_block_calendar valid vs fail-closed duplicate/invalid
    r_cal_ok = inspect_or_block_file(TPL_CALENDAR, table_kind="or_block_calendar")
    assert r_cal_ok["ready_for_audit"] is True
    assert r_cal_ok["needs_block_calendar_file"] is False
    assert r_cal_ok["estimated_valid_rows"] == 6

    bad_cal = _write_csv(
        tmp_path / "bad_cal.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00",
            "05/10/2026;PAB_02;BLK_2;08:00;16:00",
        ],
    )
    r_cal_bad = inspect_or_block_file(bad_cal, table_kind="or_block_calendar")
    assert r_cal_bad["ready_for_audit"] is False
    assert r_cal_bad["validation_errors_count"] == 2
    codes = {e["code"] for e in r_cal_bad["validation_errors"]}
    assert codes == {"DUPLICATE_BLOCK_KEY", "INVALID_DATE"}

    # D. XLSX with PHI worksheet name fails closed with ClinicalBoundaryViolationError
    phi_sheet_xlsx = _build_real_xlsx(
        tmp_path / "phi_sheet.xlsx",
        sheets={
            "Ficha_Clinica": (
                f'<?xml version="1.0" encoding="UTF-8"?>'
                f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
                '<row r="1"><c r="A1" t="inlineStr"><is><t>fecha</t></is></c></row>'
                "</sheetData></worksheet>"
            )
        },
    )
    with pytest.raises(ClinicalBoundaryViolationError):
        inspect_or_block_file(phi_sheet_xlsx, table_kind="or_blocks")

    # E. Alias collision, empty table, BLOQUE_VACIO coexistence, and corporate RUT rejection
    collision_csv = _write_csv(
        tmp_path / "alias_col.csv",
        [
            "fecha;pabellon;quirofano;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin",
            "2026-10-05;PAB_01;PAB_01;BLK_1;08:00;16:00;C1;REALIZADA;08:05;09:30",
        ],
    )
    r_col = inspect_or_block_file(collision_csv, table_kind="or_blocks")
    assert r_col["alias_collision_error"] is not None
    assert r_col["ready_for_audit"] is False

    empty_hdrs = _write_csv(
        tmp_path / "empty_or.csv",
        ["fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso"],
    )
    r_empty = inspect_or_block_file(empty_hdrs, table_kind="or_blocks")
    assert r_empty["ready_for_audit"] is False
    assert any(e["code"] == "EMPTY_TABLE" for e in r_empty["validation_errors"])

    coex_insp = _write_csv(
        tmp_path / "coex_insp.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;;BLOQUE_VACIO;;",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;C1;REALIZADA;08:05;09:30",
        ],
    )
    r_coex = inspect_or_block_file(coex_insp, table_kind="or_blocks")
    assert r_coex["ready_for_audit"] is False
    assert any(e["code"] == "BLOQUE_VACIO_COEXISTENCE" for e in r_coex["validation_errors"])

    corp_insp = _write_csv(
        tmp_path / "corp_insp.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00;77.137.860-9;REALIZADA;08:05;09:30",
        ],
    )
    with pytest.raises(ClinicalBoundaryViolationError):
        inspect_or_block_file(corp_insp, table_kind="or_blocks")

    # F. End-to-end audit when or_blocks omits window cols and relies on calendar
    cal_only_win = _write_csv(
        tmp_path / "cal_only_win.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque",
            "2026-10-05;PAB_01;BLK_1;08:00;16:00",
        ],
    )
    no_win_plus_orphan = _write_csv(
        tmp_path / "no_win_orphan.csv",
        [
            "fecha;pabellon;bloque_id;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin",
            "2026-10-05;PAB_01;BLK_1;C1;REALIZADA;08:05;09:30",
            "2026-10-05;PAB_99;BLK_UNSCHEDULED;C2;REALIZADA;08:05;09:30",
        ],
    )
    res_cal_win = audit_or_blocks(no_win_plus_orphan, block_calendar_file=cal_only_win)
    assert res_cal_win["valid_rows"] == 1
    assert res_cal_win["quarantined_rows"] == 1
    assert res_cal_win["quarantine_reasons"] == {"INVALID_BLOCK_WINDOW": 1}
    assert res_cal_win["blocks_audited"] == 1
    assert res_cal_win["conservation"]["conserved"] is True


# ---------------------------------------------------------------------------
# 9. End-to-End Orchestrator, Templates, 7-Sheet XLSX & Full Signoff Roundtrip
# ---------------------------------------------------------------------------


def test_e2e_templates_7sheet_xlsx_zero_diagnostico_and_signoff_roundtrip(tmp_path: Path) -> None:
    assert normalize_case_status("Realizada") == "REALIZADA"
    assert normalize_case_status("Cancelada") == "SUSPENDIDA"
    assert normalize_case_status("Sin Casos") == "BLOQUE_VACIO"
    assert normalize_case_status("desconocido") is None

    # Standalone template run
    out_standalone = tmp_path / "out_standalone"
    rep_standalone = run_or_block_audit(or_blocks_csv=TPL_BLOCKS, out_dir=out_standalone)
    assert rep_standalone["blocks_audited"] == 5
    assert rep_standalone["conservation_verified"] is True

    # Full run with calendar + financial tariffs + org_id
    out_dir = tmp_path / "out_full"
    report = run_or_block_audit(
        or_blocks_csv=TPL_BLOCKS,
        block_calendar_csv=TPL_CALENDAR,
        erp_profile="auto",
        org_id="CLINICA_A3_TEST",
        fcots_tolerance_min=Decimal("10"),
        turnover_target_min=Decimal("20"),
        turnover_alert_min=Decimal("45"),
        idle_cost_clp_hr=Decimal("480000"),
        overtime_cost_clp_hr=Decimal("600000"),
        out_dir=out_dir,
    )
    assert report["schema"] == "valar-or-block-audit/1"
    assert report["org_id"] == "CLINICA_A3_TEST"
    assert report["blocks_audited"] == 6
    assert report["conservation_verified"] is True
    assert report["event_chain"]["valid"] is True
    assert report["safe_staging_drafts_count"] > 0

    expected_files = (
        "or_block_audit_report.json",
        "or_block_audit_events.jsonl",
        "or_block_safe_staging_drafts.json",
        "acciones_productividad_pabellon.csv",
        "informe_ejecutivo_pabellon_bloques.md",
        "informe_ejecutivo_pabellon_bloques.xlsx",
    )
    for fname in expected_files:
        assert (out_dir / fname).is_file(), f"Missing output artifact {fname}"

    # Verify zero "diagnostico" across ALL 6 artifacts + zero floats/PHI
    assert_no_floats(report)
    assert_no_phi_or_samd(report)
    for fname in expected_files[:-1]:
        txt = (out_dir / fname).read_text(encoding="utf-8")
        assert "diagnostico" not in _strip_accents_lower(txt), f"Forbidden lexicon in {fname}"

    # Verify 7-sheet XLSX hygiene, SHA-256 parity, and readability via read_table_safe
    xlsx_path = out_dir / "informe_ejecutivo_pabellon_bloques.xlsx"
    actual_sha = hashlib.sha256(xlsx_path.read_bytes()).hexdigest()
    assert report["workbook_artifact"]["sha256"] == actual_sha
    assert report["workbook_artifact"]["sheets_count"] == 7
    sheets = list_xlsx_sheets(xlsx_path)
    assert tuple(sheets) == OR_BLOCK_XLSX_SHEETS

    with zipfile.ZipFile(xlsx_path, "r") as zf:
        names = zf.namelist()
        assert not any(n.lower().startswith("docprops/") for n in names)
        assert not any(n.lower().endswith("vbaproject.bin") for n in names)
        for info in zf.infolist():
            assert info.date_time == (2026, 1, 1, 0, 0, 0)
            xml_txt = zf.read(info.filename).decode("utf-8", errors="replace")
            assert "diagnostico" not in _strip_accents_lower(xml_txt)

    for sheet_name in OR_BLOCK_XLSX_SHEETS:
        fmt, hdrs, s_rows = read_table_safe(xlsx_path, sheet_name=sheet_name)
        assert fmt == "xlsx"
        assert len(hdrs) > 0
        if sheet_name != "Cuarentena":
            assert len(s_rows) > 0

    # Full signoff round-trip: verify_chain -> DEFER -> APPROVE -> expired APPROVE blocked -> summarize -> verify_chain
    events_jsonl = out_dir / "or_block_audit_events.jsonl"
    drafts_json = out_dir / "or_block_safe_staging_drafts.json"
    assert verify_chain(read_jsonl(events_jsonl)) == []

    drafts_bundle = json.loads(drafts_json.read_text(encoding="utf-8"))
    assert len(drafts_bundle["drafts"]) >= 2
    d0 = drafts_bundle["drafts"][0]
    d1 = drafts_bundle["drafts"][1]
    created_dt = datetime.fromisoformat(d0["created_at_utc"].replace("Z", "+00:00"))
    expires_dt = datetime.fromisoformat(d0["expires_at_utc"].replace("Z", "+00:00"))

    r_defer = record_draft_signoff(
        events_jsonl,
        draft_id=d0["draft_id"],
        decision="DEFER",
        actor_id="DIR_PABELLON_01",
        reason="Pendiente verificacion de turno con CEYE",
        as_of_utc=created_dt + timedelta(seconds=60),
        drafts_json=drafts_json,
    )
    assert r_defer["decision"] == "DEFER"
    assert r_defer["org_id"] == "CLINICA_A3_TEST"

    r_approve = record_draft_signoff(
        events_jsonl,
        draft_id=d0["draft_id"],
        decision="APPROVE",
        actor_id="DIR_PABELLON_01",
        reason="Confirmado con jefatura de pabellon",
        as_of_utc=created_dt + timedelta(seconds=120),
        drafts_json=drafts_json,
    )
    assert r_approve["decision"] == "APPROVE"
    assert r_approve["expired_at_decision"] is False

    # Expired APPROVE on d1 blocked; expired REJECT allowed
    with pytest.raises(ValueError, match="TTL expired"):
        record_draft_signoff(
            events_jsonl,
            draft_id=d1["draft_id"],
            decision="APPROVE",
            actor_id="DIR_PABELLON_01",
            reason="Intento tardio",
            as_of_utc=expires_dt + timedelta(seconds=1),
            drafts_json=drafts_json,
        )

    r_reject = record_draft_signoff(
        events_jsonl,
        draft_id=d1["draft_id"],
        decision="REJECT",
        actor_id="DIR_PABELLON_01",
        reason="Rechazado fuera de ventana",
        as_of_utc=expires_dt + timedelta(seconds=10),
        drafts_json=drafts_json,
    )
    assert r_reject["expired_at_decision"] is True

    summary = summarize_draft_signoffs(
        events_jsonl,
        as_of_utc=expires_dt + timedelta(seconds=20),
    )
    assert summary["org_id"] == "CLINICA_A3_TEST"
    assert summary["status_counts"]["APPROVED"] == 1
    assert summary["status_counts"]["REJECTED"] == 1
    assert summary["chain_valid"] is True
    assert verify_chain(read_jsonl(events_jsonl)) == []

    # Formula injection neutralization in action CSV and XLSX
    formula_csv = _write_csv(
        tmp_path / "formula_test.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_prog_inicio;hora_prog_fin;causa_suspension",
            "2026-10-05;=PAB_EVIL;+BLK_1;08:00;16:00;@CASE_FORMULA;SUSPENDIDA;08:00;09:30;CEYE autoclave",
        ],
    )
    out_formula = tmp_path / "out_formula"
    run_or_block_audit(or_blocks_csv=formula_csv, out_dir=out_formula)
    act_text = (out_formula / "acciones_productividad_pabellon.csv").read_text(encoding="utf-8-sig")
    assert "'@CASE_FORMULA" in act_text
    _, _, susp_sheet_rows = read_table_safe(
        out_formula / "informe_ejecutivo_pabellon_bloques.xlsx",
        sheet_name="Suspensiones",
    )
    assert susp_sheet_rows[0]["pabellon"] == "'=PAB_EVIL"
    assert susp_sheet_rows[0]["bloque_id"] == "'+BLK_1"
    assert susp_sheet_rows[0]["case_id_anon"] == "'@CASE_FORMULA"


def test_phase4_aud401_to_aud404_regressions(tmp_path: Path) -> None:
    """Regression suite for Phase 4 adversarial findings AUD-401, AUD-402, AUD-403, and AUD-404."""
    # AUD-401 + AUD-402: Suspension precedes first executed case in block + parametric CLP rates
    # Block 08:00-16:00 (480 min):
    # - Case 1: 08:00-09:00 SUSPENDIDA (CEYE) -> 60 min unrecovered
    # - Case 2: 09:15-10:30 REALIZADA -> fcots_raw_delay_min=75, fcots_suspended_overlap_min=60,
    #   atraso_primer_caso_min=15 (net non-suspended delay!)
    p_fcots = _write_csv(
        tmp_path / "aud402_fcots_susp.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_prog_inicio;hora_prog_fin;hora_real_inicio;hora_real_fin;causa_suspension",
            "2026-10-08;PAB_01;BLK_M;08:00;16:00;C_SUSP;SUSPENDIDA;08:00;09:00;;;CEYE autoclave",
            "2026-10-08;PAB_01;BLK_M;08:00;16:00;C_EXEC;REALIZADA;09:15;10:30;09:15;10:30;",
        ],
    )
    # Default MINUTES_ONLY valuation_basis (AUD-401)
    out_min_only = tmp_path / "out_min_only"
    rep_min = run_or_block_audit(or_blocks_csv=p_fcots, out_dir=out_min_only)
    assert rep_min["or_block_audit"]["financial_valuation"]["valuation_basis"] == "MINUTES_ONLY"
    _, _, res_min_rows = read_table_safe(
        out_min_only / "informe_ejecutivo_pabellon_bloques.xlsx",
        sheet_name="Resumen",
    )
    assert any(
        r["metrica"] == "valuation_basis" and r["valor"] == "MINUTES_ONLY" for r in res_min_rows
    )

    # Parametric CLP rate = 600,000 CLP/hr (10,000 CLP/min)
    out_clp = tmp_path / "out_clp"
    rep_clp = run_or_block_audit(
        or_blocks_csv=p_fcots,
        idle_cost_clp_hr=Decimal("600000"),
        out_dir=out_clp,
    )
    audit = rep_clp["or_block_audit"]
    fin = audit["financial_valuation"]
    assert fin["valuation_basis"] == "PARAMETRIC_USER_SUPPLIED_RATE"
    assert fin["suspension_cost_clp"] == "600000.00"
    assert fin["fcots_delay_cost_clp"] == "150000.00"
    md_clp = (out_clp / "informe_ejecutivo_pabellon_bloques.md").read_text(encoding="utf-8")
    assert "PARAMETRIC_USER_SUPPLIED_RATE" in md_clp
    _, _, res_clp_rows = read_table_safe(
        out_clp / "informe_ejecutivo_pabellon_bloques.xlsx",
        sheet_name="Resumen",
    )
    assert any(
        r["metrica"] == "valuation_basis" and r["valor"] == "PARAMETRIC_USER_SUPPLIED_RATE"
        for r in res_clp_rows
    )

    blk = audit["bloques_dia"][0]
    assert blk["has_in_block_execution"] is True
    assert blk["fcots_raw_delay_min"] == "75"
    assert blk["fcots_suspended_overlap_min"] == "60"
    assert blk["atraso_primer_caso_min"] == "15"

    # Recambios_y_Atrasos XLSX sheet MUST preserve brutos - suspendidos == netos (75 - 60 == 15)
    _, _, rec_rows = read_table_safe(
        out_clp / "informe_ejecutivo_pabellon_bloques.xlsx",
        sheet_name="Recambios_y_Atrasos",
    )
    fcots_sheet_rows = [r for r in rec_rows if r["tipo_evento"] == "FCOTS_PRIMER_CASO"]
    assert len(fcots_sheet_rows) == 1
    assert Decimal(fcots_sheet_rows[0]["minutos_brutos"]) == Decimal("75")
    assert Decimal(fcots_sheet_rows[0]["minutos_suspendidos_en_brecha"]) == Decimal("60")
    assert Decimal(fcots_sheet_rows[0]["minutos_netos"]) == Decimal("15")

    # acciones_productividad_pabellon.csv MUST NOT double-count the 60 suspended minutes in FCOTS CLP
    _, _, action_rows = read_table_safe(out_clp / "acciones_productividad_pabellon.csv")
    by_type = {r["tipo_hallazgo"]: r for r in action_rows}
    assert Decimal(by_type["SUSPENSION_CEYE_ESTERILIZACION"]["minutos_impacto"]) == Decimal("60")
    assert Decimal(by_type["SUSPENSION_CEYE_ESTERILIZACION"]["costo_estimado_clp"]) == Decimal("600000.00")
    assert Decimal(by_type["FCOTS_LATE_START"]["minutos_impacto"]) == Decimal("15")
    assert Decimal(by_type["FCOTS_LATE_START"]["costo_estimado_clp"]) == Decimal("150000.00")

    # AUD-402 edge: sole case executed strictly AFTER block end (has_in_block_execution=False)
    p_post = _write_csv(
        tmp_path / "aud402_post_only.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin",
            "2026-10-08;PAB_02;BLK_POST;08:00;12:00;C_POST;REALIZADA;12:15;13:00",
        ],
    )
    out_post = tmp_path / "out_post"
    rep_post = run_or_block_audit(
        or_blocks_csv=p_post,
        idle_cost_clp_hr=Decimal("600000"),
        out_dir=out_post,
    )
    assert rep_post["or_block_audit"]["bloques_dia"][0]["has_in_block_execution"] is False
    _, _, rec_post_rows = read_table_safe(
        out_post / "informe_ejecutivo_pabellon_bloques.xlsx",
        sheet_name="Recambios_y_Atrasos",
    )
    assert [r for r in rec_post_rows if r["tipo_evento"] == "FCOTS_PRIMER_CASO"] == []
    _, _, act_post_rows = read_table_safe(out_post / "acciones_productividad_pabellon.csv")
    fcots_post = [r for r in act_post_rows if r["tipo_hallazgo"] == "FCOTS_LATE_START"]
    assert len(fcots_post) == 1
    assert Decimal(fcots_post[0]["minutos_impacto"]) == Decimal("0")
    assert Decimal(fcots_post[0]["costo_estimado_clp"]) == Decimal("0.00")

    # AUD-403: Overtime case 24:00 -> 01:00 after block 16:00 -> 24:00 (CSV and real .xlsx serial=1.0)
    p_2400_csv = _write_csv(
        tmp_path / "aud403_2400.csv",
        [
            "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin",
            "2026-10-08;PAB_01;BLK_PM;16:00;24:00;C_OT_2400;REALIZADA;24:00;01:00",
        ],
    )
    res_2400 = audit_or_blocks(p_2400_csv)
    assert res_2400["valid_rows"] == 1
    assert res_2400["quarantined_rows"] == 0
    assert res_2400["conservation"]["conserved"] is True
    assert res_2400["bloques_dia"][0]["sobretiempo_ocupado_min"] == "60"

    styles_numfmt20 = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<styleSheet xmlns="{_NS_MAIN}">'
        '<cellXfs count="2">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0"/>'
        '<xf numFmtId="20" fontId="0" fillId="0" borderId="0" applyNumberFormat="1"/>'
        "</cellXfs></styleSheet>"
    )
    sheet_2400 = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1">'
        '<c r="A1" t="inlineStr"><is><t>fecha</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>pabellon</t></is></c>'
        '<c r="C1" t="inlineStr"><is><t>bloque_id</t></is></c>'
        '<c r="D1" t="inlineStr"><is><t>hora_inicio_bloque</t></is></c>'
        '<c r="E1" t="inlineStr"><is><t>hora_fin_bloque</t></is></c>'
        '<c r="F1" t="inlineStr"><is><t>case_id_anon</t></is></c>'
        '<c r="G1" t="inlineStr"><is><t>estado_caso</t></is></c>'
        '<c r="H1" t="inlineStr"><is><t>hora_real_inicio</t></is></c>'
        '<c r="I1" t="inlineStr"><is><t>hora_real_fin</t></is></c>'
        "</row>"
        '<row r="2">'
        '<c r="A2" t="inlineStr"><is><t>2026-10-08</t></is></c>'
        '<c r="B2" t="inlineStr"><is><t>PAB_01</t></is></c>'
        '<c r="C2" t="inlineStr"><is><t>BLK_PM</t></is></c>'
        '<c r="D2" s="1"><v>0.6666666667</v></c>'
        '<c r="E2" s="1"><v>1.0</v></c>'
        '<c r="F2" t="inlineStr"><is><t>C_OT_XLSX</t></is></c>'
        '<c r="G2" t="inlineStr"><is><t>REALIZADA</t></is></c>'
        '<c r="H2" s="1"><v>1.0</v></c>'
        '<c r="I2" s="1"><v>0.0416666667</v></c>'
        "</row>"
        "</sheetData></worksheet>"
    )
    xlsx_2400 = _build_real_xlsx(
        tmp_path / "aud403_2400.xlsx",
        sheets={"Bloques": sheet_2400},
        styles_xml=styles_numfmt20,
    )
    res_xlsx_2400 = audit_or_blocks(xlsx_2400)
    assert res_xlsx_2400["valid_rows"] == 1
    assert res_xlsx_2400["quarantined_rows"] == 0
    assert res_xlsx_2400["conservation"]["conserved"] is True
    assert res_xlsx_2400["bloques_dia"][0]["sobretiempo_ocupado_min"] == "60"

    # AUD-404: PHI in orphan calendar_sheet_name raises ClinicalBoundaryViolationError BEFORE ValueError
    with pytest.raises(ClinicalBoundaryViolationError):
        audit_or_blocks(p_2400_csv, calendar_sheet_name="PatientMRN_Orphan")
    with pytest.raises(ClinicalBoundaryViolationError):
        run_or_block_audit(
            or_blocks_csv=p_2400_csv,
            calendar_sheet_name="PatientMRN_Orphan",
            out_dir=tmp_path / "out_orphan_phi",
        )
