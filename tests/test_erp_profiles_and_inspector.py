"""Rama 2 Tests: ERP Profiles, Pre-Flight Inspector, and Sanitized Quarantine Tracking."""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import zipfile

import pytest

from valar.core import (
    ClinicalBoundaryViolationError,
    assert_no_floats,
    assert_no_phi_or_samd,
    canonical_sha256,
    resolve_columns,
    write_xlsx_safe,
)
from valar.modules.supply_clinic import (
    analyze_procurement_pareto,
    audit_kardex_fefo,
    audit_or_consignment,
    audit_or_consignment_3way,
    audit_price_dispersion,
)
from valar.modules.supply_clinic.erp_profiles import (
    INTERNAL_TABLE_KINDS,
    SUPPORTED_ERP_PROFILES,
    get_profile_spec,
    normalize_column_key,
    resolve_erp_profile,
)
from valar.modules.supply_clinic.inspector import (
    INSPECTABLE_TABLE_KINDS,
    _RECOGNIZED_CURRENCY_CODES,
    _sanitize_currency_code,
    inspect_input_file,
)
from valar.modules.supply_clinic.quarantine import (
    QUARANTINE_REASON_PRECEDENCE,
    QuarantineRecorder,
    classify_agreed_price_row,
    classify_consignment_1way_row,
    classify_po_dispersion_row,
    classify_po_pareto_row,
)

ROOT = Path(__file__).resolve().parents[1]
TPL_DIR = ROOT / "plantillas_operador"

_NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"


def _write_csv(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_raw_xlsx_with_sheet_name(path: Path, sheet_name: str) -> Path:
    """Create a minimal .xlsx archive with an arbitrary sheet name (for PHI rejection tests)."""
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<workbook xmlns="{_NS_MAIN}" xmlns:r="{_NS_REL}">'
        f'<sheets><sheet name="{sheet_name}" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<Relationships xmlns="{_NS_PKG_REL}">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}"><sheetData>'
        '<row r="1"><c r="A1" t="inlineStr"><is><t>sku</t></is></c></row>'
        "</sheetData></worksheet>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", wb_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml.encode("utf-8"))
    return path


# ---------------------------------------------------------------------------
# 1. ERP Profiles Registry, Zero PHI Collisions & SAP Disjointness (AUD-004/009)
# ---------------------------------------------------------------------------


def test_all_erp_profiles_and_tables_have_zero_phi_or_samd_collisions() -> None:
    assert SUPPORTED_ERP_PROFILES == ("auto", "generic", "medisyn", "trakcare", "sap")
    assert len(INTERNAL_TABLE_KINDS) == 9

    for profile in ("generic", "medisyn", "trakcare", "sap"):
        for table_kind in INTERNAL_TABLE_KINDS:
            spec = get_profile_spec(table_kind, profile)
            assert spec.profile == profile
            assert spec.table_kind == table_kind

            all_keys: list[str] = []
            for canon, aliases in spec.alias_map.items():
                all_keys.append(canon)
                all_keys.extend(aliases)
            assert_no_phi_or_samd(all_keys, as_keys=True)

            if spec.structural_cols is not None:
                assert_no_phi_or_samd(list(spec.structural_cols), as_keys=True)
            if spec.corporate_rut_cols:
                assert_no_phi_or_samd(list(spec.corporate_rut_cols), as_keys=True)

            # Verify zero intra-profile alias ambiguity in resolve_columns
            resolve_columns([], [], spec.alias_map, required=())

            # Security invariants: structural_cols ONLY on po_pareto; corporate_rut_cols ONLY on PO/agreed_prices
            if table_kind == "po_pareto":
                assert spec.structural_cols is not None and len(spec.structural_cols) > 0
            else:
                assert spec.structural_cols is None

            if table_kind in ("po_pareto", "po_dispersion", "agreed_prices"):
                assert len(spec.corporate_rut_cols) > 0
            else:
                assert spec.corporate_rut_cols == ()


def test_auto_profile_detection_tie_fallback_and_validation() -> None:
    assert resolve_erp_profile(["cod_prestacion_insumo", "bodega_medisyn"], "po_pareto", "auto") == "medisyn"
    assert resolve_erp_profile(["stock_item_code", "receiving_location"], "po_dispersion", "auto") == "trakcare"
    assert resolve_erp_profile(["MATNR", "LGORT", "EBELN"], "po_pareto", "auto") == "sap"
    assert resolve_erp_profile(["sku", "cantidad", "monto_neto"], "po_pareto", "auto") == "generic"

    # Tie (1 Medisyn signature vs 1 SAP signature) falls back deterministically to generic
    assert resolve_erp_profile(["bodega_medisyn", "MATNR"], "po_pareto", "auto") == "generic"
    # Explicit profile bypasses auto detection while extending generic aliases
    assert resolve_erp_profile(["sku", "cantidad", "monto_neto"], "po_pareto", "sap") == "sap"

    with pytest.raises(ValueError):
        resolve_erp_profile(["sku"], "po_pareto", "oracle")
    with pytest.raises(ValueError):
        resolve_erp_profile(["sku"], "unknown_table", "auto")
    with pytest.raises(ValueError):
        get_profile_spec("po_pareto", "auto")


def test_sap_werks_lgort_disjoint_and_outflow_codes() -> None:
    for po_kind in ("po_pareto", "po_dispersion"):
        spec = get_profile_spec(po_kind, "sap")
        all_norms = {
            normalize_column_key(a)
            for canon, aliases in spec.alias_map.items()
            for a in (canon, *aliases)
        }
        assert "lgort" in {normalize_column_key(a) for a in spec.alias_map["bodega"]}
        assert "werks" not in all_norms
        assert "lifnr" in {normalize_column_key(a) for a in spec.corporate_rut_cols}

    for inv_kind in ("kardex", "movements"):
        spec = get_profile_spec(inv_kind, "sap")
        assert "werks" in {normalize_column_key(a) for a in spec.alias_map["hospital_id"]}
        assert "lgort" in {normalize_column_key(a) for a in spec.alias_map["bodega"]}

    mov_spec = get_profile_spec("movements", "sap")
    assert {"201", "261", "601"}.issubset(mov_spec.outflow_movement_types)
    assert "202" not in mov_spec.outflow_movement_types
    assert "262" not in mov_spec.outflow_movement_types
    assert "602" not in mov_spec.outflow_movement_types


