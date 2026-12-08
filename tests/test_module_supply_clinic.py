"""Tests for Wedge #1: Private Clinic Clinical-Supply & OR-Consignment Suite (v0.5.0)."""

from __future__ import annotations

import csv
from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape
import zipfile

import pytest

from valar.core import (
    ClinicalBoundaryViolationError,
    assert_no_floats,
    assert_no_phi_or_samd,
    canonical_sha256,
    list_xlsx_sheets,
    read_jsonl,
    read_table_safe,
    record_draft_signoff,
    verify_chain,
)
from valar.modules.supply_clinic import (
    INSPECTABLE_TABLE_KINDS,
    QUARANTINE_REASON_PRECEDENCE,
    SUPPORTED_ERP_PROFILES,
    analyze_procurement_pareto,
    audit_kardex_fefo,
    audit_or_consignment,
    audit_or_consignment_3way,
    audit_price_dispersion,
    inspect_input_file,
    resolve_erp_profile,
    run_clinic_48h_audit,
    run_consignment_audit,
)
from valar.modules.supply_clinic.clinic_audit import (
    ACTION_CSV_HEADERS,
    CLINIC_XLSX_SHEETS,
    CONSIGNMENT_XLSX_SHEETS,
)

ROOT = Path(__file__).resolve().parents[1]
TPL_DIR = ROOT / "plantillas_operador"
PUBLIC_HOSP_CSV: Path | None = (
    Path(os.environ["VALAR_PUBLIC_HOSP_CSV"]) if os.environ.get("VALAR_PUBLIC_HOSP_CSV") else None
)

_NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"


def _col_letters(col_idx: int) -> str:
    letters = ""
    n = col_idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _write_simple_xlsx(path: Path, rows: list[list[tuple[str, str]]]) -> Path:
    """Create a real OOXML .xlsx file using stdlib zipfile only.

    Each cell is ``(cell_type, raw_value)`` where ``cell_type`` is ``"s"`` (inlineStr) or ``"n"`` (numeric POSIX).
    """
    row_xml_parts: list[str] = []
    for r_idx, row in enumerate(rows, start=1):
        cells: list[str] = []
        for c_idx, (ctype, val) in enumerate(row, start=1):
            ref = f"{_col_letters(c_idx)}{r_idx}"
            if ctype == "n":
                cells.append(f'<c r="{ref}" t="n"><v>{xml_escape(val)}</v></c>')
            else:
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{xml_escape(val)}</t></is></c>')
        row_xml_parts.append(f'<row r="{r_idx}">{"".join(cells)}</row>')

    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<worksheet xmlns="{_NS_MAIN}">'
        f'<sheetData>{"".join(row_xml_parts)}</sheetData>'
        "</worksheet>"
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<workbook xmlns="{_NS_MAIN}" xmlns:r="{_NS_REL}">'
        '<sheets><sheet name="Datos" sheetId="1" r:id="rId1"/></sheets>'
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
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", wb_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml.encode("utf-8"))
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml.encode("utf-8"))
    return path


def _read_action_csv(path: Path) -> tuple[bytes, list[str], list[dict[str, str]]]:
    raw_bytes = path.read_bytes()
    text = raw_bytes.decode("utf-8-sig")
    reader = csv.DictReader(text.splitlines(), delimiter=";")
    headers = list(reader.fieldnames or [])
    rows = [dict(r) for r in reader]
    return raw_bytes, headers, rows


# ---------------------------------------------------------------------------
# 1. End-to-End 48h Clinic Audit & Templates
# ---------------------------------------------------------------------------


def test_clinic_48h_audit_end_to_end_conservation(tmp_path: Path) -> None:
    out_dir = tmp_path / "clinic_out"
    res = run_clinic_48h_audit(
        po_csv=TPL_DIR / "plantilla_compras_clinica_anon.csv",
        agreed_prices_csv=TPL_DIR / "plantilla_precios_convenio_clinica_anon.csv",
        kardex_csv=TPL_DIR / "plantilla_kardex_farmacia_ven_anon.csv",
        consignment_csv=TPL_DIR / "plantilla_consignacion_pabellon_anon.csv",
        out_dir=out_dir,
    )
    assert "org_id" not in res
    assert res["pareto"]["conservation"]["conserved"] is True
    assert res["price_dispersion"]["conservation"]["conserved"] is True
    assert res["kardex_fefo"]["conserved"] is True
    assert res["or_consignment"]["conservation"]["conserved"] is True

    # Exact expected anomalies on templates
    disp = res["price_dispersion"]
    assert disp["buckets"]["pack_vetoed_lines"] == 1  # CATETER_VENOSO_18G 20x ratio
    assert disp["buckets"]["off_contract_overprice_lines"] == 2  # SUTURA_VICRYL (+65k) + MEROPENEM (+42k)
    assert disp["total_off_contract_overprice_clp"] == "107000"
    assert len(disp["cross_bodega_dispersion_alerts"]) == 2  # SUTURA_VICRYL & MEROPENEM

    kardex = res["kardex_fefo"]
    assert len(kardex["lateral_transfer_matches"]) >= 1  # MEROPENEM_1G_FA to HOSP_ANON_02/BODEGA_PABELLON

    cons = res["or_consignment"]
    assert cons["unbilled_or_capture_leakage_clp"] == "2330000"  # 1,850,000 + 480,000
    assert cons["vendor_overcharge_clp"] == "220000"
    assert cons["phantom_vendor_billed_clp"] == "420000"
    assert cons["total_recoverable_or_exposure_clp"] == "2970000"

    assert_no_floats(res)
    assert_no_phi_or_samd(res)

    # Cryptographic event chain includes SAFE_STAGING record (NEW-010)
    events = read_jsonl(out_dir / "clinic_audit_events.jsonl")
    assert verify_chain(events) == []
    staging_events = [ev for ev in events if ev.get("module") == "SAFE_STAGING"]
    assert len(staging_events) == 1
    drafts_disk = json.loads((out_dir / "clinic_safe_staging_drafts.json").read_text(encoding="utf-8"))
    assert staging_events[0]["payload"]["canonical_sha256"] == drafts_disk["canonical_sha256"]
    assert res["safe_staging_bundle_sha256"] == drafts_disk["canonical_sha256"]
    assert all("org_id" not in ev for ev in events)

    # Updated executive report name & retired legacy filename absent
    assert (out_dir / "informe_ejecutivo_clinica_48h.md").exists()
    assert not (out_dir / "informe_auditoria_clinica_48h.md").exists()

    # Actionable CSV: UTF-8-SIG, ';', exact header, empty org_id (never 'None'), sorted
    raw_csv, csv_headers, csv_rows = _read_action_csv(out_dir / "acciones_recuperacion_clinica.csv")
    assert raw_csv.startswith(b"\xef\xbb\xbf")
    assert csv_headers == list(ACTION_CSV_HEADERS)
    assert len(csv_rows) == res["action_items_count"]
    assert all(r["org_id"] == "" for r in csv_rows)
    assert "None" not in raw_csv.decode("utf-8-sig")

    prio_rank = {"P1_CRITICA": 1, "P2_ALTA": 2, "P3_REVISION": 3}
    sort_keys = [(prio_rank[r["prioridad"]], -Decimal(r["monto_recuperable_clp"])) for r in csv_rows]
    assert sort_keys == sorted(sort_keys)


def test_real_29039_hospital_procurement_pareto() -> None:
    if PUBLIC_HOSP_CSV is None or not PUBLIC_HOSP_CSV.exists():
        pytest.skip(f"External public slice missing: {PUBLIC_HOSP_CSV}")
    res = analyze_procurement_pareto(PUBLIC_HOSP_CSV)
    assert res["conservation"]["conserved"] is True
    assert res["raw_rows"] == 29039
    assert res["top_segments"][0]["segment"] == "42"
    assert res["top_segments"][0]["share_pct"] == "31.90"
    assert res["sku_pareto"]["top_10pct"] == "85.02"
    assert res["it_software_share_pct"] == "0.30"
    assert_no_floats(res)
    assert_no_phi_or_samd(res)


# ---------------------------------------------------------------------------
# 2. Corporate RUT vs Personal RUT Fail-Closed Through Full Audit (AUD-005)
# ---------------------------------------------------------------------------