# ---------------------------------------------------------------------------
# 2. End-to-End ERP Profiles & Corporate vs Personal RUT Boundaries
# ---------------------------------------------------------------------------


def test_sap_po_werks_lgort_and_lifnr_corporate_vs_personal_rut(tmp_path: Path) -> None:
    sap_po = _write_csv(
        tmp_path / "sap_po_corp.csv",
        [
            "EBELN;LIFNR;MATNR;WERKS;LGORT;MENGE;NETPR;NETWR;WAERS;BEDAT",
            "4500001;76.123.456-7;SKU-SAP-1;1000;ALM1;10;5000;50000;CLP;2026-10-01",
            "4500002;76.123.456-7;SKU-SAP-1;1000;ALM2;5;6500;32500;CLP;2026-10-02",
        ],
    )
    medisyn_agreed = _write_csv(
        tmp_path / "medisyn_agreed.csv",
        [
            "cod_prestacion_insumo;rut_prestador_juridico;precio_convenio_medisyn;moneda_medisyn",
            "SKU-SAP-1;76.123.456-7;5000;CLP",
        ],
    )

    pareto_res = analyze_procurement_pareto(sap_po, erp_profile="auto")
    assert pareto_res["erp_profile_resolved"] == "sap"
    assert pareto_res["conservation"]["conserved"] is True
    assert pareto_res["total_clp_spend"] == "82500"
    assert "76.123.456-7" not in json.dumps(pareto_res)
    assert_no_floats(pareto_res)
    assert_no_phi_or_samd(pareto_res)

    # Independent per-file auto resolution: SAP PO + Medisyn agreed_prices
    disp_res = audit_price_dispersion(sap_po, medisyn_agreed, erp_profile="auto")
    assert disp_res["erp_profile_resolved"] == "sap"
    assert disp_res["agreed_prices_erp_profile_resolved"] == "medisyn"
    assert disp_res["conservation"]["conserved"] is True
    assert disp_res["buckets"]["off_contract_overprice_lines"] == 1
    assert "76.123.456-7" not in json.dumps(disp_res)

    # Without agreed_prices_csv, agreed_prices_erp_profile_resolved is omitted
    disp_no_agreed = audit_price_dispersion(sap_po, erp_profile="auto")
    assert "agreed_prices_erp_profile_resolved" not in disp_no_agreed

    # Personal RUT (< 50_000_000) in LIFNR MUST fail closed in both modules under auto
    sap_personal = _write_csv(
        tmp_path / "sap_po_personal.csv",
        [
            "EBELN;LIFNR;MATNR;WERKS;LGORT;MENGE;NETPR;NETWR;WAERS;BEDAT",
            "4500001;12.345.678-9;SKU-SAP-1;1000;ALM1;10;5000;50000;CLP;2026-10-01",
        ],
    )
    with pytest.raises(ClinicalBoundaryViolationError):
        analyze_procurement_pareto(sap_personal, erp_profile="auto")
    with pytest.raises(ClinicalBoundaryViolationError):
        audit_price_dispersion(sap_personal, erp_profile="auto")


def test_medisyn_and_trakcare_po_and_agreed_rut_boundaries(tmp_path: Path) -> None:
    tc_po = _write_csv(
        tmp_path / "trakcare_po.csv",
        [
            "po_number_tc;vendor_tax_id;stock_item_code;receiving_location;order_qty_tc;unit_cost_tc;line_total_tc;currency_code_tc",
            "PO-TC-1;77.888.999-K;TC-SKU-1;LOC-OR;4;10000;40000;CLP",
        ],
    )
    res_tc = audit_price_dispersion(tc_po, erp_profile="auto")
    assert res_tc["erp_profile_resolved"] == "trakcare"
    assert res_tc["conservation"]["conserved"] is True
    assert "77.888.999-K" not in json.dumps(res_tc)

    tc_personal = _write_csv(
        tmp_path / "trakcare_po_personal.csv",
        [
            "po_number_tc;vendor_tax_id;stock_item_code;receiving_location;order_qty_tc;unit_cost_tc;line_total_tc",
            "PO-TC-1;15.432.100-5;TC-SKU-1;LOC-OR;4;10000;40000",
        ],
    )
    with pytest.raises(ClinicalBoundaryViolationError):
        audit_price_dispersion(tc_personal, erp_profile="auto")

    med_personal_agreed = _write_csv(
        tmp_path / "medisyn_agreed_personal.csv",
        [
            "cod_prestacion_insumo;rut_prestador_juridico;precio_convenio_medisyn",
            "TC-SKU-1;15.432.100-5;9000",
        ],
    )
    with pytest.raises(ClinicalBoundaryViolationError):
        audit_price_dispersion(tc_po, med_personal_agreed, erp_profile="auto")


def test_kardex_and_movements_sap_201_261_601_and_mixed_erps(tmp_path: Path) -> None:
    sap_kardex = _write_csv(
        tmp_path / "sap_kardex.csv",
        [
            "WERKS;LGORT;MATNR;VEN_SAP;CHARG;LABST;DTE_SAP;VERPR",
            "HOSP1;BOD1;MAT-01;VITAL;CHG-A;60;10;1000",
        ],
    )
    # 5-day window (Nov 1..5): outflows 201(10) + 261(15) + 601(5) = 30 -> 6/day;
    # 101(100) and reversals 202(5)/262(5)/602(5) are NOT counted as outflows or netted.
    sap_movs = _write_csv(
        tmp_path / "sap_movs.csv",
        [
            "WERKS;LGORT;MATNR;BUDAT;BWART;MENGE",
            "HOSP1;BOD1;MAT-01;2026-11-01;101;100",
            "HOSP1;BOD1;MAT-01;2026-11-01;201;10",
            "HOSP1;BOD1;MAT-01;2026-11-02;261;15",
            "HOSP1;BOD1;MAT-01;2026-11-03;601;5",
            "HOSP1;BOD1;MAT-01;2026-11-04;202;5",
            "HOSP1;BOD1;MAT-01;2026-11-04;262;5",
            "HOSP1;BOD1;MAT-01;2026-11-05;602;5",
        ],
    )
    res_sap = audit_kardex_fefo(sap_kardex, movements_file=sap_movs, erp_profile="auto")
    assert res_sap["erp_profile_resolved"] == "sap"
    assert res_sap["movements_erp_profile_resolved"] == "sap"
    assert res_sap["conserved"] is True
    assert res_sap["movements_window_days"] == 5
    # 6 units/day * 10 dte = 60 consumable, 0 at risk
    assert res_sap["total_consumable_before_expiry_units"] == "60"
    assert res_sap["total_at_risk_expiry_units"] == "0"

    # Mixed independent per-file auto resolution: Medisyn kardex + TrakCare movements
    med_kardex = _write_csv(
        tmp_path / "med_kardex.csv",
        [
            "sucursal_medisyn;bodega_medisyn;cod_prestacion_insumo;clasif_ven_medisyn;lote_medisyn;saldo_medisyn;dias_venc_medisyn;costo_promedio_medisyn",
            "CLIN1;FARM1;MED-01;ESENCIAL;LM-1;20;5;500",
        ],
    )
    tc_movs = _write_csv(
        tmp_path / "tc_movs.csv",
        [
            "hospital_code_tc;receiving_location;stock_item_code;trans_date_tc;trans_type_tc;trans_qty_tc",
            "CLIN1;FARM1;MED-01;2026-11-01;ISSUE;10",
            "CLIN1;FARM1;MED-01;2026-11-05;DISPENSE;10",
        ],
    )
    res_mix = audit_kardex_fefo(med_kardex, movements_file=tc_movs, erp_profile="auto")
    assert res_mix["erp_profile_resolved"] == "medisyn"
    assert res_mix["movements_erp_profile_resolved"] == "trakcare"
    assert res_mix["conserved"] is True
    assert res_mix["total_consumable_before_expiry_units"] == "20"


@pytest.mark.parametrize(
    ("table_kind", "header", "row"),
    [
        (
            "kardex",
            "WERKS;LGORT;MATNR;VEN_SAP;CHARG;LABST;DTE_SAP",
            "H1;B1;76.123.456-7;VITAL;L1;10;30",
        ),
        (
            "movements",
            "WERKS;LGORT;MATNR;BUDAT;BWART;MENGE",
            "H1;B1;76.123.456-7;2026-11-01;201;5",
        ),
        (
            "consignment",
            "case_id_anon;sku;proveedor;qty_used_or;qty_billed_patient_account;qty_invoiced_vendor;invoiced_unit_price_clp",
            "C1;S1;76.123.456-7;1;1;1;1000",
        ),
        (
            "or_usage",
            "case_id_anon;sku;proveedor;qty_used_or",
            "C1;S1;76.123.456-7;1",
        ),
        (
            "account_charges",
            "case_id_anon;sku;pabellon;qty_billed_patient_account",
            "C1;S1;76.123.456-7;1",
        ),
        (
            "vendor_invoices",
            "case_id_anon;sku;proveedor;qty_invoiced_vendor;invoiced_unit_price_clp",
            "C1;S1;76.123.456-7;1;1000",
        ),
    ],
)
def test_corporate_rut_blocked_on_zero_rut_tables(
    tmp_path: Path,
    table_kind: str,
    header: str,
    row: str,
) -> None:
    csv_path = _write_csv(tmp_path / f"{table_kind}_corp_rut.csv", [header, row])
    with pytest.raises(ClinicalBoundaryViolationError):
        inspect_input_file(csv_path, table_kind=table_kind)

    if table_kind == "kardex":
        with pytest.raises(ClinicalBoundaryViolationError):
            audit_kardex_fefo(csv_path)
    elif table_kind == "movements":
        with pytest.raises(ClinicalBoundaryViolationError):
            audit_kardex_fefo(TPL_DIR / "plantilla_kardex_farmacia_ven_anon.csv", movements_file=csv_path)
    elif table_kind == "consignment":
        with pytest.raises(ClinicalBoundaryViolationError):
            audit_or_consignment(csv_path)
    elif table_kind == "or_usage":
        with pytest.raises(ClinicalBoundaryViolationError):
            audit_or_consignment_3way(
                csv_path,
                TPL_DIR / "plantilla_cargos_cuenta_anon.csv",
                TPL_DIR / "plantilla_facturas_consignacion_anon.csv",
            )
    elif table_kind == "account_charges":
        with pytest.raises(ClinicalBoundaryViolationError):
            audit_or_consignment_3way(
                TPL_DIR / "plantilla_uso_pabellon_anon.csv",
                csv_path,
                TPL_DIR / "plantilla_facturas_consignacion_anon.csv",
            )
    elif table_kind == "vendor_invoices":
        with pytest.raises(ClinicalBoundaryViolationError):
            audit_or_consignment_3way(
                TPL_DIR / "plantilla_uso_pabellon_anon.csv",
                TPL_DIR / "plantilla_cargos_cuenta_anon.csv",
                csv_path,
            )


def test_invalid_erp_profile_rejected_across_all_modules() -> None:
    with pytest.raises(ValueError):
        analyze_procurement_pareto(TPL_DIR / "plantilla_compras_clinica_anon.csv", erp_profile="oracle")
    with pytest.raises(ValueError):
        audit_price_dispersion(TPL_DIR / "plantilla_compras_clinica_anon.csv", erp_profile="oracle")
    with pytest.raises(ValueError):
        audit_kardex_fefo(TPL_DIR / "plantilla_kardex_farmacia_ven_anon.csv", erp_profile="oracle")
    with pytest.raises(ValueError):
        audit_or_consignment(TPL_DIR / "plantilla_consignacion_pabellon_anon.csv", erp_profile="oracle")
    with pytest.raises(ValueError):
        audit_or_consignment_3way(
            TPL_DIR / "plantilla_uso_pabellon_anon.csv",
            TPL_DIR / "plantilla_cargos_cuenta_anon.csv",
            TPL_DIR / "plantilla_facturas_consignacion_anon.csv",
            erp_profile="oracle",
        )
    with pytest.raises(ValueError):
        inspect_input_file(
            TPL_DIR / "plantilla_compras_clinica_anon.csv",
            table_kind="po",
            erp_profile="oracle",
        )