def test_corporate_rut_passes_full_audit_and_personal_rut_fails_closed(tmp_path: Path) -> None:
    po_corp = tmp_path / "po_corp.csv"
    po_corp.write_text(
        "orden_compra;NombreProveedor;sku;segmento_onu;bodega;cantidad;precio_unitario;monto_neto;moneda\n"
        "OC-1;MEDTECH SPA 77.137.860-9;SKU_A;42;BODEGA_1;10;5500;55000;CLP\n",
        encoding="utf-8",
    )
    agreed_corp = tmp_path / "agreed_corp.csv"
    agreed_corp.write_text(
        "sku;NombreProveedor;precio_pactado;moneda\n"
        "SKU_A;MEDTECH SPA 77.137.860-9;5000;CLP\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "corp_out"
    res = run_clinic_48h_audit(
        po_csv=po_corp,
        agreed_prices_csv=agreed_corp,
        out_dir=out_dir,
    )
    assert res["price_dispersion"]["total_off_contract_overprice_clp"] == "5000"
    assert res["or_consignment"] is None
    assert res["kardex_fefo"] is None
    # Verify raw corporate RUT and supplier name NEVER leak to emitted files
    for fname in (
        "clinic_audit_report.json",
        "clinic_safe_staging_drafts.json",
        "clinic_audit_events.jsonl",
        "informe_ejecutivo_clinica_48h.md",
        "acciones_recuperacion_clinica.csv",
    ):
        txt = (out_dir / fname).read_text(encoding="utf-8-sig")
        assert "77.137.860-9" not in txt
        assert "MEDTECH SPA" not in txt

    # Personal RUT (< 50_000_000) MUST fail closed
    po_personal = tmp_path / "po_personal.csv"
    po_personal.write_text(
        "orden_compra;NombreProveedor;sku;segmento_onu;bodega;cantidad;precio_unitario;monto_neto;moneda\n"
        "OC-2;PERSONA NATURAL 12.345.678-9;SKU_A;42;BODEGA_1;10;5500;55000;CLP\n",
        encoding="utf-8",
    )
    with pytest.raises(ClinicalBoundaryViolationError) as exc_info:
        run_clinic_48h_audit(po_csv=po_personal, out_dir=tmp_path / "personal_out")
    assert "12.345.678-9" not in str(exc_info.value)
    assert not (tmp_path / "personal_out").exists()


# ---------------------------------------------------------------------------
# 3. Multi-Currency (AUD-003 / AUD-011), Pack Suspect & Single-Bodega Rules
# ---------------------------------------------------------------------------


def test_multicurrency_combos_and_fx_rate_validation(tmp_path: Path) -> None:
    # Combo A: PO CLP vs agreed UF (without fx -> no_contract_ref_lines; with fx -> exact CLP match)
    po_clp = tmp_path / "po_clp.csv"
    po_clp.write_text(
        "orden_compra;proveedor;sku;bodega;cantidad;precio_unitario;monto_neto;moneda\n"
        "OC-1;PROV_A;SKU_1;B1;2;42000;84000;CLP\n",
        encoding="utf-8",
    )
    agreed_uf = tmp_path / "agreed_uf.csv"
    agreed_uf.write_text(
        "sku;proveedor;precio_pactado;moneda\n"
        "SKU_1;PROV_A;1;UF\n",
        encoding="utf-8",
    )
    res_no_fx = audit_price_dispersion(po_clp, agreed_uf)
    assert res_no_fx["buckets"]["no_contract_ref_lines"] == 1
    assert res_no_fx["buckets"]["unconverted_foreign_currency_lines"] == 0
    assert res_no_fx["conservation"]["clp_bucket_delta"] == "0.00"
    assert res_no_fx["conservation"]["conserved"] is True

    res_with_fx = audit_price_dispersion(po_clp, agreed_uf, fx_rates={"CLF": Decimal("38000")})
    assert res_with_fx["buckets"]["off_contract_overprice_lines"] == 1
    assert res_with_fx["total_off_contract_overprice_clp"] == "8000"
    assert res_with_fx["conservation"]["conserved"] is True

    # Combo B: PO UF vs agreed CLP (without fx -> unconverted_foreign_currency_lines; with fx -> CLP)
    po_uf = tmp_path / "po_uf.csv"
    po_uf.write_text(
        "orden_compra;proveedor;sku;bodega;cantidad;precio_unitario;monto_neto;moneda\n"
        "OC-2;PROV_A;SKU_2;B1;2;1.2;2.4;UF\n",
        encoding="utf-8",
    )
    agreed_clp = tmp_path / "agreed_clp.csv"
    agreed_clp.write_text(
        "sku;proveedor;precio_pactado;moneda\n"
        "SKU_2;PROV_A;38000;CLP\n",
        encoding="utf-8",
    )
    res_uf_clp = audit_price_dispersion(po_uf, agreed_clp)
    assert res_uf_clp["buckets"]["unconverted_foreign_currency_lines"] == 1
    assert sum(res_uf_clp["buckets"].values()) == res_uf_clp["valid_po_lines"]
    assert res_uf_clp["total_valid_clp"] == "0"
    assert res_uf_clp["by_currency"]["UF"]["status"] == "UNCONVERTED_FOREIGN"
    assert res_uf_clp["by_currency"]["UF"]["no_contract_ref_lines"] == 1
    assert res_uf_clp["conservation"]["clp_bucket_delta"] == "0.00"
    assert res_uf_clp["conservation"]["conserved"] is True

    res_uf_clp_fx = audit_price_dispersion(po_uf, agreed_clp, fx_rates={"UF": Decimal("38000")})
    assert res_uf_clp_fx["buckets"]["off_contract_overprice_lines"] == 1
    assert res_uf_clp_fx["total_off_contract_overprice_clp"] == "15200"
    assert res_uf_clp_fx["conservation"]["conserved"] is True

    # Combo C: PO UF vs agreed UF without fx -> unconverted bucket + isolated native UF comparison
    agreed_uf2 = tmp_path / "agreed_uf2.csv"
    agreed_uf2.write_text(
        "sku;proveedor;precio_pactado;moneda\n"
        "SKU_2;PROV_A;1.0;CLF\n",
        encoding="utf-8",
    )
    res_uf_uf = audit_price_dispersion(po_uf, agreed_uf2)
    assert res_uf_uf["buckets"]["unconverted_foreign_currency_lines"] == 1
    assert sum(res_uf_uf["buckets"].values()) == res_uf_uf["valid_po_lines"]
    assert res_uf_uf["total_valid_clp"] == "0"
    assert res_uf_uf["total_off_contract_overprice_clp"] == "0"
    assert res_uf_uf["by_currency"]["UF"]["off_contract_overprice_lines"] == 1
    assert res_uf_uf["by_currency"]["UF"]["native_off_contract_overprice"] == "0.40"
    assert res_uf_uf["conservation"]["clp_bucket_delta"] == "0.00"
    assert res_uf_uf["conservation"]["conserved"] is True

    # Pareto multi-currency accounting + fx conversion
    pareto_no_fx = analyze_procurement_pareto(po_uf)
    assert pareto_no_fx["clp_valid_rows"] == 0
    assert pareto_no_fx["unconverted_foreign_currency_rows"] == 1
    assert pareto_no_fx["by_currency"]["UF"]["status"] == "UNCONVERTED_FOREIGN"
    assert pareto_no_fx["conservation"]["conserved"] is True

    pareto_fx = analyze_procurement_pareto(po_uf, fx_rates={"UF": Decimal("38000")})
    assert pareto_fx["clp_valid_rows"] == 1
    assert pareto_fx["unconverted_foreign_currency_rows"] == 0
    assert pareto_fx["total_clp_spend"] == "91200"
    assert pareto_fx["conservation"]["conserved"] is True

    # fx_rates <= 0 or non-finite rejected across modules
    for bad_fx in (
        {"UF": Decimal("0")},
        {"UF": Decimal("-10")},
        {"USD": Decimal("NaN")},
    ):
        with pytest.raises(ValueError):
            analyze_procurement_pareto(po_clp, fx_rates=bad_fx)
        with pytest.raises(ValueError):
            audit_price_dispersion(po_clp, agreed_uf, fx_rates=bad_fx)


def test_pack_mismatch_suspect_exclusion_and_single_bodega_non_emission(tmp_path: Path) -> None:
    po_csv = tmp_path / "po_pack.csv"
    po_csv.write_text(
        "orden_compra;proveedor;sku;bodega;cantidad;precio_unitario;monto_neto;moneda\n"
        # SKU_SUS: 3x agreed in BODEGA_1 (suspect overprice = (3000-1000)*10 = 20000)
        "OC-1;P1;SKU_SUS;BODEGA_1;10;3000;30000;CLP\n"
        # SKU_SUS: 1/4x agreed in BODEGA_2 (suspect underprice -> max(0, negative) == 0!)
        "OC-2;P1;SKU_SUS;BODEGA_2;10;250;2500;CLP\n"
        # SKU_SUS: normal agreed price in BODEGA_1 only -> still only 1 non-suspect bodega -> NO cross-bodega!
        "OC-3;P1;SKU_SUS;BODEGA_1;5;1000;5000;CLP\n"
        # SKU_SAME: 2 different prices in SAME bodega -> NO cross-bodega dispersion!
        "OC-4;P1;SKU_SAME;BODEGA_1;5;1000;5000;CLP\n"
        "OC-5;P1;SKU_SAME;BODEGA_1;5;1500;7500;CLP\n",
        encoding="utf-8",
    )
    agreed_csv = tmp_path / "agreed_pack.csv"
    agreed_csv.write_text(
        "sku;proveedor;precio_pactado;moneda\n"
        "SKU_SUS;P1;1000;CLP\n"
        "SKU_SAME;P1;1000;CLP\n",
        encoding="utf-8",
    )
    res = audit_price_dispersion(po_csv, agreed_csv)
    assert res["buckets"]["pack_suspect_lines"] == 2
    assert res["suspect_pack_overprice_clp"] == "20000"  # max(0, underprice) = 0; only 3x line contributes
    assert res["total_off_contract_overprice_clp"] == "2500"  # only OC-5 on SKU_SAME
    assert res["cross_bodega_dispersion_alerts"] == []  # SKU_SUS suspect excluded; SKU_SAME single bodega
    assert res["conservation"]["conserved"] is True

    # Ensure run_clinic_48h_audit does NOT conflate suspect_pack_overprice_clp into total_recoverable_exposure_clp
    out_dir = tmp_path / "pack_out"
    audit = run_clinic_48h_audit(po_csv=po_csv, agreed_prices_csv=agreed_csv, out_dir=out_dir)
    assert audit["total_recoverable_exposure_clp"] == "2500"
    md = (out_dir / "informe_ejecutivo_clinica_48h.md").read_text(encoding="utf-8")
    assert "PACK_MISMATCH_SUSPECT" in md
    _, _, action_rows = _read_action_csv(out_dir / "acciones_recuperacion_clinica.csv")
    suspect_rows = [r for r in action_rows if r["tipo_hallazgo"] == "PACK_MISMATCH_SUSPECT"]
    assert len(suspect_rows) == 2
    assert all(r["monto_recuperable_clp"] == "0" for r in suspect_rows)


# ---------------------------------------------------------------------------
# 4. Kardex FEFO: Expired Quarantine, 100%-Expired VITAL, EU Decimals, Movements
# ---------------------------------------------------------------------------


def test_kardex_expired_quarantine_vital_zero_dos_and_eu_decimals(tmp_path: Path) -> None:
    k_csv = tmp_path / "kardex_edge.csv"
    k_csv.write_text(
        "hospital_id;bodega;sku;ven_class;lot_id;quantity;daily_demand;days_to_expiry;unit_cost_clp\n"
        # 100% expired VITAL with daily_demand=0 -> MUST produce dos=0.00 and STOCKOUT_IMMINENT_VITAL
        "H1;B1;ADRENALINA_1MG;VITAL;LOT-EXP-1;10,5;0;0;1000\n"
        "H1;B1;ADRENALINA_1MG;VITAL;LOT-EXP-2;4,5;0;-5;1000\n"
        # Peer site with low DOS for same SKU: expired lots MUST NEVER match lateral transfer!
        "H2;B2;ADRENALINA_1MG;VITAL;LOT-OK-1;10;5;30;1000\n"
        # Usable stock with daily_demand=0 -> dos=999.00
        "H1;B1;SUERO_09;NON_ESSENTIAL;LOT-S1;20,5;0;45;500\n",
        encoding="utf-8",
    )
    res = audit_kardex_fefo(k_csv)
    assert res["conserved"] is True
    assert res["conservation_delta"] == "0"
    assert res["total_expired_units"] == "15.0"
    assert res["total_expired_exposure_clp"] == "15000"
    assert res["lateral_transfer_matches"] == []

    expired_alerts = [a for a in res["alerts"] if a["alert"] == "EXPIRED_LOT_QUARANTINE"]
    assert len(expired_alerts) == 2
    assert all(
        a["lot_id"] not in {"LOT-EXP-1", "LOT-EXP-2"}
        for a in res["alerts"]
        if a["alert"] == "EXPIRY_LATERAL_TRANSFER_CANDIDATE"
    )

    vital_h1 = next(
        s for s in res["sku_summaries"] if s["hospital_id"] == "H1" and s["sku"] == "ADRENALINA_1MG"
    )
    assert vital_h1["days_of_supply"] == "0.00"
    assert vital_h1["expired_units"] == "15.0"

    vital_alerts = [
        a
        for a in res["alerts"]
        if a["alert"] == "STOCKOUT_IMMINENT_VITAL" and a["hospital_id"] == "H1"
    ]
    assert len(vital_alerts) == 1
    assert vital_alerts[0]["days_of_supply"] == "0.00"

    suero = next(s for s in res["sku_summaries"] if s["sku"] == "SUERO_09")
    assert suero["days_of_supply"] == "999.00"
    assert suero["total_units"] == "20.5"


def test_kardex_movements_derivation_parity_outflow_only_and_empty_rejection(tmp_path: Path) -> None:
    baseline = audit_kardex_fefo(TPL_DIR / "plantilla_kardex_farmacia_ven_anon.csv")

    # Strip daily_demand column and derive from plantilla_movimientos_kardex_anon.csv
    raw_lines = (TPL_DIR / "plantilla_kardex_farmacia_ven_anon.csv").read_text(encoding="utf-8").splitlines()
    stripped = tmp_path / "kardex_no_demand.csv"
    out_lines: list[str] = []
    for line in raw_lines:
        parts = line.split(";")
        del parts[6]  # drop daily_demand
        out_lines.append(";".join(parts))
    stripped.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

    derived = audit_kardex_fefo(
        stripped,
        movements_file=TPL_DIR / "plantilla_movimientos_kardex_anon.csv",
    )
    assert derived["conserved"] is True
    assert derived["movements_source"] == "plantilla_movimientos_kardex_anon.csv"
    assert derived["movements_window_days"] == 10
    assert derived["total_at_risk_exposure_clp"] == baseline["total_at_risk_exposure_clp"]
    assert derived["sku_summaries"] == baseline["sku_summaries"]
    assert derived["lateral_transfer_matches"] == baseline["lateral_transfer_matches"]

    # Explicit synthetic test: INGRESO/ENTRADA ignored & grouping strictly per (hospital_id, bodega, sku)
    k_iso = tmp_path / "k_iso.csv"
    k_iso.write_text(
        "hospital_id;bodega;sku;ven_class;lot_id;quantity;days_to_expiry;unit_cost_clp\n"
        "H1;B1;SKU_X;ESSENTIAL;L1;100;20;1000\n"
        "H1;B2;SKU_X;ESSENTIAL;L2;100;20;1000\n",
        encoding="utf-8",
    )
    m_iso = tmp_path / "m_iso.csv"
    m_iso.write_text(
        "hospital_id;bodega;sku;fecha;tipo_movimiento;cantidad\n"
        "H1;B1;SKU_X;2026-11-01;INGRESO;500\n"
        "H1;B1;SKU_X;2026-11-10;ENTRADA;500\n"
        "H1;B2;SKU_X;2026-11-05;SALIDA;50\n",
        encoding="utf-8",
    )
    iso_res = audit_kardex_fefo(k_iso, movements_file=m_iso)
    assert iso_res["conserved"] is True
    assert iso_res["movements_window_days"] == 10
    s_b1 = next(s for s in iso_res["sku_summaries"] if s["bodega"] == "B1")
    s_b2 = next(s for s in iso_res["sku_summaries"] if s["bodega"] == "B2")
    assert s_b1["days_of_supply"] == "999.00"  # only INGRESO/ENTRADA -> 0 outflow -> usable > 0 => 999.00
    assert s_b2["days_of_supply"] == "20.00"  # 50 / 10 days = 5/day -> 100 / 5 = 20.00

    # Missing daily_demand without movements_file -> ValueError
    with pytest.raises(ValueError):
        audit_kardex_fefo(stripped)

    # Empty movements_file (header only) -> ValueError
    empty_mov = tmp_path / "empty_mov.csv"
    empty_mov.write_text("hospital_id;bodega;sku;fecha;tipo_movimiento;cantidad\n", encoding="utf-8")
    with pytest.raises(ValueError):
        audit_kardex_fefo(stripped, movements_file=empty_mov)


# ---------------------------------------------------------------------------
# 5. OR Consignment 3-Way Edge Cases (AUD-003, AUD-010, AUD-012)
# ---------------------------------------------------------------------------


def test_or_consignment_3way_templates_and_edge_cases(tmp_path: Path) -> None:
    tpl_res = audit_or_consignment_3way(
        TPL_DIR / "plantilla_uso_pabellon_anon.csv",
        TPL_DIR / "plantilla_cargos_cuenta_anon.csv",
        TPL_DIR / "plantilla_facturas_consignacion_anon.csv",
    )
    assert tpl_res["conservation"]["conserved"] is True
    assert tpl_res["conservation"]["vendor_invoice_delta"] == "0.00"
    assert tpl_res["conservation"]["row_accounting_delta"] == "0"
    assert tpl_res["total_vendor_invoiced_clp"] == "7770000"
    assert tpl_res["authorized_contract_value_clp"] == "7130000"
    assert tpl_res["unbilled_or_capture_leakage_clp"] == "2330000"
    assert tpl_res["vendor_overcharge_clp"] == "220000"
    assert tpl_res["phantom_vendor_billed_clp"] == "420000"
    assert tpl_res["total_recoverable_or_exposure_clp"] == "2970000"
    assert tpl_res["unlogged_bill_or_gap_count"] == 1
    assert all(a["alert"] != "UNLOGGED_BILL_OR_GAP" for a in tpl_res["alerts"])

    # Synthetic 3-way: MISSING_CONTRACT_PRICE + UNBILLED without p_contract + dateless/idless FIFO
    # + missing pabellon -> SIN_PABELLON + UNLOGGED_BILL_OR_GAP + unconverted foreign currency
    or_u = tmp_path / "or_u.csv"
    or_u.write_text(
        "case_id_anon;sku;qty_used_or\n"
        "C_NOCONTRACT;SKU_NC;2\n"
        "C_FIFO;SKU_F;1\n"
        "C_GAP;SKU_G;1\n",
        encoding="utf-8",
    )
    acct = tmp_path / "acct.csv"
    acct.write_text(
        "case_id_anon;sku;qty_billed_patient_account\n"
        "C_NOCONTRACT;SKU_NC;1\n"
        "C_FIFO;SKU_F;1\n"
        "C_GAP;SKU_G;3\n",
        encoding="utf-8",
    )
    inv = tmp_path / "inv.csv"
    inv.write_text(
        "invoice_id;invoice_date;case_id_anon;sku;qty_invoiced_vendor;invoiced_unit_price_clp;contract_unit_price_clp;moneda\n"
        # Missing contract price -> used_slice=2 * 50000 = 100000 in no_contract_ref_invoiced_clp
        ";;C_NOCONTRACT;SKU_NC;2;50000;;CLP\n"
        # Dateless/idless FIFO: line 1 takes used_slice=1 (100000), line 2 is phantom=1 (120000)
        ";;C_FIFO;SKU_F;1;100000;100000;CLP\n"
        ";;C_FIFO;SKU_F;1;120000;100000;CLP\n"
        # Foreign currency without fx_rates -> unconverted_foreign_currency_rows=1
        "FAC-FX;2026-10-01;C_FX;SKU_FX;1;5;4;UF\n",
        encoding="utf-8",
    )
    res = audit_or_consignment_3way(or_u, acct, inv)
    assert res["conservation"]["conserved"] is True
    assert res["conservation"]["vendor_invoice_delta"] == "0.00"
    assert res["conservation"]["row_accounting_delta"] == "0"
    assert res["no_contract_ref_invoiced_clp"] == "100000"
    assert res["phantom_vendor_billed_clp"] == "120000"
    assert res["unbilled_or_capture_leakage_clp"] == "0"  # C_NOCONTRACT unbilled valued at 0 + MISSING_CONTRACT_PRICE
    assert res["total_recoverable_or_exposure_clp"] == "120000"  # excludes UNLOGGED_BILL_OR_GAP & no_contract_ref
    assert res["unconverted_foreign_currency_rows"] == 1
    assert res["by_currency"]["UF"]["unconverted_rows"] == "1"
    assert res["unlogged_bill_or_gap_count"] == 1
    assert res["unlogged_bill_or_gap_alerts"][0]["pabellon"] == "SIN_PABELLON"
    assert any(a["alert"] == "MISSING_CONTRACT_PRICE" and a["case_id_anon"] == "C_NOCONTRACT" for a in res["alerts"])
    assert any(
        a["alert"] == "UNBILLED_OR_CONSUMPTION" and a["unbilled_leakage_clp"] == "0"
        for a in res["alerts"]
    )
    assert all(a["pabellon"] == "SIN_PABELLON" for a in res["alerts"])

    # Invalid fx_rates rejected in 1-way & 3-way
    with pytest.raises(ValueError):
        audit_or_consignment(TPL_DIR / "plantilla_consignacion_pabellon_anon.csv", fx_rates={"UF": Decimal("0")})
    with pytest.raises(ValueError):
        audit_or_consignment_3way(or_u, acct, inv, fx_rates={"USD": Decimal("-1")})


# ---------------------------------------------------------------------------
# 6. Orchestrators: 3-Way Clinic Audit, Standalone Consignment, Modes & XLSX
# ---------------------------------------------------------------------------


def test_clinic_48h_audit_with_movements_3way_org_id_and_mode_rejections(tmp_path: Path) -> None:
    # Build Kardex with expired lot & no daily_demand column (derived from movements)
    kardex_exp = tmp_path / "kardex_exp.csv"
    kardex_exp.write_text(
        "hospital_id;bodega;sku;ven_class;lot_id;quantity;days_to_expiry;unit_cost_clp\n"
        "HOSP_ANON_01;FARMACIA_CENTRAL;NOREPINEFRINA_4MG_AMP;VITAL;LOT-EXP-0;10;-2;1850\n"
        "HOSP_ANON_01;FARMACIA_CENTRAL;MEROPENEM_1G_FA;ESSENTIAL;LOT-MER-A;220;12;4200\n"
        "HOSP_ANON_02;BODEGA_PABELLON;MEROPENEM_1G_FA;ESSENTIAL;LOT-MER-C;25;60;4200\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "clinic_3way_out"
    res = run_clinic_48h_audit(
        po_csv=TPL_DIR / "plantilla_compras_clinica_anon.csv",
        agreed_prices_csv=TPL_DIR / "plantilla_precios_convenio_clinica_anon.csv",
        kardex_csv=kardex_exp,
        movements_csv=TPL_DIR / "plantilla_movimientos_kardex_anon.csv",
        or_usage_csv=TPL_DIR / "plantilla_uso_pabellon_anon.csv",
        account_charges_csv=TPL_DIR / "plantilla_cargos_cuenta_anon.csv",
        vendor_invoices_csv=TPL_DIR / "plantilla_facturas_consignacion_anon.csv",
        fx_rates={"UF": Decimal("38500")},
        org_id="CLINICA_SUR_01",
        out_dir=out_dir,
    )
    assert res["org_id"] == "CLINICA_SUR_01"
    assert res["or_consignment"]["mode"] == "separate_3way"
    assert res["kardex_fefo"]["movements_window_days"] == 10
    assert res["kardex_fefo"]["total_expired_units"] == "10"

    # All 7 input files MUST be sealed in input_seal (AUD-006)
    sealed_names = {entry["file"] for entry in res["input_seal"]["inputs"]}
    assert sealed_names == {
        "plantilla_compras_clinica_anon.csv",
        "plantilla_precios_convenio_clinica_anon.csv",
        "kardex_exp.csv",
        "plantilla_movimientos_kardex_anon.csv",
        "plantilla_uso_pabellon_anon.csv",
        "plantilla_cargos_cuenta_anon.csv",
        "plantilla_facturas_consignacion_anon.csv",
    }

    # Verify SAFE_STAGING + org_id sealed across JSONL, drafts, MD, CSV
    events = read_jsonl(out_dir / "clinic_audit_events.jsonl")
    assert verify_chain(events) == []
    assert all(ev.get("org_id") == "CLINICA_SUR_01" for ev in events)
    assert any(ev.get("module") == "SAFE_STAGING" for ev in events)

    md = (out_dir / "informe_ejecutivo_clinica_48h.md").read_text(encoding="utf-8")
    assert "CLINICA_SUR_01" in md
    assert "EXPIRED_LOT_QUARANTINE" in md
    assert "UNLOGGED_BILL_OR_GAP" in md

    _, _, csv_rows = _read_action_csv(out_dir / "acciones_recuperacion_clinica.csv")
    assert all(r["org_id"] == "CLINICA_SUR_01" for r in csv_rows)
    assert any(r["tipo_hallazgo"] == "EXPIRED_LOT_QUARANTINE" and r["monto_recuperable_clp"] == "0" for r in csv_rows)
    assert any(r["tipo_hallazgo"] == "UNLOGGED_BILL_OR_GAP" and r["monto_recuperable_clp"] == "0" for r in csv_rows)

    # Mode rejections in run_clinic_48h_audit
    with pytest.raises(ValueError):
        run_clinic_48h_audit(
            po_csv=TPL_DIR / "plantilla_compras_clinica_anon.csv",
            movements_csv=TPL_DIR / "plantilla_movimientos_kardex_anon.csv",
            out_dir=tmp_path / "bad_mov",
        )
    with pytest.raises(ValueError):
        run_clinic_48h_audit(
            po_csv=TPL_DIR / "plantilla_compras_clinica_anon.csv",
            consignment_csv=TPL_DIR / "plantilla_consignacion_pabellon_anon.csv",
            or_usage_csv=TPL_DIR / "plantilla_uso_pabellon_anon.csv",
            account_charges_csv=TPL_DIR / "plantilla_cargos_cuenta_anon.csv",
            vendor_invoices_csv=TPL_DIR / "plantilla_facturas_consignacion_anon.csv",
            out_dir=tmp_path / "bad_both",
        )
    with pytest.raises(ValueError):
        run_clinic_48h_audit(
            po_csv=TPL_DIR / "plantilla_compras_clinica_anon.csv",
            or_usage_csv=TPL_DIR / "plantilla_uso_pabellon_anon.csv",
            out_dir=tmp_path / "bad_incomplete",
        )


def test_run_consignment_audit_1way_3way_and_rejections(tmp_path: Path) -> None:
    out_1w = tmp_path / "cons_1w"
    res_1w = run_consignment_audit(
        consignment_csv=TPL_DIR / "plantilla_consignacion_pabellon_anon.csv",
        out_dir=out_1w,
    )
    assert res_1w["schema"] == "valar-consignment-audit/1"
    assert res_1w["mode"] == "consolidated_1way"
    assert "org_id" not in res_1w
    assert res_1w["total_recoverable_exposure_clp"] == "2970000"
    events_1w = read_jsonl(out_1w / "consignment_audit_events.jsonl")
    assert verify_chain(events_1w) == []
    assert any(ev.get("module") == "SAFE_STAGING" for ev in events_1w)
    assert (out_1w / "consignment_audit_report.json").exists()
    assert (out_1w / "consignment_safe_staging_drafts.json").exists()
    assert (out_1w / "informe_ejecutivo_consignacion.md").exists()
    raw_1w, headers_1w, rows_1w = _read_action_csv(out_1w / "acciones_recuperacion_clinica.csv")
    assert raw_1w.startswith(b"\xef\xbb\xbf")
    assert headers_1w == list(ACTION_CSV_HEADERS)
    assert all(r["org_id"] == "" for r in rows_1w)

    out_3w = tmp_path / "cons_3w"
    res_3w = run_consignment_audit(
        or_usage_csv=TPL_DIR / "plantilla_uso_pabellon_anon.csv",
        account_charges_csv=TPL_DIR / "plantilla_cargos_cuenta_anon.csv",
        vendor_invoices_csv=TPL_DIR / "plantilla_facturas_consignacion_anon.csv",
        agreed_prices_csv=TPL_DIR / "plantilla_precios_convenio_clinica_anon.csv",
        org_id="CLINICA_NORTE_02",
        out_dir=out_3w,
    )
    assert res_3w["mode"] == "separate_3way"
    assert res_3w["org_id"] == "CLINICA_NORTE_02"
    assert {e["file"] for e in res_3w["input_seal"]["inputs"]} == {
        "plantilla_uso_pabellon_anon.csv",
        "plantilla_cargos_cuenta_anon.csv",
        "plantilla_facturas_consignacion_anon.csv",
        "plantilla_precios_convenio_clinica_anon.csv",
    }
    assert verify_chain(read_jsonl(out_3w / "consignment_audit_events.jsonl")) == []

    # Reject 0-of-2, both-of-2, incomplete 3-way
    with pytest.raises(ValueError):
        run_consignment_audit(out_dir=tmp_path / "bad_0")
    with pytest.raises(ValueError):
        run_consignment_audit(
            consignment_csv=TPL_DIR / "plantilla_consignacion_pabellon_anon.csv",
            or_usage_csv=TPL_DIR / "plantilla_uso_pabellon_anon.csv",
            account_charges_csv=TPL_DIR / "plantilla_cargos_cuenta_anon.csv",
            vendor_invoices_csv=TPL_DIR / "plantilla_facturas_consignacion_anon.csv",
            out_dir=tmp_path / "bad_both",
        )
    with pytest.raises(ValueError):
        run_consignment_audit(
            or_usage_csv=TPL_DIR / "plantilla_uso_pabellon_anon.csv",
            account_charges_csv=TPL_DIR / "plantilla_cargos_cuenta_anon.csv",
            out_dir=tmp_path / "bad_inc",
        )


def test_xlsx_end_to_end_intake_and_phi_rejection(tmp_path: Path) -> None:
    po_xlsx = _write_simple_xlsx(
        tmp_path / "compras.xlsx",
        [
            [
                ("s", "orden_compra"),
                ("s", "proveedor"),
                ("s", "sku"),
                ("s", "bodega"),
                ("s", "cantidad"),
                ("s", "precio_unitario"),
                ("s", "moneda"),
            ],
            # 12.455 UF numeric POSIX cell MUST NOT suffer 1000x corruption (AUD-001)
            [
                ("s", "OC-X1"),
                ("s", "MEDTECH 77.137.860-9"),
                ("s", "SKU_UF"),
                ("s", "PABELLON"),
                ("n", "2"),
                ("n", "12.455"),
                ("s", "UF"),
            ],
        ],
    )
    agreed_xlsx = _write_simple_xlsx(
        tmp_path / "convenios.xlsx",
        [
            [("s", "sku"), ("s", "proveedor"), ("s", "precio_pactado"), ("s", "moneda")],
            [("s", "SKU_UF"), ("s", "MEDTECH 77.137.860-9"), ("n", "10.000"), ("s", "UF")],
        ],
    )
    out_dir = tmp_path / "xlsx_out"
    res = run_clinic_48h_audit(
        po_csv=po_xlsx,
        agreed_prices_csv=agreed_xlsx,
        fx_rates={"UF": Decimal("40000")},
        out_dir=out_dir,
    )
    # unit_p = 12.455 * 40000 = 498200; agreed = 10 * 40000 = 400000; overprice = (98200 * 2) = 196400
    assert res["price_dispersion"]["total_off_contract_overprice_clp"] == "196400"
    assert res["pareto"]["total_clp_spend"] == "996400"
    assert verify_chain(read_jsonl(out_dir / "clinic_audit_events.jsonl")) == []

    # Real .xlsx with PHI header or personal RUT MUST fail closed
    phi_xlsx = _write_simple_xlsx(
        tmp_path / "phi_compras.xlsx",
        [
            [("s", "orden_compra"), ("s", "sku"), ("s", "cantidad"), ("s", "precio_unitario"), ("s", "Ficha Clínica")],
            [("s", "OC-BAD"), ("s", "SKU_1"), ("n", "1"), ("n", "1000"), ("s", "HC-991")],
        ],
    )
    with pytest.raises(ClinicalBoundaryViolationError) as exc_phi:
        run_clinic_48h_audit(po_csv=phi_xlsx, out_dir=tmp_path / "phi_xlsx_out")
    assert "HC-991" not in str(exc_phi.value)
    assert not (tmp_path / "phi_xlsx_out").exists()


def test_supply_clinic_submodules_fail_closed_on_phi(tmp_path: Path) -> None:
    bad_po = tmp_path / "bad_po.csv"
    bad_po.write_text(
        "orden_compra;sku;cantidad;precio_unitario;monto_neto;moneda;rut_paciente\nOC1;S1;1;100;100;CLP;12345678-9\n",
        encoding="utf-8",
    )
    with pytest.raises(ClinicalBoundaryViolationError):
        audit_price_dispersion(bad_po)

    bad_k = tmp_path / "bad_k.csv"
    bad_k.write_text(
        "hospital_id;bodega;sku;ven_class;lot_id;quantity;daily_demand;days_to_expiry;patient_name\nH1;B1;S1;VITAL;L1;10;1;5;Juan\n",
        encoding="utf-8",
    )
    with pytest.raises(ClinicalBoundaryViolationError):
        audit_kardex_fefo(bad_k)

    bad_c = tmp_path / "bad_c.csv"
    bad_c.write_text(
        "case_id_anon;pabellon;sku;udi_lot;qty_used_or;qty_billed_patient_account;qty_invoiced_vendor;contract_unit_price_clp;invoiced_unit_price_clp;ficha_clinica\n"
        "C1;P1;S1;U1;1;1;1;100;100;HC-1\n",
        encoding="utf-8",
    )
    with pytest.raises(ClinicalBoundaryViolationError):
        audit_or_consignment(bad_c)


# ---------------------------------------------------------------------------
# 7. Phase 4 Adversarial Audit Remediation Tests (AUD-001, AUD-003, AUD-004, AUD-007)
# ---------------------------------------------------------------------------


def test_or_consignment_3way_aud001_precedence_tipo_moneda_and_dual_supplier_cols(tmp_path: Path) -> None:
    # (a) Complete AUD-012 precedence:
    # agreed_prices exact supplier > agreed_prices '*' fallback > vendor_invoices > or_usage > None
    agreed_prec = tmp_path / "agreed_prec.csv"
    agreed_prec.write_text(
        "sku;proveedor;precio_pactado;TipoMoneda\n"
        "SKU_P1;SUPP_A;100000;CLP\n"
        "SKU_P1;*;110000;CLP\n"
        "SKU_P2;SUPP_A;90000;CLP\n"
        "SKU_P2;*;110000;CLP\n",
        encoding="utf-8",
    )
    or_prec = tmp_path / "or_prec.csv"
    or_prec.write_text(
        "case_id_anon;pabellon;sku;proveedor;qty_used_or;contract_unit_price_clp;TipoMoneda\n"
        "CASE_1;PAB_1;SKU_P1;SUPP_A;1;130000;CLP\n"
        "CASE_2;PAB_1;SKU_P2;SUPP_OTHER;1;130000;CLP\n"
        "CASE_3;PAB_1;SKU_P3;SUPP_A;1;130000;CLP\n"
        "CASE_4;PAB_1;SKU_P4;SUPP_A;1;130000;CLP\n"
        "CASE_5;PAB_1;SKU_P5;SUPP_A;1;;CLP\n",
        encoding="utf-8",
    )
    acct_prec = tmp_path / "acct_prec.csv"
    acct_prec.write_text(
        "case_id_anon;pabellon;sku;qty_billed_patient_account\n"
        "CASE_1;PAB_1;SKU_P1;1\n"
        "CASE_2;PAB_1;SKU_P2;1\n"
        "CASE_3;PAB_1;SKU_P3;1\n"
        "CASE_4;PAB_1;SKU_P4;1\n"
        "CASE_5;PAB_1;SKU_P5;1\n",
        encoding="utf-8",
    )
    inv_prec = tmp_path / "inv_prec.csv"
    inv_prec.write_text(
        "invoice_id;invoice_date;case_id_anon;pabellon;sku;proveedor;qty_invoiced_vendor;invoiced_unit_price_clp;contract_unit_price_clp;TipoMoneda\n"
        "F1;2026-10-01;CASE_1;PAB_1;SKU_P1;SUPP_A;1;150000;120000;CLP\n"
        "F2;2026-10-02;CASE_2;PAB_1;SKU_P2;SUPP_OTHER;1;150000;120000;CLP\n"
        "F3;2026-10-03;CASE_3;PAB_1;SKU_P3;SUPP_A;1;150000;120000;CLP\n"
        "F4;2026-10-04;CASE_4;PAB_1;SKU_P4;SUPP_A;1;150000;;CLP\n"
        "F5;2026-10-05;CASE_5;PAB_1;SKU_P5;SUPP_A;1;150000;;CLP\n",
        encoding="utf-8",
    )
    res_prec = audit_or_consignment_3way(
        or_prec, acct_prec, inv_prec, agreed_prices_file=agreed_prec
    )
    assert res_prec["conservation"]["conserved"] is True
    assert res_prec["authorized_contract_value_clp"] == "460000"  # 100k + 110k + 120k + 130k
    assert res_prec["vendor_overcharge_clp"] == "140000"  # 50k + 40k + 30k + 20k
    assert res_prec["no_contract_ref_invoiced_clp"] == "150000"  # CASE_5
    over_by_case = {
        a["case_id_anon"]: a["contract_unit_price_clp"]
        for a in res_prec["alerts"]
        if a["alert"] == "CONSIGNMENT_INVOICE_OVERCHARGE"
    }
    assert over_by_case == {
        "CASE_1": "100000.00",
        "CASE_2": "110000.00",
        "CASE_3": "120000.00",
        "CASE_4": "130000.00",
    }
    assert any(
        a["alert"] == "MISSING_CONTRACT_PRICE" and a["case_id_anon"] == "CASE_5"
        for a in res_prec["alerts"]
    )

    # (b) agreed_prices_file with TipoMoneda=UF:
    # without fx_rates -> CLP invoice MUST NOT compare against unconverted UF
    # with fx_rates -> UF converts cleanly to CLP and matches
    agreed_uf = tmp_path / "agreed_uf_tipo.csv"
    agreed_uf.write_text(
        "sku;proveedor;precio_pactado;TipoMoneda\n"
        "SKU_UF;SUPP_UF;10;UF\n",
        encoding="utf-8",
    )
    or_uf = tmp_path / "or_uf.csv"
    or_uf.write_text(
        "case_id_anon;pabellon;sku;proveedor;qty_used_or;TipoMoneda\n"
        "CASE_UF;PAB_2;SKU_UF;SUPP_UF;1;CLP\n",
        encoding="utf-8",
    )
    acct_uf = tmp_path / "acct_uf.csv"
    acct_uf.write_text(
        "case_id_anon;pabellon;sku;qty_billed_patient_account\n"
        "CASE_UF;PAB_2;SKU_UF;1\n",
        encoding="utf-8",
    )
    inv_uf = tmp_path / "inv_uf.csv"
    inv_uf.write_text(
        "invoice_id;invoice_date;case_id_anon;pabellon;sku;proveedor;qty_invoiced_vendor;invoiced_unit_price_clp;TipoMoneda\n"
        "FUF-1;2026-10-06;CASE_UF;PAB_2;SKU_UF;SUPP_UF;1;420000;CLP\n",
        encoding="utf-8",
    )
    res_uf_no_fx = audit_or_consignment_3way(
        or_uf, acct_uf, inv_uf, agreed_prices_file=agreed_uf
    )
    assert res_uf_no_fx["conservation"]["conserved"] is True
    assert res_uf_no_fx["agreed_prices_accounting"]["unconverted_foreign_currency_rows"] == 1
    assert res_uf_no_fx["agreed_prices_accounting"]["valid_rows"] == 0
    assert res_uf_no_fx["vendor_overcharge_clp"] == "0"
    assert res_uf_no_fx["no_contract_ref_invoiced_clp"] == "420000"
    assert any(a["alert"] == "MISSING_CONTRACT_PRICE" for a in res_uf_no_fx["alerts"])

    res_uf_with_fx = audit_or_consignment_3way(
        or_uf,
        acct_uf,
        inv_uf,
        agreed_prices_file=agreed_uf,
        fx_rates={"UF": Decimal("38000")},
    )
    assert res_uf_with_fx["conservation"]["conserved"] is True
    assert res_uf_with_fx["agreed_prices_accounting"]["valid_rows"] == 1
    assert res_uf_with_fx["agreed_prices_accounting"]["unconverted_foreign_currency_rows"] == 0
    assert res_uf_with_fx["authorized_contract_value_clp"] == "380000"
    assert res_uf_with_fx["vendor_overcharge_clp"] == "40000"
    assert res_uf_with_fx["no_contract_ref_invoiced_clp"] == "0"

    # (c) agreed_prices_file containing BOTH proveedor and NombreProveedor simultaneously -> NO collision
    agreed_dual = tmp_path / "agreed_dual.csv"
    agreed_dual.write_text(
        "sku;proveedor;NombreProveedor;precio_pactado;TipoMoneda\n"
        "SKU_UF;77.137.860-9;SUPP_UF;350000;CLP\n",
        encoding="utf-8",
    )
    res_dual = audit_or_consignment_3way(
        or_uf, acct_uf, inv_uf, agreed_prices_file=agreed_dual
    )
    assert res_dual["conservation"]["conserved"] is True
    assert res_dual["authorized_contract_value_clp"] == "350000"
    assert res_dual["vendor_overcharge_clp"] == "70000"
    assert "77.137.860-9" not in json.dumps(res_dual)
    assert "SUPP_UF" not in json.dumps(res_dual)
    assert_no_floats(res_dual)
    assert_no_phi_or_samd(res_dual)

    # (d) 1-way audit_or_consignment also respects TipoMoneda=UF (no silent CLP fallback)
    cons_1w_uf = tmp_path / "cons_1w_tipo_uf.csv"
    cons_1w_uf.write_text(
        "case_id_anon;pabellon;sku;qty_used_or;qty_billed_patient_account;qty_invoiced_vendor;contract_unit_price_clp;invoiced_unit_price_clp;TipoMoneda\n"
        "C1W_UF;PAB_1;SKU_UF;1;1;1;10;12;UF\n",
        encoding="utf-8",
    )
    res_1w_no_fx = audit_or_consignment(cons_1w_uf)
    assert res_1w_no_fx["conservation"]["conserved"] is True
    assert res_1w_no_fx["unconverted_foreign_currency_rows"] == 1
    assert res_1w_no_fx["total_vendor_invoiced_clp"] == "0"
    assert res_1w_no_fx["by_currency"]["UF"]["unconverted_rows"] == "1"

    res_1w_fx = audit_or_consignment(cons_1w_uf, fx_rates={"UF": Decimal("38000")})
    assert res_1w_fx["conservation"]["conserved"] is True
    assert res_1w_fx["unconverted_foreign_currency_rows"] == 0
    assert res_1w_fx["authorized_contract_value_clp"] == "380000"
    assert res_1w_fx["vendor_overcharge_clp"] == "76000"


def test_aud003_rut_proveedor_corporate_passes_and_personal_fails_closed(tmp_path: Path) -> None:
    po_corp = tmp_path / "po_rut_corp.csv"
    po_corp.write_text(
        "orden_compra;rut_proveedor;sku;segmento_onu;bodega;cantidad;precio_unitario;monto_neto;moneda\n"
        "OC-R1;77.137.860-9;SKU_R;42;BODEGA_1;4;6000;24000;CLP\n",
        encoding="utf-8",
    )
    agreed_corp = tmp_path / "agreed_rut_corp.csv"
    agreed_corp.write_text(
        "sku;rut_proveedor;precio_pactado;moneda\n"
        "SKU_R;77.137.860-9;5000;CLP\n",
        encoding="utf-8",
    )
    pareto_res = analyze_procurement_pareto(po_corp)
    assert pareto_res["conservation"]["conserved"] is True
    assert pareto_res["total_clp_spend"] == "24000"
    assert "77.137.860-9" not in json.dumps(pareto_res)

    disp_res = audit_price_dispersion(po_corp, agreed_corp)
    assert disp_res["conservation"]["conserved"] is True
    assert disp_res["total_off_contract_overprice_clp"] == "4000"
    assert "77.137.860-9" not in json.dumps(disp_res)

    # Also verify agreed_prices_file in 3-way OR consignment accepts corporate rut_proveedor
    or_u = tmp_path / "or_r.csv"
    or_u.write_text("case_id_anon;pabellon;sku;qty_used_or\nC_R;P1;SKU_R;2\n", encoding="utf-8")
    acct = tmp_path / "acct_r.csv"
    acct.write_text("case_id_anon;pabellon;sku;qty_billed_patient_account\nC_R;P1;SKU_R;2\n", encoding="utf-8")
    inv = tmp_path / "inv_r.csv"
    inv.write_text(
        "invoice_id;invoice_date;case_id_anon;pabellon;sku;qty_invoiced_vendor;invoiced_unit_price_clp;moneda\n"
        "FR-1;2026-10-01;C_R;P1;SKU_R;2;6000;CLP\n",
        encoding="utf-8",
    )
    cons_res = audit_or_consignment_3way(or_u, acct, inv, agreed_prices_file=agreed_corp)
    assert cons_res["conservation"]["conserved"] is True
    assert "77.137.860-9" not in json.dumps(cons_res)

    # Personal RUT (< 50_000_000) in rut_proveedor MUST fail closed everywhere
    po_pers = tmp_path / "po_rut_pers.csv"
    po_pers.write_text(
        "orden_compra;rut_proveedor;sku;segmento_onu;bodega;cantidad;precio_unitario;monto_neto;moneda\n"
        "OC-R2;12.345.678-9;SKU_R;42;BODEGA_1;4;6000;24000;CLP\n",
        encoding="utf-8",
    )
    agreed_pers = tmp_path / "agreed_rut_pers.csv"
    agreed_pers.write_text(
        "sku;rut_proveedor;precio_pactado;moneda\n"
        "SKU_R;12.345.678-9;5000;CLP\n",
        encoding="utf-8",
    )
    with pytest.raises(ClinicalBoundaryViolationError) as exc_p:
        analyze_procurement_pareto(po_pers)
    assert "12.345.678-9" not in str(exc_p.value)

    with pytest.raises(ClinicalBoundaryViolationError) as exc_d:
        audit_price_dispersion(po_corp, agreed_pers)
    assert "12.345.678-9" not in str(exc_d.value)

    with pytest.raises(ClinicalBoundaryViolationError) as exc_c:
        audit_or_consignment_3way(or_u, acct, inv, agreed_prices_file=agreed_pers)
    assert "12.345.678-9" not in str(exc_c.value)

    # Corporate RUT in vendor_invoices_file MUST still fail closed (exception is agreed_prices_file only)
    inv_corp_rut = tmp_path / "inv_corp_rut.csv"
    inv_corp_rut.write_text(
        "invoice_id;invoice_date;case_id_anon;pabellon;sku;rut_proveedor;qty_invoiced_vendor;invoiced_unit_price_clp;moneda\n"
        "FR-2;2026-10-01;C_R;P1;SKU_R;77.137.860-9;2;6000;CLP\n",
        encoding="utf-8",
    )
    with pytest.raises(ClinicalBoundaryViolationError):
        audit_or_consignment_3way(or_u, acct, inv_corp_rut)


def test_aud004_kardex_movements_applied_vs_explicit_demand_report_wording(tmp_path: Path) -> None:
    # Case 1: movements_csv provided as backup while all Kardex SKUs carry explicit daily_demand (movements_applied_skus == 0)
    out_explicit = tmp_path / "out_explicit"
    res_explicit = run_clinic_48h_audit(
        po_csv=TPL_DIR / "plantilla_compras_clinica_anon.csv",
        agreed_prices_csv=TPL_DIR / "plantilla_precios_convenio_clinica_anon.csv",
        kardex_csv=TPL_DIR / "plantilla_kardex_farmacia_ven_anon.csv",
        movements_csv=TPL_DIR / "plantilla_movimientos_kardex_anon.csv",
        out_dir=out_explicit,
    )
    k_exp = res_explicit["kardex_fefo"]
    assert k_exp["movements_applied_skus"] == 0
    assert k_exp["kardex_explicit_demand_skus"] == len(k_exp["sku_summaries"])
    assert k_exp["kardex_explicit_demand_skus"] > 0
    md_explicit = (out_explicit / "informe_ejecutivo_clinica_48h.md").read_text(encoding="utf-8")
    assert "Movimientos provistos como respaldo" in md_explicit
    assert "no requeridos" in md_explicit
    assert "Demanda derivada desde movimientos" not in md_explicit

    # Case 2: Kardex omits daily_demand so movements are actually applied (movements_applied_skus > 0)
    raw_lines = (TPL_DIR / "plantilla_kardex_farmacia_ven_anon.csv").read_text(encoding="utf-8").splitlines()
    stripped = tmp_path / "kardex_derived.csv"
    out_lines: list[str] = []
    for line in raw_lines:
        parts = line.split(";")
        del parts[6]
        out_lines.append(";".join(parts))
    stripped.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

    out_derived = tmp_path / "out_derived"
    res_derived = run_clinic_48h_audit(
        po_csv=TPL_DIR / "plantilla_compras_clinica_anon.csv",
        agreed_prices_csv=TPL_DIR / "plantilla_precios_convenio_clinica_anon.csv",
        kardex_csv=stripped,
        movements_csv=TPL_DIR / "plantilla_movimientos_kardex_anon.csv",
        out_dir=out_derived,
    )
    k_der = res_derived["kardex_fefo"]
    assert k_der["movements_applied_skus"] == len(k_der["sku_summaries"])
    assert k_der["movements_applied_skus"] > 0
    assert k_der["kardex_explicit_demand_skus"] == 0
    md_derived = (out_derived / "informe_ejecutivo_clinica_48h.md").read_text(encoding="utf-8")
    assert "Demanda derivada desde movimientos" in md_derived
    assert "no requeridos" not in md_derived


def test_aud007_or_consignment_clp_fx_rejection_and_kardex_ven_consistency(tmp_path: Path) -> None:
    # 1. or_consignment rejects CLP fx_rate != 1 (1-way and 3-way) and accepts CLP == 1
    with pytest.raises(ValueError, match="CLP"):
        audit_or_consignment(
            TPL_DIR / "plantilla_consignacion_pabellon_anon.csv",
            fx_rates={"CLP": Decimal("2")},
        )
    with pytest.raises(ValueError, match="CLP"):
        audit_or_consignment_3way(
            TPL_DIR / "plantilla_uso_pabellon_anon.csv",
            TPL_DIR / "plantilla_cargos_cuenta_anon.csv",
            TPL_DIR / "plantilla_facturas_consignacion_anon.csv",
            fx_rates={"clp": Decimal("0.5")},
        )
    ok_clp = audit_or_consignment(
        TPL_DIR / "plantilla_consignacion_pabellon_anon.csv",
        fx_rates={"CLP": Decimal("1")},
    )
    assert ok_clp["conservation"]["conserved"] is True

    # 2. kardex_fefo rejects conflicting ven_class across lots of same (hospital_id, bodega, sku)
    k_bad_ven = tmp_path / "kardex_bad_ven.csv"
    k_bad_ven.write_text(
        "hospital_id;bodega;sku;ven_class;lot_id;quantity;daily_demand;days_to_expiry;unit_cost_clp\n"
        "H1;B1;SKU_V;VITAL;L1;10;2;15;1000\n"
        "H1;B1;SKU_V;ESSENTIAL;L2;20;2;45;1000\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Inconsistent ven_class"):
        audit_kardex_fefo(k_bad_ven)

    # Case-insensitive matching ven_class in same group succeeds cleanly
    k_same_ven = tmp_path / "kardex_same_ven.csv"
    k_same_ven.write_text(
        "hospital_id;bodega;sku;ven_class;lot_id;quantity;daily_demand;days_to_expiry;unit_cost_clp\n"
        "H1;B1;SKU_V;VITAL;L1;10;2;15;1000\n"
        "H1;B1;SKU_V;Vital;L2;20;2;45;1000\n",
        encoding="utf-8",
    )
    res_same_ven = audit_kardex_fefo(k_same_ven)
    assert res_same_ven["conserved"] is True
    assert res_same_ven["kardex_explicit_demand_skus"] == 1
    assert res_same_ven["movements_applied_skus"] == 0


# ---------------------------------------------------------------------------
# 8. v0.6.0 Rama 3: Executive .xlsx Workbooks, Formula-Safe CSV, Indexed Drafts & Quarantine
# ---------------------------------------------------------------------------


def _read_all_xlsx_xml_text(xlsx_path: Path) -> str:
    parts: list[str] = []
    with zipfile.ZipFile(xlsx_path, "r") as zf:
        for name in sorted(zf.namelist()):
            if name.endswith((".xml", ".rels")):
                parts.append(zf.read(name).decode("utf-8"))
    return "\n".join(parts)


def test_v06_supply_clinic_public_exports() -> None:
    assert "auto" in SUPPORTED_ERP_PROFILES
    assert "sap" in SUPPORTED_ERP_PROFILES
    assert "po" in INSPECTABLE_TABLE_KINDS
    assert QUARANTINE_REASON_PRECEDENCE[0] == "MISSING_CASE_ID"
    assert callable(inspect_input_file)
    assert callable(resolve_erp_profile)


def test_v06_clinic_7sheet_xlsx_even_without_optional_modules_and_sealed_hash(tmp_path: Path) -> None:
    po_only = tmp_path / "po_only.csv"
    po_only.write_text(
        "orden_compra;NombreProveedor;sku;segmento_onu;bodega;cantidad;precio_unitario;monto_neto;moneda\n"
        "OC-MIN-1;MEDTECH SPA 77.137.860-9;SKU_M1;42;BODEGA_1;5;4000;20000;CLP\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "clinic_minimal"
    report = run_clinic_48h_audit(po_csv=po_only, out_dir=out_dir)

    xlsx_path = out_dir / "informe_ejecutivo_clinica_48h.xlsx"
    assert xlsx_path.exists()
    assert list_xlsx_sheets(xlsx_path) == list(CLINIC_XLSX_SHEETS)
    assert len(CLINIC_XLSX_SHEETS) == 7

    # Optional module sheets MUST still exist with headers and 0 rows
    for empty_sheet in ("Sobreprecios", "Empaques_Sospechosos", "Kardex_FEFO", "Consignacion_OR", "Cuarentena"):
        fmt, hdrs, rows = read_table_safe(xlsx_path, sheet_name=empty_sheet)
        assert fmt == "xlsx"
        assert len(hdrs) >= 5
        assert rows == []

    # workbook_artifact MUST be sealed inside report["canonical_sha256"]
    wb_meta = report["workbook_artifact"]
    assert wb_meta["path"] == "informe_ejecutivo_clinica_48h.xlsx"
    assert wb_meta["sheets_count"] == 7
    assert wb_meta["sha256"] == hashlib.sha256(xlsx_path.read_bytes()).hexdigest()

    recomputed = canonical_sha256({k: v for k, v in report.items() if k != "canonical_sha256"})
    assert recomputed == report["canonical_sha256"]
    tampered = json.loads(json.dumps(report))
    tampered["workbook_artifact"]["sha256"] = "0" * 64
    assert canonical_sha256({k: v for k, v in tampered.items() if k != "canonical_sha256"}) != report["canonical_sha256"]

    # Zero raw corporate RUT and zero raw supplier name in ANY XML member of .xlsx
    all_xml = _read_all_xlsx_xml_text(xlsx_path)
    assert "77.137.860-9" not in all_xml
    assert "MEDTECH SPA" not in all_xml


def test_v06_clinic_full_xlsx_negative_dte_typed_numeric_quarantine_modulos_and_roundtrip(
    tmp_path: Path,
) -> None:
    po_csv = tmp_path / "po_q.csv"
    po_csv.write_text(
        "orden_compra;NombreProveedor;sku;segmento_onu;bodega;cantidad;precio_unitario;monto_neto;moneda\n"
        "OC-1;MEDTECH SPA 77.137.860-9;SKU_A;42;BODEGA_1;10;6000;60000;CLP\n"
        "OC-2;MEDTECH SPA 77.137.860-9;SKU_A;42;BODEGA_2;10;5000;50000;CLP\n"
        "OC-3;MEDTECH SPA 77.137.860-9;SKU_PACK;42;BODEGA_1;4;3000;12000;CLP\n"
        "OC-4;MEDTECH SPA 77.137.860-9;SKU_VETO;42;BODEGA_1;1;20000;20000;CLP\n"
        # Quarantined row in BOTH pareto (INVALID_AMOUNT) and dispersion (INVALID_QTY) with raw garbage value
        "OC-BAD;RAW_SECRET_SUPP 77.137.860-9;SKU_BAD;42;BODEGA_1;-3;RAW_BAD_VAL;-999;CLP\n",
        encoding="utf-8",
    )
    agreed_csv = tmp_path / "agreed_q.csv"
    agreed_csv.write_text(
        "sku;NombreProveedor;precio_pactado;moneda\n"
        "SKU_A;MEDTECH SPA 77.137.860-9;5000;CLP\n"
        "SKU_PACK;MEDTECH SPA 77.137.860-9;1000;CLP\n"
        "SKU_VETO;MEDTECH SPA 77.137.860-9;1000;CLP\n"
        "SKU_OR;*;100000;CLP\n"
        # Quarantined agreed_prices row -> B1B_AGREED_PRICES & B3_AGREED_PRICES
        "SKU_BAD_AGREED;MEDTECH SPA 77.137.860-9;BAD_PRICE_RAW;CLP\n",
        encoding="utf-8",
    )
    kardex_csv = tmp_path / "kardex_neg.csv"
    kardex_csv.write_text(
        "hospital_id;bodega;sku;ven_class;lot_id;quantity;daily_demand;days_to_expiry;unit_cost_clp\n"
        "H1;B1;SKU_EXP;VITAL;LOT-NEG;10;2;-2;1500\n"
        "H1;B1;SKU_RISK;ESSENTIAL;LOT-RISK;100;2;10;1000\n"
        "H2;B2;SKU_RISK;ESSENTIAL;LOT-DEST;5;2;40;1000\n",
        encoding="utf-8",
    )
    or_u = tmp_path / "or_u_q.csv"
    or_u.write_text(
        "case_id_anon;pabellon;sku;qty_used_or\n"
        "CASE_1;PAB_1;SKU_OR;2\n"
        ";PAB_1;SKU_OR;1\n",  # MISSING_CASE_ID -> B3_OR_CONSIGNMENT
        encoding="utf-8",
    )
    acct = tmp_path / "acct_q.csv"
    acct.write_text(
        "case_id_anon;pabellon;sku;qty_billed_patient_account\n"
        "CASE_1;PAB_1;SKU_OR;1\n",
        encoding="utf-8",
    )
    inv = tmp_path / "inv_q.csv"
    inv.write_text(
        "invoice_id;invoice_date;case_id_anon;pabellon;sku;qty_invoiced_vendor;invoiced_unit_price_clp;moneda\n"
        "FAC-1;2026-11-01;CASE_1;PAB_1;SKU_OR;2;120000;CLP\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "clinic_full_v06"
    report = run_clinic_48h_audit(
        po_csv=po_csv,
        agreed_prices_csv=agreed_csv,
        kardex_csv=kardex_csv,
        or_usage_csv=or_u,
        account_charges_csv=acct,
        vendor_invoices_csv=inv,
        out_dir=out_dir,
    )

    xlsx_path = out_dir / "informe_ejecutivo_clinica_48h.xlsx"
    assert list_xlsx_sheets(xlsx_path) == list(CLINIC_XLSX_SHEETS)

    # 1. Negative days_to_expiry MUST be numeric t="n" without leading apostrophe
    with zipfile.ZipFile(xlsx_path, "r") as zf:
        kardex_xml = zf.read("xl/worksheets/sheet4.xml").decode("utf-8")
    assert 't="n"><v>-2</v>' in kardex_xml
    assert "'-2" not in kardex_xml

    _, _, kardex_rows = read_table_safe(xlsx_path, sheet_name="Kardex_FEFO")
    expired_row = next(r for r in kardex_rows if r["tipo_registro"] == "EXPIRED_LOT_QUARANTINE")
    assert expired_row["days_to_expiry"] == "-2"
    assert not expired_row["days_to_expiry"].startswith("'")
    assert Decimal(expired_row["exposure_clp"]) == Decimal("15000")

    # 2. Round-trip Sobreprecios, Empaques_Sospechosos, Consignacion_OR, Acciones_Recuperacion
    _, _, sobre_rows = read_table_safe(xlsx_path, sheet_name="Sobreprecios")
    assert any(r["tipo_alerta"] == "OFF_CONTRACT_OVERPRICE" and Decimal(r["overprice_clp"]) == Decimal("10000") for r in sobre_rows)
    assert any(r["tipo_alerta"] == "CROSS_BODEGA_PRICE_DISPERSION" and Decimal(r["spread_pct"]) == Decimal("20.00") for r in sobre_rows)

    _, _, emp_rows = read_table_safe(xlsx_path, sheet_name="Empaques_Sospechosos")
    assert any(r["tipo_alerta"] == "PACK_MISMATCH_SUSPECT" and Decimal(r["ratio"]) == Decimal("3.00") for r in emp_rows)
    assert any(r["tipo_alerta"] == "PACK_MISMATCH_VETO" and Decimal(r["ratio"]) == Decimal("20.00") for r in emp_rows)

    _, _, cons_rows = read_table_safe(xlsx_path, sheet_name="Consignacion_OR")
    assert any(r["tipo_alerta"] == "UNBILLED_OR_CONSUMPTION" and Decimal(r["monto_impacto_clp"]) == Decimal("100000") for r in cons_rows)

    _, _, act_rows = read_table_safe(xlsx_path, sheet_name="Acciones_Recuperacion")
    assert len(act_rows) == report["action_items_count"]
    assert all(r["org_id"] == "" for r in act_rows)

    # 3. Cuarentena sheet MUST include column modulo covering all 5 module tags and ZERO raw cell values
    _, q_headers, q_rows = read_table_safe(xlsx_path, sheet_name="Cuarentena")
    assert q_headers == ["modulo", "table", "row_index", "reason", "field"]
    modulos_present = {r["modulo"] for r in q_rows}
    assert modulos_present == {
        "B1_PARETO",
        "B1B_DISPERSION",
        "B1B_AGREED_PRICES",
        "B3_OR_CONSIGNMENT",
        "B3_AGREED_PRICES",
    }
    assert all(int(r["row_index"]) >= 1 for r in q_rows)

    all_xml = _read_all_xlsx_xml_text(xlsx_path)
    for forbidden in ("77.137.860-9", "MEDTECH SPA", "RAW_SECRET_SUPP", "RAW_BAD_VAL", "BAD_PRICE_RAW"):
        assert forbidden not in all_xml

    # 4. Markdown surfaces quarantine_reasons summary and workbook name
    md_text = (out_dir / "informe_ejecutivo_clinica_48h.md").read_text(encoding="utf-8")
    assert "informe_ejecutivo_clinica_48h.xlsx" in md_text
    assert "B1_PARETO" in md_text
    assert "B1B_AGREED_PRICES" in md_text
    assert "B3_OR_CONSIGNMENT" in md_text
    assert "MISSING_CASE_ID=1" in md_text
    assert "INVALID_CONTRACT_PRICE=1" in md_text


def test_v06_consignment_5sheet_xlsx_and_phi_prevents_out_dir_creation(tmp_path: Path) -> None:
    out_3w = tmp_path / "cons_v06_3way"
    report = run_consignment_audit(
        or_usage_csv=TPL_DIR / "plantilla_uso_pabellon_anon.csv",
        account_charges_csv=TPL_DIR / "plantilla_cargos_cuenta_anon.csv",
        vendor_invoices_csv=TPL_DIR / "plantilla_facturas_consignacion_anon.csv",
        agreed_prices_csv=TPL_DIR / "plantilla_precios_convenio_clinica_anon.csv",
        out_dir=out_3w,
    )
    xlsx_path = out_3w / "informe_ejecutivo_consignacion.xlsx"
    assert xlsx_path.exists()
    assert list_xlsx_sheets(xlsx_path) == list(CONSIGNMENT_XLSX_SHEETS)
    assert len(CONSIGNMENT_XLSX_SHEETS) == 5

    wb_meta = report["workbook_artifact"]
    assert wb_meta["path"] == "informe_ejecutivo_consignacion.xlsx"
    assert wb_meta["sheets_count"] == 5
    assert wb_meta["sha256"] == hashlib.sha256(xlsx_path.read_bytes()).hexdigest()
    assert (
        canonical_sha256({k: v for k, v in report.items() if k != "canonical_sha256"})
        == report["canonical_sha256"]
    )

    _, _, brechas_rows = read_table_safe(xlsx_path, sheet_name="Brechas_Sin_Uso")
    assert len(brechas_rows) == 1
    assert brechas_rows[0]["tipo_alerta"] == "UNLOGGED_BILL_OR_GAP"
    assert Decimal(brechas_rows[0]["unlogged_or_gap_qty"]) > Decimal("0")

    _, q_hdrs, q_rows = read_table_safe(xlsx_path, sheet_name="Cuarentena")
    assert q_hdrs == ["modulo", "table", "row_index", "reason", "field"]
    assert q_rows == []

    # PHI violation in consignment audit MUST NOT create out_dir
    phi_cons = tmp_path / "phi_cons.csv"
    phi_cons.write_text(
        "case_id_anon;pabellon;sku;qty_used_or;qty_billed_patient_account;qty_invoiced_vendor;invoiced_unit_price_clp;rut_paciente\n"
        "C1;P1;SKU1;1;1;1;1000;12.345.678-9\n",
        encoding="utf-8",
    )
    phi_out = tmp_path / "must_not_exist_cons_phi"
    with pytest.raises(ClinicalBoundaryViolationError):
        run_consignment_audit(consignment_csv=phi_cons, out_dir=phi_out)
    assert not phi_out.exists()


def test_v06_formula_injection_neutralized_in_csv_and_xlsx_and_unique_draft_ids(
    tmp_path: Path,
) -> None:
    # Two IDENTICAL off-contract alerts carrying =HYPERLINK(...) formula payloads
    po_formula = tmp_path / "po_formula.csv"
    po_formula.write_text(
        "orden_compra;proveedor;sku;bodega;cantidad;precio_unitario;monto_neto;moneda\n"
        '=HYPERLINK("http://evil.invalid","x");PROV_1;SKU_F1;=CMD_BOD;5;1200;6000;CLP\n'
        '=HYPERLINK("http://evil.invalid","x");PROV_1;SKU_F1;=CMD_BOD;5;1200;6000;CLP\n',
        encoding="utf-8",
    )
    agreed_formula = tmp_path / "agreed_formula.csv"
    agreed_formula.write_text(
        "sku;proveedor;precio_pactado;moneda\n"
        "SKU_F1;PROV_1;1000;CLP\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "formula_dup_out"
    report = run_clinic_48h_audit(
        po_csv=po_formula,
        agreed_prices_csv=agreed_formula,
        out_dir=out_dir,
    )
    assert report["safe_staging_drafts_count"] == 2

    # 1. CSV formula neutralization + org_id == "" (never "None")
    raw_csv, _, csv_rows = _read_action_csv(out_dir / "acciones_recuperacion_clinica.csv")
    assert "None" not in raw_csv.decode("utf-8-sig")
    assert len(csv_rows) == 2
    for row in csv_rows:
        assert row["org_id"] == ""
        assert row["identificador"].startswith("'=HYPERLINK(")
        assert row["ambito"].startswith("'=CMD_BOD/")

    # 2. XLSX formula neutralization in BOTH Sobreprecios and Acciones_Recuperacion
    xlsx_path = out_dir / "informe_ejecutivo_clinica_48h.xlsx"
    _, _, sobre_rows = read_table_safe(xlsx_path, sheet_name="Sobreprecios")
    assert len(sobre_rows) == 2
    assert all(r["orden_compra"].startswith("'=HYPERLINK(") for r in sobre_rows)
    assert all(r["bodega"].startswith("'=CMD_BOD") for r in sobre_rows)

    _, _, act_xlsx_rows = read_table_safe(xlsx_path, sheet_name="Acciones_Recuperacion")
    assert len(act_xlsx_rows) == 2
    assert all(r["identificador"].startswith("'=HYPERLINK(") for r in act_xlsx_rows)
    assert all(r["ambito"].startswith("'=CMD_BOD/") for r in act_xlsx_rows)

    # 3. Indexed deterministic unique draft_ids sharing one bundle_created_at_utc, both signable
    drafts_disk = json.loads((out_dir / "clinic_safe_staging_drafts.json").read_text(encoding="utf-8"))
    drafts = drafts_disk["drafts"]
    assert len(drafts) == 2
    assert drafts[0]["created_at_utc"] == drafts[1]["created_at_utc"]
    assert drafts[0]["expires_at_utc"] == drafts[1]["expires_at_utc"]
    assert drafts[0]["draft_id"].startswith("DRF-001-")
    assert drafts[1]["draft_id"].startswith("DRF-002-")
    assert drafts[0]["draft_id"] != drafts[1]["draft_id"]

    created_dt = datetime.fromisoformat(drafts[0]["created_at_utc"].replace("Z", "+00:00"))
    as_of_ok = created_dt + timedelta(seconds=60)
    events_path = out_dir / "clinic_audit_events.jsonl"
    rec1 = record_draft_signoff(
        events_path,
        draft_id=drafts[0]["draft_id"],
        decision="APPROVE",
        actor_id="AUDITOR_01",
        reason="Validado contra contrato",
        as_of_utc=as_of_ok,
        drafts_json=out_dir / "clinic_safe_staging_drafts.json",
    )
    rec2 = record_draft_signoff(
        events_path,
        draft_id=drafts[1]["draft_id"],
        decision="REJECT",
        actor_id="AUDITOR_01",
        reason="Linea duplicada en OC",
        as_of_utc=as_of_ok,
        drafts_json=out_dir / "clinic_safe_staging_drafts.json",
    )
    assert rec1["chain_valid"] is True
    assert rec2["chain_valid"] is True
    assert verify_chain(read_jsonl(events_path)) == []

    # Also verify consignment-audit neutralizes formulas in CSV & XLSX and disambiguates identical alerts
    cons_dup = tmp_path / "cons_formula_dup.csv"
    cons_dup.write_text(
        "case_id_anon;pabellon;sku;qty_used_or;qty_billed_patient_account;qty_invoiced_vendor;contract_unit_price_clp;invoiced_unit_price_clp;moneda\n"
        '=HYPERLINK("http://evil.invalid","c");=PAB_X;SKU_C1;2;1;2;10000;10000;CLP\n'
        '=HYPERLINK("http://evil.invalid","c");=PAB_X;SKU_C1;2;1;2;10000;10000;CLP\n',
        encoding="utf-8",
    )
    cons_out = tmp_path / "cons_formula_out"
    cons_rep = run_consignment_audit(consignment_csv=cons_dup, out_dir=cons_out)
    assert cons_rep["safe_staging_drafts_count"] == 2
    cons_drafts = json.loads((cons_out / "consignment_safe_staging_drafts.json").read_text(encoding="utf-8"))["drafts"]
    assert cons_drafts[0]["draft_id"].startswith("DRF-001-")
    assert cons_drafts[1]["draft_id"].startswith("DRF-002-")
    assert cons_drafts[0]["draft_id"] != cons_drafts[1]["draft_id"]
    _, _, cons_csv_rows = _read_action_csv(cons_out / "acciones_recuperacion_clinica.csv")
    assert all(r["identificador"].startswith("'=HYPERLINK(") and r["org_id"] == "" for r in cons_csv_rows)
    _, _, cons_xlsx_rows = read_table_safe(cons_out / "informe_ejecutivo_consignacion.xlsx", sheet_name="Hallazgos_OR")
    assert all(r["case_id_anon"].startswith("'=HYPERLINK(") for r in cons_xlsx_rows)


def test_v06_mixed_erp_profiles_auto_per_file_in_clinic_48h_audit(tmp_path: Path) -> None:
    # SAP PO + Medisyn agreed_prices + TrakCare kardex under erp_profile="auto"
    sap_po = tmp_path / "sap_po.csv"
    sap_po.write_text(
        "EBELN;LIFNR;MATNR;WERKS;LGORT;MENGE;NETPR;NETWR;WAERS\n"
        "4500001;77.137.860-9;MAT_01;CL01;BOD1;10;6000;60000;CLP\n",
        encoding="utf-8",
    )
    medisyn_agreed = tmp_path / "medisyn_agreed.csv"
    medisyn_agreed.write_text(
        "cod_insumo_medisyn;rut_prestador_juridico;precio_convenio_medisyn;moneda_medisyn\n"
        "MAT_01;77.137.860-9;5000;CLP\n",
        encoding="utf-8",
    )
    trakcare_kardex = tmp_path / "trakcare_kardex.csv"
    trakcare_kardex.write_text(
        "hospital_code_tc;receiving_location;stock_item_code;ven_category_tc;batch_number_tc;stock_on_hand_tc;avg_daily_usage_tc;days_to_exp_tc;unit_cost_tc\n"
        "CLIN_TC_1;BOD_TC;MAT_01;VITAL;LOT_TC_1;5;2;30;5000\n",
        encoding="utf-8",
    )
    out_dir = tmp_path / "mixed_erp_out"
    res = run_clinic_48h_audit(
        po_csv=sap_po,
        agreed_prices_csv=medisyn_agreed,
        kardex_csv=trakcare_kardex,
        erp_profile="auto",
        out_dir=out_dir,
    )
    assert res["erp_profile_requested"] == "auto"
    assert res["pareto"]["erp_profile_resolved"] == "sap"
    assert res["price_dispersion"]["erp_profile_resolved"] == "sap"
    assert res["price_dispersion"]["agreed_prices_erp_profile_resolved"] == "medisyn"
    assert res["kardex_fefo"]["erp_profile_resolved"] == "trakcare"
    assert res["price_dispersion"]["total_off_contract_overprice_clp"] == "10000"
    assert "77.137.860-9" not in _read_all_xlsx_xml_text(out_dir / "informe_ejecutivo_clinica_48h.xlsx")