# ---------------------------------------------------------------------------
# 3. Pre-Flight Inspector (AUD-005, AUD-013)
# ---------------------------------------------------------------------------


def test_inspector_all_8_templates_ready_for_audit() -> None:
    assert len(INSPECTABLE_TABLE_KINDS) == 8
    tpl_map = {
        "po": TPL_DIR / "plantilla_compras_clinica_anon.csv",
        "agreed_prices": TPL_DIR / "plantilla_precios_convenio_clinica_anon.csv",
        "kardex": TPL_DIR / "plantilla_kardex_farmacia_ven_anon.csv",
        "movements": TPL_DIR / "plantilla_movimientos_kardex_anon.csv",
        "consignment": TPL_DIR / "plantilla_consignacion_pabellon_anon.csv",
        "or_usage": TPL_DIR / "plantilla_uso_pabellon_anon.csv",
        "account_charges": TPL_DIR / "plantilla_cargos_cuenta_anon.csv",
        "vendor_invoices": TPL_DIR / "plantilla_facturas_consignacion_anon.csv",
    }
    assert set(tpl_map.keys()) == set(INSPECTABLE_TABLE_KINDS)

    for kind, path in tpl_map.items():
        rep = inspect_input_file(path, table_kind=kind, erp_profile="auto")
        assert rep["ready_for_audit"] is True
        assert rep["resolved_erp_profile"] == "generic"
        assert rep["unmapped_headers_count"] == 0
        assert rep["validation_errors"] == []
        assert rep["alias_collision_error"] is None
        assert rep["missing_required_columns"] == []
        assert rep["unrecognized_currency_rows"] == 0
        assert sum(rep["quarantine_reasons"].values()) == rep["estimated_quarantined_rows"]
        assert_no_floats(rep)
        assert_no_phi_or_samd(rep)
        assert len(rep["canonical_sha256"]) == 64


def test_inspector_xlsx_multisheet_doc_order_and_phi_sheet_rejection(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "medisyn_multi.xlsx"
    write_xlsx_safe(
        xlsx_path,
        {
            "Zeta_Portada": (["nota"], [["resumen"]]),
            "Alpha_Compras": (
                [
                    "folio_oc_medisyn",
                    "cod_prestacion_insumo",
                    "bodega_medisyn",
                    "cantidad_medisyn",
                    "precio_unitario_medisyn",
                    "monto_neto_medisyn",
                    "moneda_medisyn",
                ],
                [
                    ["OC-1", "INS-1", "BOD-1", 5, Decimal("12.50"), Decimal("62.50"), "CLF"],
                    ["OC-2", "INS-2", "BOD-1", 2, 1000, 2000, "USD"],
                ],
            ),
        },
    )
    rep = inspect_input_file(xlsx_path, table_kind="po", sheet_name="Alpha_Compras")
    assert rep["file_format"] == "xlsx"
    assert rep["available_sheets"] == ["Zeta_Portada", "Alpha_Compras"]
    assert rep["selected_sheet"] == "Alpha_Compras"
    assert rep["resolved_erp_profile"] == "medisyn"
    assert rep["ready_for_audit"] is True
    assert rep["currencies_detected"] == ["UF", "USD"]
    assert rep["needs_fx_rates"] == ["UF", "USD"]

    phi_xlsx = _write_raw_xlsx_with_sheet_name(tmp_path / "phi_sheet.xlsx", "PatientMRN_Data")
    with pytest.raises(ClinicalBoundaryViolationError):
        inspect_input_file(phi_xlsx, table_kind="po")


def test_inspector_po_strict_intersection_full_phi_scan_and_currency_sanitization(tmp_path: Path) -> None:
    # Missing cantidad & sku -> valid for pareto alone, rejected by PO strict intersection
    po_pareto_only = _write_csv(tmp_path / "po_pareto_only.csv", ["monto_neto;moneda", "50000;CLP"])
    rep_missing = inspect_input_file(po_pareto_only, table_kind="po")
    assert rep_missing["ready_for_audit"] is False
    assert "cantidad" in rep_missing["missing_required_columns"]
    assert "sku" in rep_missing["missing_required_columns"]

    # Alias collision in po_dispersion (bodega + UnidadCompra)
    po_collision = _write_csv(
        tmp_path / "po_collision.csv",
        ["sku;cantidad;precio_unitario;bodega;UnidadCompra", "S1;2;100;B1;UC1"],
    )
    rep_coll = inspect_input_file(po_collision, table_kind="po")
    assert rep_coll["ready_for_audit"] is False
    assert rep_coll["alias_collision_error"] == "Column alias collision for canonical field 'bodega'"

    # Extra unmapped column carrying personal RUT must fail closed (structural_cols=None)
    po_phi_extra = _write_csv(
        tmp_path / "po_phi_extra.csv",
        ["sku;cantidad;precio_unitario;monto_neto;observaciones", "S1;1;100;100;12.345.678-9"],
    )
    with pytest.raises(ClinicalBoundaryViolationError):
        inspect_input_file(po_phi_extra, table_kind="po")

    # Malformed currency cell must NEVER echo raw text in currencies_detected
    po_bad_cur = _write_csv(
        tmp_path / "po_bad_cur.csv",
        ["sku;cantidad;precio_unitario;monto_neto;moneda", "S1;1;100;100;RAW_SECRET_CUR_999"],
    )
    rep_cur = inspect_input_file(po_bad_cur, table_kind="po")
    assert "RAW_SECRET_CUR_999" not in json.dumps(rep_cur)
    assert rep_cur["currencies_detected"] == []
    assert rep_cur["unrecognized_currency_rows"] == 1
    assert rep_cur["ready_for_audit"] is True


def test_inspector_kardex_aud013_and_fail_closed_validation_errors(tmp_path: Path) -> None:
    # AUD-013: missing daily_demand column -> ready_for_audit=True, needs_movements_file=True, 0 validation_errors
    k_no_col = _write_csv(
        tmp_path / "k_no_col.csv",
        [
            "hospital_id;bodega;sku;ven_class;lot_id;quantity;days_to_expiry",
            "H1;B1;SKU1;VITAL;L1;10;30",
        ],
    )
    rep_no_col = inspect_input_file(k_no_col, table_kind="kardex")
    assert rep_no_col["ready_for_audit"] is True
    assert rep_no_col["needs_movements_file"] is True
    assert rep_no_col["validation_errors"] == []

    # Blank daily_demand on one group -> ready_for_audit=True, needs_movements_file=True
    k_blank_group = _write_csv(
        tmp_path / "k_blank_group.csv",
        [
            "hospital_id;bodega;sku;ven_class;lot_id;quantity;daily_demand;days_to_expiry",
            "H1;B1;SKU1;VITAL;L1;10;5;30",
            "H1;B1;SKU2;ESENCIAL;L2;20;;45",
        ],
    )
    rep_blank = inspect_input_file(k_blank_group, table_kind="kardex")
    assert rep_blank["ready_for_audit"] is True
    assert rep_blank["needs_movements_file"] is True
    assert rep_blank["validation_errors"] == []

    # Multiple fail-closed errors, zero raw cell values leaked
    k_bad = _write_csv(
        tmp_path / "k_bad.csv",
        [
            "hospital_id;bodega;sku;ven_class;lot_id;quantity;daily_demand;days_to_expiry;unit_cost_clp",
            "H1;B1;SKU1;VITAL;L1;10;5;30;100",
            "H1;B1;SKU1;ESENCIAL;L2;-3;RAW_BAD_DEMAND;2.5;RAW_BAD_COST",
            "H1;B1;SKU3;VITAL;L3;10;5;15;100",
            "H1;B1;SKU3;VITAL;L4;10;9;25;100",
            ";B1;SKU4;VITAL;L5;10;5;20;100",
        ],
    )
    rep_bad = inspect_input_file(k_bad, table_kind="kardex")
    assert rep_bad["ready_for_audit"] is False
    codes = {e["code"] for e in rep_bad["validation_errors"]}
    assert codes == {
        "MISSING_REQUIRED_FIELD",
        "INVALID_QTY",
        "INVALID_DAYS_TO_EXPIRY",
        "INVALID_COST",
        "INVALID_DEMAND",
        "INCONSISTENT_GROUP_VALUE",
    }
    serialized = json.dumps(rep_bad)
    assert "RAW_BAD_DEMAND" not in serialized
    assert "RAW_BAD_COST" not in serialized


def test_inspector_movements_fail_closed_validation_errors(tmp_path: Path) -> None:
    m_empty = _write_csv(
        tmp_path / "m_empty.csv",
        ["hospital_id;bodega;sku;fecha;tipo_movimiento;cantidad"],
    )
    rep_empty = inspect_input_file(m_empty, table_kind="movements")
    assert rep_empty["ready_for_audit"] is False
    assert {e["code"] for e in rep_empty["validation_errors"]} == {"EMPTY_TABLE"}

    m_bad = _write_csv(
        tmp_path / "m_bad.csv",
        [
            "hospital_id;bodega;sku;fecha;tipo_movimiento;cantidad",
            "H1;B1;S1;31/12/2026;EGRESO;-5",
            "H1;;S2;2026-11-01;EGRESO;RAW_BAD_QTY",
        ],
    )
    rep_bad = inspect_input_file(m_bad, table_kind="movements")
    assert rep_bad["ready_for_audit"] is False
    assert {e["code"] for e in rep_bad["validation_errors"]} == {
        "INVALID_DATE",
        "INVALID_QTY",
        "MISSING_REQUIRED_FIELD",
    }
    assert "RAW_BAD_QTY" not in json.dumps(rep_bad)
    assert "31/12/2026" not in json.dumps(rep_bad)


# ---------------------------------------------------------------------------
# 4. Shared Quarantine Recorder, Precedence, Truncation & Roll-Up (AUD-006)
# ---------------------------------------------------------------------------


def test_quarantine_recorder_precedence_1based_truncation_and_validation() -> None:
    assert QUARANTINE_REASON_PRECEDENCE == (
        "MISSING_CASE_ID",
        "MISSING_SKU",
        "INVALID_QTY",
        "INVALID_PRICE",
        "INVALID_CONTRACT_PRICE",
        "INVALID_AMOUNT",
    )

    rec = QuarantineRecorder("consignment_1way", max_details=200)
    with pytest.raises(ValueError):
        rec.record(0, "MISSING_SKU", "sku")
    with pytest.raises(ValueError):
        rec.record(True, "MISSING_SKU", "sku")
    with pytest.raises(ValueError):
        rec.record(1, "UNKNOWN_REASON", "sku")

    for idx in range(1, 206):
        reason = "INVALID_AMOUNT" if idx % 2 == 0 else "MISSING_CASE_ID"
        field = "monto_neto" if reason == "INVALID_AMOUNT" else "case_id_anon"
        rec.record(idx, reason, field)

    assert rec.total == 205
    assert rec.truncated is True
    assert len(rec.details_list()) == 200
    assert rec.details_list()[0]["row_index"] == 1
    assert list(rec.reasons_dict().keys()) == ["MISSING_CASE_ID", "INVALID_AMOUNT"]
    assert sum(rec.reasons_dict().values()) == rec.total

    # Strict classifier precedence on consignment row with multiple simultaneous faults
    base_bad = {
        "case_id_anon": "",
        "sku": "",
        "qty_used_or": "-1",
        "qty_billed_patient_account": "-2",
        "qty_invoiced_vendor": "-3",
        "invoiced_unit_price_clp": "-4",
        "contract_unit_price_clp": "-5",
    }
    assert classify_consignment_1way_row(base_bad) == ("MISSING_CASE_ID", "case_id_anon")
    assert classify_consignment_1way_row({**base_bad, "case_id_anon": "C1"}) == ("MISSING_SKU", "sku")
    assert classify_consignment_1way_row({**base_bad, "case_id_anon": "C1", "sku": "S1"}) == (
        "INVALID_QTY",
        "qty_used_or",
    )
    assert classify_consignment_1way_row(
        {
            **base_bad,
            "case_id_anon": "C1",
            "sku": "S1",
            "qty_used_or": "1",
            "qty_billed_patient_account": "1",
            "qty_invoiced_vendor": "1",
        }
    ) == ("INVALID_PRICE", "invoiced_unit_price_clp")
    assert classify_consignment_1way_row(
        {
            **base_bad,
            "case_id_anon": "C1",
            "sku": "S1",
            "qty_used_or": "1",
            "qty_billed_patient_account": "1",
            "qty_invoiced_vendor": "1",
            "invoiced_unit_price_clp": "100",
        }
    ) == ("INVALID_CONTRACT_PRICE", "contract_unit_price_clp")
    assert classify_agreed_price_row({"sku": "S1", "precio_pactado": "0"}) == (
        "INVALID_CONTRACT_PRICE",
        "precio_pactado",
    )
    assert classify_po_pareto_row({"monto_neto": "-10"}) == ("INVALID_AMOUNT", "monto_neto")
    assert classify_po_dispersion_row({"sku": "S1", "cantidad": "5", "monto_neto": "-10"}) == (
        "INVALID_AMOUNT",
        "monto_neto",
    )


def test_pareto_and_dispersion_quarantine_conservation_truncation_and_agreed_isolation(
    tmp_path: Path,
) -> None:
    po_csv = _write_csv(
        tmp_path / "po_quarantine.csv",
        [
            "orden_compra;proveedor;sku;bodega;cantidad;precio_unitario;monto_neto;moneda",
            "OC-1;PROV_A;SKU-1;B1;10;500;5000;CLP",
            "OC-2;PROV_A;;B1;10;500;5000;CLP",
            "OC-3;PROV_A;SKU-2;B1;RAW_BAD_QTY;500;;CLP",
            "OC-4;PROV_A;SKU-3;B1;5;RAW_BAD_PRICE;;CLP",
            "OC-5;PROV_A;SKU-4;B1;5;;RAW_BAD_AMT;CLP",
        ],
    )
    agreed_csv = _write_csv(
        tmp_path / "agreed_quarantine.csv",
        [
            "sku;proveedor;precio_pactado;moneda",
            "SKU-1;PROV_A;500;CLP",
            ";PROV_A;500;CLP",
            "SKU-2;PROV_A;RAW_BAD_CONTRACT;CLP",
        ],
    )

    pareto = analyze_procurement_pareto(po_csv)
    assert pareto["conservation"]["conserved"] is True
    assert pareto["quarantined_rows"] == 3
    assert sum(pareto["quarantine_reasons"].values()) == pareto["quarantined_rows"]
    assert pareto["quarantine_reasons"] == {
        "INVALID_QTY": 1,
        "INVALID_PRICE": 1,
        "INVALID_AMOUNT": 1,
    }
    assert [d["row_index"] for d in pareto["quarantined_details"]] == [3, 4, 5]
    pareto_json = json.dumps(pareto)
    for token in ("RAW_BAD_QTY", "RAW_BAD_PRICE", "RAW_BAD_AMT"):
        assert token not in pareto_json

    disp = audit_price_dispersion(po_csv, agreed_csv)
    assert disp["conservation"]["conserved"] is True
    assert disp["quarantined_rows"] == 4
    assert sum(disp["quarantine_reasons"].values()) == disp["quarantined_rows"]
    assert disp["quarantine_reasons"] == {
        "MISSING_SKU": 1,
        "INVALID_QTY": 1,
        "INVALID_PRICE": 1,
        "INVALID_AMOUNT": 1,
    }
    assert [d["row_index"] for d in disp["quarantined_details"]] == [2, 3, 4, 5]
    # Agreed prices quarantine tracked strictly separately from PO quarantine
    assert disp["agreed_prices_quarantined_rows"] == 2
    assert disp["agreed_prices_quarantine_reasons"] == {
        "MISSING_SKU": 1,
        "INVALID_CONTRACT_PRICE": 1,
    }
    assert sum(disp["agreed_prices_quarantine_reasons"].values()) == disp["agreed_prices_quarantined_rows"]
    assert [d["row_index"] for d in disp["agreed_prices_quarantined_details"]] == [2, 3]
    disp_json = json.dumps(disp)
    for token in ("RAW_BAD_QTY", "RAW_BAD_PRICE", "RAW_BAD_AMT", "RAW_BAD_CONTRACT"):
        assert token not in disp_json

    # Verify >200 detail truncation with exact count conservation
    big_lines = ["orden_compra;sku;cantidad;precio_unitario;monto_neto"]
    for i in range(1, 206):
        big_lines.append(f"OC-{i};SKU-{i};0;100;0")
    big_po = _write_csv(tmp_path / "big_po_quarantine.csv", big_lines)
    big_disp = audit_price_dispersion(big_po)
    assert big_disp["quarantined_rows"] == 205
    assert sum(big_disp["quarantine_reasons"].values()) == 205
    assert len(big_disp["quarantined_details"]) == 200
    assert big_disp["quarantined_details_truncated"] is True


def test_or_consignment_1way_and_3way_quarantine_rollup_isolation_and_mixed_erps(
    tmp_path: Path,
) -> None:
    cons_1way = _write_csv(
        tmp_path / "cons_1way_q.csv",
        [
            "case_id_anon;pabellon;sku;qty_used_or;qty_billed_patient_account;qty_invoiced_vendor;contract_unit_price_clp;invoiced_unit_price_clp",
            "C-OK;P1;SKU-1;1;1;1;10000;10000",
            ";P1;SKU-2;1;1;1;10000;10000",
            "C-2;P1;;1;1;1;10000;10000",
            "C-3;P1;SKU-3;RAW_BAD_Q;1;1;10000;10000",
            "C-4;P1;SKU-4;1;1;1;10000;RAW_BAD_P",
            "C-5;P1;SKU-5;1;1;1;RAW_BAD_C;10000",
        ],
    )
    res_1w = audit_or_consignment(cons_1way)
    assert res_1w["conservation"]["conserved"] is True
    assert res_1w["quarantined_rows"] == 5
    assert sum(res_1w["quarantine_reasons"].values()) == 5
    assert res_1w["quarantine_reasons"] == {
        "MISSING_CASE_ID": 1,
        "MISSING_SKU": 1,
        "INVALID_QTY": 1,
        "INVALID_PRICE": 1,
        "INVALID_CONTRACT_PRICE": 1,
    }
    assert [d["row_index"] for d in res_1w["quarantined_details"]] == [2, 3, 4, 5, 6]
    res_1w_json = json.dumps(res_1w)
    for token in ("RAW_BAD_Q", "RAW_BAD_P", "RAW_BAD_C"):
        assert token not in res_1w_json

    # 3-way with mixed ERPs: Medisyn or_usage, TrakCare account_charges, SAP vendor_invoices, SAP agreed_prices (corp LIFNR)
    or_usage = _write_csv(
        tmp_path / "or_med.csv",
        [
            "folio_pabellon_anon;pabellon_medisyn;cod_prestacion_insumo;cant_pabellon_medisyn;precio_convenio_medisyn",
            "CASE-1;PAB-1;PROTESIS-1;1;100000",
            ";PAB-1;PROTESIS-1;1;100000",
        ],
    )
    acct_charges = _write_csv(
        tmp_path / "acct_tc.csv",
        [
            "theatre_case_anon;theatre_room;stock_item_code;account_qty_billed_tc",
            "CASE-1;PAB-1;PROTESIS-1;1",
            "CASE-2;PAB-1;PROTESIS-1;RAW_ACCT_BAD",
        ],
    )
    vendor_inv = _write_csv(
        tmp_path / "inv_sap.csv",
        [
            "BELNR;BUDAT;falnr_anon;op_saal_sap;MATNR;FKIMG;netpr_inv_sap;WAERS",
            "DOC-1;2026-10-05;CASE-1;PAB-1;PROTESIS-1;1;110000;CLP",
            "DOC-2;2026-10-05;CASE-3;PAB-1;PROTESIS-1;1;RAW_INV_BAD;CLP",
        ],
    )
    agreed_sap = _write_csv(
        tmp_path / "agreed_sap.csv",
        [
            "MATNR;LIFNR;KBETR;WAERS",
            "PROTESIS-1;76.543.210-K;100000;CLP",
            "PROTESIS-2;76.543.210-K;RAW_AGREED_BAD;CLP",
            ";76.543.210-K;50000;CLP",
        ],
    )

    res_3w = audit_or_consignment_3way(
        or_usage,
        acct_charges,
        vendor_inv,
        agreed_sap,
        erp_profile="auto",
    )
    assert res_3w["conservation"]["conserved"] is True
    assert res_3w["erp_profiles_resolved"] == {
        "or_usage": "medisyn",
        "account_charges": "trakcare",
        "vendor_invoices": "sap",
        "agreed_prices": "sap",
    }
    assert res_3w["table_accounting"]["or_usage"]["quarantine_reasons"] == {"MISSING_CASE_ID": 1}
    assert res_3w["table_accounting"]["account_charges"]["quarantine_reasons"] == {"INVALID_QTY": 1}
    assert res_3w["table_accounting"]["vendor_invoices"]["quarantine_reasons"] == {"INVALID_PRICE": 1}

    # AUD-006: Top-level roll-up sums ONLY operational tables (or_usage + account_charges + vendor_invoices = 3),
    # isolating agreed_prices_accounting (2 quarantined rows) strictly!
    assert res_3w["quarantined_rows"] == 3
    assert res_3w["quarantine_reasons"] == {
        "MISSING_CASE_ID": 1,
        "INVALID_QTY": 1,
        "INVALID_PRICE": 1,
    }
    assert sum(res_3w["quarantine_reasons"].values()) == res_3w["quarantined_rows"]
    assert all(d["table"] != "agreed_prices" for d in res_3w["quarantined_details"])

    agreed_acc = res_3w["agreed_prices_accounting"]
    assert agreed_acc is not None
    assert agreed_acc["erp_profile_resolved"] == "sap"
    assert agreed_acc["quarantined_rows"] == 2
    assert agreed_acc["quarantine_reasons"] == {
        "MISSING_SKU": 1,
        "INVALID_CONTRACT_PRICE": 1,
    }
    assert sum(agreed_acc["quarantine_reasons"].values()) == agreed_acc["quarantined_rows"]
    assert [d["row_index"] for d in agreed_acc["quarantined_details"]] == [2, 3]

    res_3w_json = json.dumps(res_3w)
    for token in ("76.543.210-K", "RAW_ACCT_BAD", "RAW_INV_BAD", "RAW_AGREED_BAD"):
        assert token not in res_3w_json
    assert_no_floats(res_3w)
    assert_no_phi_or_samd(res_3w)


# ---------------------------------------------------------------------------
# 5. AUD-203 + AUD-307: Closed Currency Allowlist & Unrecognized Counter
# ---------------------------------------------------------------------------


def test_inspector_aud203_aud307_closed_currency_allowlist_and_unrecognized_counter(
    tmp_path: Path,
) -> None:
    """AUD-203 + AUD-307: Closed ISO-4217 + UF/UTM allowlist, unrecognized_currency_rows, zero leaks."""
    assert len(INSPECTABLE_TABLE_KINDS) == 8

    # Allowlist itself must never contain PHI/SaMD markers
    assert_no_phi_or_samd(sorted(_RECOGNIZED_CURRENCY_CODES))
    for expected_code in ("CLP", "USD", "EUR", "GBP", "JPY", "BRL", "PEN", "ARS", "UF", "UTM"):
        assert expected_code in _RECOGNIZED_CURRENCY_CODES

    # Defense-in-depth unit test for _sanitize_currency_code (including AUD-307 "DOB")
    assert _sanitize_currency_code("") == "CLP"
    assert _sanitize_currency_code("   ") == "CLP"
    assert _sanitize_currency_code(None) == "CLP"
    assert _sanitize_currency_code("CLF") == "UF"
    assert _sanitize_currency_code("clf") == "UF"
    assert _sanitize_currency_code("uf") == "UF"
    assert _sanitize_currency_code("utm") == "UTM"
    assert _sanitize_currency_code("usd") == "USD"
    for rejected in (
        "$",
        "PESOS",
        "USD$",
        "CLP$",
        "JUAN",
        "RAW_SECRET_CUR_999",
        "DOB",
        "MRN",
        "SSN",
        "CHILE",
        "XX",
        "ABCDE",
    ):
        assert _sanitize_currency_code(rejected) is None

    unrecognized_tokens = ("$", "PESOS", "USD$", "CLP$", "JUAN", "RAW_SECRET_CUR_999")
    currency_cells = ("CLF", "", "USD", "UTM", "EUR", *unrecognized_tokens)

    table_builders = {
        "po": (
            "orden_compra;proveedor;sku;bodega;cantidad;precio_unitario;monto_neto;moneda",
            lambda i, cur: f"OC-{i};PROV_A;SKU-{i};B1;2;1000;2000;{cur}",
        ),
        "agreed_prices": (
            "sku;proveedor;precio_pactado;moneda",
            lambda i, cur: f"SKU-{i};PROV_A;1000;{cur}",
        ),
        "consignment": (
            "case_id_anon;pabellon;sku;qty_used_or;qty_billed_patient_account;qty_invoiced_vendor;contract_unit_price_clp;invoiced_unit_price_clp;moneda",
            lambda i, cur: f"CASE-{i};P1;SKU-{i};1;1;1;1000;1000;{cur}",
        ),
        "or_usage": (
            "case_id_anon;pabellon;sku;qty_used_or;contract_unit_price_clp;moneda",
            lambda i, cur: f"CASE-{i};P1;SKU-{i};1;1000;{cur}",
        ),
        "vendor_invoices": (
            "case_id_anon;pabellon;sku;qty_invoiced_vendor;invoiced_unit_price_clp;moneda",
            lambda i, cur: f"CASE-{i};P1;SKU-{i};1;1000;{cur}",
        ),
    }

    for kind, (hdr, make_row) in table_builders.items():
        lines = [hdr, *(make_row(i, cur) for i, cur in enumerate(currency_cells, start=1))]
        csv_path = _write_csv(tmp_path / f"aud203_{kind}.csv", lines)
        rep = inspect_input_file(csv_path, table_kind=kind)

        assert rep["currencies_detected"] == ["CLP", "EUR", "UF", "USD", "UTM"]
        assert rep["needs_fx_rates"] == ["EUR", "UF", "USD", "UTM"]
        assert rep["unrecognized_currency_rows"] == len(unrecognized_tokens)
        assert rep["ready_for_audit"] is True
        assert_no_floats(rep)
        assert_no_phi_or_samd(rep)

        rep_json = json.dumps(rep, sort_keys=True, ensure_ascii=False)
        for bad_tok in unrecognized_tokens:
            assert bad_tok not in rep_json

        recomputed_sha = canonical_sha256({k: v for k, v in rep.items() if k != "canonical_sha256"})
        assert rep["canonical_sha256"] == recomputed_sha

    # Empty currency table -> ([], 0); currency table without currency header -> (["CLP"], 0)
    empty_po = _write_csv(
        tmp_path / "aud203_empty_po.csv",
        ["sku;cantidad;precio_unitario;monto_neto;moneda"],
    )
    rep_empty = inspect_input_file(empty_po, table_kind="po")
    assert rep_empty["currencies_detected"] == []
    assert rep_empty["unrecognized_currency_rows"] == 0

    no_cur_po = _write_csv(
        tmp_path / "aud203_no_cur_po.csv",
        ["sku;cantidad;precio_unitario;monto_neto", "SKU-1;2;1000;2000"],
    )
    rep_no_cur = inspect_input_file(no_cur_po, table_kind="po")
    assert rep_no_cur["currencies_detected"] == ["CLP"]
    assert rep_no_cur["unrecognized_currency_rows"] == 0

    # Non-currency table kinds ALWAYS emit currencies_detected=[] and unrecognized_currency_rows=0
    non_currency_cases = (
        (
            "kardex",
            [
                "hospital_id;bodega;sku;ven_class;lot_id;quantity;daily_demand;days_to_expiry;moneda",
                "H1;B1;S1;VITAL;L1;10;2;30;PESOS",
            ],
        ),
        (
            "movements",
            [
                "hospital_id;bodega;sku;fecha;tipo_movimiento;cantidad;moneda",
                "H1;B1;S1;2026-11-01;EGRESO;5;$",
            ],
        ),
        (
            "account_charges",
            [
                "case_id_anon;pabellon;sku;qty_billed_patient_account;moneda",
                "C1;P1;S1;1;JUAN",
            ],
        ),
    )
    for kind, lines in non_currency_cases:
        csv_path = _write_csv(tmp_path / f"aud203_noncur_{kind}.csv", lines)
        rep_nc = inspect_input_file(csv_path, table_kind=kind)
        assert rep_nc["currencies_detected"] == []
        assert rep_nc["unrecognized_currency_rows"] == 0
        assert rep_nc["ready_for_audit"] is True
        rep_nc_json = json.dumps(rep_nc)
        for bad_tok in ("PESOS", "$", "JUAN"):
            assert bad_tok not in rep_nc_json

    # AUD-307: "DOB" (and "MRN"/"SSN") in CSV MUST still fail closed at read_table_safe with ClinicalBoundaryViolationError
    for phi_tok in ("DOB", "MRN", "SSN"):
        phi_cur_csv = _write_csv(
            tmp_path / f"aud307_phi_{phi_tok.lower()}.csv",
            [
                "sku;cantidad;precio_unitario;monto_neto;moneda",
                f"SKU-1;1;1000;1000;{phi_tok}",
            ],
        )
        with pytest.raises(ClinicalBoundaryViolationError):
            inspect_input_file(phi_cur_csv, table_kind="po")
