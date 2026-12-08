"""Wedge #1 End-to-End Orchestrator: 48-Hour Private Clinic Supply & OR Audit."""

from __future__ import annotations

import csv
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from valar.core import (
    assert_no_floats,
    assert_no_phi_or_samd,
    build_safe_staging_draft,
    canonical_sha256,
    sanitize_spreadsheet_cell,
    seal_event,
    seal_inputs,
    verify_chain,
    write_jsonl,
    write_xlsx_safe,
)

from .erp_profiles import SUPPORTED_ERP_PROFILES
from .kardex_fefo import audit_kardex_fefo
from .or_consignment import audit_or_consignment, audit_or_consignment_3way
from .pareto_spend import analyze_procurement_pareto
from .price_dispersion import audit_price_dispersion

ACTION_CSV_HEADERS: tuple[str, ...] = (
    "org_id",
    "tipo_hallazgo",
    "prioridad",
    "ambito",
    "identificador",
    "monto_recuperable_clp",
    "accion_sugerida",
    "responsable_sugerido",
    "estado",
)

CLINIC_XLSX_SHEETS: tuple[str, ...] = (
    "Resumen",
    "Sobreprecios",
    "Empaques_Sospechosos",
    "Kardex_FEFO",
    "Consignacion_OR",
    "Acciones_Recuperacion",
    "Cuarentena",
)

CONSIGNMENT_XLSX_SHEETS: tuple[str, ...] = (
    "Resumen",
    "Hallazgos_OR",
    "Brechas_Sin_Uso",
    "Acciones_Recuperacion",
    "Cuarentena",
)

_PRIORITY_RANK: dict[str, int] = {
    "P1_CRITICA": 1,
    "P2_ALTA": 2,
    "P3_REVISION": 3,
}

_SUPPORTED_ERP_PROFILE_SET: frozenset[str] = frozenset(SUPPORTED_ERP_PROFILES)


def _validate_erp_profile(erp_profile: str) -> str:
    if not isinstance(erp_profile, str) or erp_profile not in _SUPPORTED_ERP_PROFILE_SET:
        raise ValueError("Unsupported erp_profile")
    return erp_profile


def _normalize_org_id(org_id: str | None) -> str | None:
    if org_id is None:
        return None
    cleaned = org_id.strip()
    if not cleaned:
        return None
    assert_no_phi_or_samd({"org_id": cleaned})
    return cleaned


def _validate_consignment_inputs(
    *,
    consignment_csv: Path | None,
    or_usage_csv: Path | None,
    account_charges_csv: Path | None,
    vendor_invoices_csv: Path | None,
    require_one_mode: bool,
) -> str:
    """Validate consignment mode arguments and return '1way', '3way', or 'none'."""
    three_way = (or_usage_csv, account_charges_csv, vendor_invoices_csv)
    any_3way = any(p is not None for p in three_way)
    all_3way = all(p is not None for p in three_way)

    if consignment_csv is not None and any_3way:
        raise ValueError(
            "Cannot provide both consignment_csv and 3-way consignment files "
            "(or_usage_csv, account_charges_csv, vendor_invoices_csv)"
        )
    if any_3way and not all_3way:
        raise ValueError(
            "Incomplete 3-way consignment inputs: must provide all 3 of "
            "or_usage_csv, account_charges_csv, and vendor_invoices_csv"
        )
    if consignment_csv is not None:
        return "1way"
    if all_3way:
        return "3way"
    if require_one_mode:
        raise ValueError(
            "Consignment audit requires either consignment_csv or all 3 of "
            "or_usage_csv, account_charges_csv, and vendor_invoices_csv"
        )
    return "none"


def _collect_consignment_draft_specs(
    consignment: Mapping[str, Any],
) -> list[tuple[str, str, str, Mapping[str, Any]]]:
    specs: list[tuple[str, str, str, Mapping[str, Any]]] = []
    for a in consignment["alerts"]:
        specs.append(
            (
                f"OR_{a['alert']}",
                f"{a['pabellon']}/{a['sku']}",
                f"Conciliacion pabellon caso {a['case_id_anon']}: {a['alert']}.",
                a,
            )
        )
    return specs


def _build_indexed_drafts(
    draft_specs: Sequence[tuple[str, str, str, Mapping[str, Any]]],
    *,
    org_id: str | None,
    bundle_created_at_utc: datetime,
) -> list[dict[str, Any]]:
    """Build deterministic indexed drafts sharing one bundle_created_at_utc timestamp."""
    drafts: list[dict[str, Any]] = []
    for idx, (draft_type, scope, summary, action_payload) in enumerate(draft_specs, start=1):
        base_draft = build_safe_staging_draft(
            draft_type=draft_type,
            scope=scope,
            summary=summary,
            action_payload=action_payload,
            org_id=org_id,
            created_at_utc=bundle_created_at_utc,
        )
        base_sha = str(base_draft["canonical_sha256"])
        indexed_id = f"DRF-{idx:03d}-{base_sha[:8]}"
        drafts.append(
            build_safe_staging_draft(
                draft_type=draft_type,
                scope=scope,
                summary=summary,
                action_payload=action_payload,
                org_id=org_id,
                draft_id=indexed_id,
                created_at_utc=bundle_created_at_utc,
            )
        )
    return drafts


def _build_action_rows(
    *,
    org_id: str | None,
    dispersion: Mapping[str, Any] | None = None,
    kardex: Mapping[str, Any] | None = None,
    consignment: Mapping[str, Any] | None = None,
) -> list[dict[str, str]]:
    org_cell = org_id if org_id is not None else ""
    rows: list[dict[str, str]] = []

    def _add(
        *,
        tipo_hallazgo: str,
        prioridad: str,
        ambito: str,
        identificador: str,
        monto_recuperable_clp: str,
        accion_sugerida: str,
        responsable_sugerido: str,
        estado: str = "PENDIENTE",
    ) -> None:
        rows.append(
            {
                "org_id": org_cell,
                "tipo_hallazgo": tipo_hallazgo,
                "prioridad": prioridad,
                "ambito": ambito,
                "identificador": identificador,
                "monto_recuperable_clp": monto_recuperable_clp,
                "accion_sugerida": accion_sugerida,
                "responsable_sugerido": responsable_sugerido,
                "estado": estado,
            }
        )

    if dispersion is not None:
        for a in dispersion["off_contract_alerts"]:
            oc = a.get("orden_compra") or a["sku"]
            _add(
                tipo_hallazgo="OFF_CONTRACT_OVERPRICE",
                prioridad="P2_ALTA",
                ambito=f"{a['bodega']}/{a['sku']}",
                identificador=oc,
                monto_recuperable_clp=str(a["overprice_clp"]),
                accion_sugerida=(
                    f"Disputar sobreprecio OC {oc} (+{a['overprice_clp']} CLP sobre convenio) "
                    "y gestionar nota de credito."
                ),
                responsable_sugerido="Abastecimiento / Compras",
            )
        for a in dispersion.get("pack_suspect_alerts", ()):
            oc = a.get("orden_compra") or a["sku"]
            _add(
                tipo_hallazgo="PACK_MISMATCH_SUSPECT",
                prioridad="P3_REVISION",
                ambito=f"{a['bodega']}/{a['sku']}",
                identificador=oc,
                monto_recuperable_clp="0",
                accion_sugerida=(
                    f"Verificar factor empaque ({a['suspected_pack_factor']}) en OC {oc} antes de disputar "
                    f"(referencia sospecha no consolidada: {a['suspect_overprice_clp']} CLP)."
                ),
                responsable_sugerido="Abastecimiento / Bodega",
            )
        for a in dispersion.get("pack_veto_alerts", ()):
            oc = a.get("orden_compra") or a["sku"]
            _add(
                tipo_hallazgo="PACK_MISMATCH_VETO",
                prioridad="P3_REVISION",
                ambito=f"{a['bodega']}/{a['sku']}",
                identificador=oc,
                monto_recuperable_clp="0",
                accion_sugerida=(
                    f"Corregir conversion caja vs. unidad (ratio {a['ratio']}x) en maestro SKU para OC {oc}."
                ),
                responsable_sugerido="Abastecimiento / Maestro SKU",
            )
        for a in dispersion.get("cross_bodega_dispersion_alerts", ()):
            currency = a.get("currency", "CLP")
            _add(
                tipo_hallazgo="CROSS_BODEGA_PRICE_DISPERSION",
                prioridad="P3_REVISION",
                ambito=f"MULTIBODEGA/{a['sku']}",
                identificador=f"{a['sku']} ({currency})",
                monto_recuperable_clp="0",
                accion_sugerida=(
                    f"Homologar precio unitario entre {a['bodegas_count']} bodegas "
                    f"(brecha {a['spread_pct']}% en {currency})."
                ),
                responsable_sugerido="Abastecimiento / Compras",
            )

    if kardex is not None:
        matched_expiry_counter: Counter[tuple[str, str, str, str]] = Counter()
        for m in kardex["lateral_transfer_matches"]:
            key = (m["from_site"], m["sku"], str(m["at_risk_units"]), str(m["exposure_clp"]))
            matched_expiry_counter[key] += 1
            _add(
                tipo_hallazgo="LATERAL_FEFO_TRANSFER",
                prioridad="P2_ALTA",
                ambito=f"{m['from_site']}->{m['to_site']}/{m['sku']}",
                identificador=m["sku"],
                monto_recuperable_clp=str(m["exposure_clp"]),
                accion_sugerida=(
                    f"Trasladar {m['at_risk_units']} u desde {m['from_site']} hacia {m['to_site']} "
                    f"(cobertura destino {m['to_days_of_supply']} d) antes de vencimiento."
                ),
                responsable_sugerido="Quimico Farmaceutico / Bodega",
            )

        for a in kardex["alerts"]:
            alert_type = a["alert"]
            if alert_type == "EXPIRED_LOT_QUARANTINE":
                _add(
                    tipo_hallazgo="EXPIRED_LOT_QUARANTINE",
                    prioridad="P1_CRITICA",
                    ambito=f"{a['hospital_id']}/{a['bodega']}/{a['sku']}",
                    identificador=a["lot_id"],
                    monto_recuperable_clp="0",
                    accion_sugerida=(
                        f"Retirar y bloquear en cuarentena lote vencido {a['lot_id']} "
                        f"({a['expired_units']} u, dte={a['days_to_expiry']}, merma {a['exposure_clp']} CLP)."
                    ),
                    responsable_sugerido="Quimico Farmaceutico / Bodega",
                )
            elif alert_type == "STOCKOUT_IMMINENT_VITAL":
                _add(
                    tipo_hallazgo="STOCKOUT_IMMINENT_VITAL",
                    prioridad="P1_CRITICA",
                    ambito=f"{a['hospital_id']}/{a['bodega']}/{a['sku']}",
                    identificador=a["sku"],
                    monto_recuperable_clp="0",
                    accion_sugerida=(
                        f"Reponer de urgencia insumo VITAL {a['sku']} "
                        f"(cobertura usable {a['days_of_supply']} dias)."
                    ),
                    responsable_sugerido="Jefatura Farmacia / Abastecimiento",
                )
            elif alert_type == "EXPIRY_LATERAL_TRANSFER_CANDIDATE":
                from_site = f"{a['hospital_id']}/{a['bodega']}"
                key = (from_site, a["sku"], str(a["at_risk_units"]), str(a["exposure_clp"]))
                if matched_expiry_counter[key] > 0:
                    matched_expiry_counter[key] -= 1
                    continue
                _add(
                    tipo_hallazgo="EXPIRY_LATERAL_TRANSFER_CANDIDATE",
                    prioridad="P2_ALTA",
                    ambito=f"{from_site}/{a['sku']}",
                    identificador=a["lot_id"],
                    monto_recuperable_clp=str(a["exposure_clp"]),
                    accion_sugerida=(
                        f"Gestionar canje con proveedor o reasignacion para lote {a['lot_id']} "
                        f"({a['at_risk_units']} u en riesgo en {a['days_to_expiry']} d)."
                    ),
                    responsable_sugerido="Quimico Farmaceutico / Abastecimiento",
                )

    if consignment is not None:
        for a in consignment["alerts"]:
            alert_type = a["alert"]
            inv_id = a.get("invoice_id", "")
            ident = f"{a['case_id_anon']}/{inv_id}" if inv_id else a["case_id_anon"]
            if alert_type == "UNBILLED_OR_CONSUMPTION":
                _add(
                    tipo_hallazgo="UNBILLED_OR_CONSUMPTION",
                    prioridad="P1_CRITICA",
                    ambito=f"{a['pabellon']}/{a['sku']}",
                    identificador=a["case_id_anon"],
                    monto_recuperable_clp=str(a["unbilled_leakage_clp"]),
                    accion_sugerida=(
                        f"Regularizar cargo a cuenta en caso {a['case_id_anon']} "
                        f"({a['qty_used_or']} usados en pabellon vs {a['qty_billed_account']} cargados)."
                    ),
                    responsable_sugerido="Facturacion Clinica / Pabellon",
                )
            elif alert_type == "PHANTOM_VENDOR_INVOICE":
                _add(
                    tipo_hallazgo="PHANTOM_VENDOR_INVOICE",
                    prioridad="P1_CRITICA",
                    ambito=f"{a['pabellon']}/{a['sku']}",
                    identificador=ident,
                    monto_recuperable_clp=str(a["phantom_billed_clp"]),
                    accion_sugerida=(
                        f"Objetar cobro proveedor sin respaldo de uso en pabellon para {ident}."
                    ),
                    responsable_sugerido="Abastecimiento / Finanzas",
                )
            elif alert_type == "CONSIGNMENT_INVOICE_OVERCHARGE":
                _add(
                    tipo_hallazgo="CONSIGNMENT_INVOICE_OVERCHARGE",
                    prioridad="P2_ALTA",
                    ambito=f"{a['pabellon']}/{a['sku']}",
                    identificador=ident,
                    monto_recuperable_clp=str(a["overcharge_clp"]),
                    accion_sugerida=(
                        f"Solicitar nota de credito por sobreprecio en consignacion {ident} "
                        f"({a['invoiced_unit_price_clp']} vs convenio {a['contract_unit_price_clp']} CLP)."
                    ),
                    responsable_sugerido="Abastecimiento / Finanzas",
                )
            elif alert_type == "MISSING_CONTRACT_PRICE":
                _add(
                    tipo_hallazgo="MISSING_CONTRACT_PRICE",
                    prioridad="P2_ALTA",
                    ambito=f"{a['pabellon']}/{a['sku']}",
                    identificador=a["case_id_anon"],
                    monto_recuperable_clp="0",
                    accion_sugerida=(
                        f"Cargar precio convenio vigente para {a['sku']} en caso {a['case_id_anon']} "
                        f"(facturado sin convenio: {a['no_contract_ref_invoiced_clp']} CLP)."
                    ),
                    responsable_sugerido="Abastecimiento / Convenios",
                )
        for a in consignment.get("unlogged_bill_or_gap_alerts", ()):
            _add(
                tipo_hallazgo="UNLOGGED_BILL_OR_GAP",
                prioridad="P3_REVISION",
                ambito=f"{a['pabellon']}/{a['sku']}",
                identificador=a["case_id_anon"],
                monto_recuperable_clp="0",
                accion_sugerida=(
                    f"Auditar registro de pabellon vs cargo en cuenta en {a['case_id_anon']} "
                    f"(cargado {a['qty_billed_account']} > usado {a['qty_used_or']}, brecha {a['unlogged_or_gap_qty']} u)."
                ),
                responsable_sugerido="Enfermeria Pabellon / Control Gestion",
            )

    rows.sort(
        key=lambda r: (
            _PRIORITY_RANK.get(r["prioridad"], 99),
            -Decimal(r["monto_recuperable_clp"]),
            r["tipo_hallazgo"],
            r["ambito"],
            r["identificador"],
        )
    )
    assert_no_floats(rows)
    assert_no_phi_or_samd(rows)
    return rows


def _prepare_sanitized_action_csv(
    rows: Sequence[Mapping[str, str]],
) -> tuple[list[str], list[list[str]]]:
    safe_headers = [sanitize_spreadsheet_cell(col) for col in ACTION_CSV_HEADERS]
    safe_rows = [
        [sanitize_spreadsheet_cell(row[col]) for col in ACTION_CSV_HEADERS]
        for row in rows
    ]
    assert_no_phi_or_samd(safe_rows)
    return safe_headers, safe_rows


def _write_action_csv(path: Path, rows: Sequence[Mapping[str, str]]) -> None:
    safe_headers, safe_rows = _prepare_sanitized_action_csv(rows)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh, delimiter=";", lineterminator="\n")
        writer.writerow(safe_headers)
        for safe_row in safe_rows:
            writer.writerow(safe_row)


def _opt_decimal(mapping: Mapping[str, Any], key: str) -> Decimal | None:
    raw = mapping.get(key)
    if raw is None or raw == "":
        return None
    return Decimal(str(raw))


def _consignment_alert_impact_clp(alert: Mapping[str, Any]) -> Decimal:
    alert_type = str(alert.get("alert", ""))
    if alert_type == "UNBILLED_OR_CONSUMPTION":
        return Decimal(str(alert["unbilled_leakage_clp"]))
    if alert_type == "PHANTOM_VENDOR_INVOICE":
        return Decimal(str(alert["phantom_billed_clp"]))
    if alert_type == "CONSIGNMENT_INVOICE_OVERCHARGE":
        return Decimal(str(alert["overcharge_clp"]))
    if alert_type == "MISSING_CONTRACT_PRICE":
        return Decimal(str(alert["no_contract_ref_invoiced_clp"]))
    return Decimal("0")


def _build_sobreprecios_sheet(
    dispersion: Mapping[str, Any],
) -> tuple[tuple[str, ...], list[list[Any]]]:
    headers = (
        "tipo_alerta",
        "orden_compra",
        "sku",
        "bodega",
        "moneda",
        "qty",
        "unit_price_clp",
        "agreed_price_clp",
        "overprice_clp",
        "bodegas_count",
        "min_unit_price",
        "max_unit_price",
        "spread_pct",
    )
    rows: list[list[Any]] = []
    for a in dispersion["off_contract_alerts"]:
        rows.append(
            [
                str(a["alert"]),
                str(a.get("orden_compra", "")),
                str(a["sku"]),
                str(a["bodega"]),
                "CLP",
                Decimal(str(a["qty"])),
                Decimal(str(a["unit_price_clp"])),
                Decimal(str(a["agreed_price_clp"])),
                Decimal(str(a["overprice_clp"])),
                None,
                None,
                None,
                None,
            ]
        )
    for a in dispersion.get("cross_bodega_dispersion_alerts", ()):
        rows.append(
            [
                str(a["alert"]),
                "",
                str(a["sku"]),
                "MULTIBODEGA",
                str(a.get("currency", "CLP")),
                None,
                None,
                None,
                None,
                int(str(a["bodegas_count"])),
                Decimal(str(a["min_unit_price"])),
                Decimal(str(a["max_unit_price"])),
                Decimal(str(a["spread_pct"])),
            ]
        )
    return headers, rows


def _build_empaques_sheet(
    dispersion: Mapping[str, Any],
) -> tuple[tuple[str, ...], list[list[Any]]]:
    headers = (
        "tipo_alerta",
        "orden_compra",
        "sku",
        "bodega",
        "qty",
        "unit_price_clp",
        "agreed_price_clp",
        "ratio",
        "suspected_pack_factor",
        "suspect_overprice_clp",
    )
    rows: list[list[Any]] = []
    for a in dispersion.get("pack_suspect_alerts", ()):
        rows.append(
            [
                str(a["alert"]),
                str(a.get("orden_compra", "")),
                str(a["sku"]),
                str(a["bodega"]),
                Decimal(str(a["qty"])),
                Decimal(str(a["unit_price_clp"])),
                Decimal(str(a["agreed_price_clp"])),
                Decimal(str(a["ratio"])),
                str(a["suspected_pack_factor"]),
                Decimal(str(a["suspect_overprice_clp"])),
            ]
        )
    for a in dispersion.get("pack_veto_alerts", ()):
        rows.append(
            [
                str(a["alert"]),
                str(a.get("orden_compra", "")),
                str(a["sku"]),
                str(a["bodega"]),
                None,
                Decimal(str(a["unit_price_clp"])),
                Decimal(str(a["agreed_price_clp"])),
                Decimal(str(a["ratio"])),
                "",
                None,
            ]
        )
    return headers, rows


def _build_kardex_sheet(
    kardex: Mapping[str, Any] | None,
) -> tuple[tuple[str, ...], list[list[Any]]]:
    headers = (
        "tipo_registro",
        "hospital_id",
        "bodega",
        "sku",
        "ven_class",
        "lot_id",
        "qty",
        "days_to_expiry",
        "days_of_supply",
        "exposure_clp",
        "destino_traslado",
    )
    rows: list[list[Any]] = []
    if kardex is None:
        return headers, rows

    for a in kardex["alerts"]:
        alert_type = str(a["alert"])
        if alert_type == "EXPIRED_LOT_QUARANTINE":
            rows.append(
                [
                    alert_type,
                    str(a["hospital_id"]),
                    str(a["bodega"]),
                    str(a["sku"]),
                    str(a["ven_class"]),
                    str(a["lot_id"]),
                    Decimal(str(a["expired_units"])),
                    int(str(a["days_to_expiry"])),
                    None,
                    Decimal(str(a["exposure_clp"])),
                    "",
                ]
            )
        elif alert_type == "EXPIRY_LATERAL_TRANSFER_CANDIDATE":
            rows.append(
                [
                    alert_type,
                    str(a["hospital_id"]),
                    str(a["bodega"]),
                    str(a["sku"]),
                    str(a["ven_class"]),
                    str(a["lot_id"]),
                    Decimal(str(a["at_risk_units"])),
                    int(str(a["days_to_expiry"])),
                    None,
                    Decimal(str(a["exposure_clp"])),
                    "",
                ]
            )
        elif alert_type == "STOCKOUT_IMMINENT_VITAL":
            rows.append(
                [
                    alert_type,
                    str(a["hospital_id"]),
                    str(a["bodega"]),
                    str(a["sku"]),
                    str(a["ven_class"]),
                    "",
                    None,
                    None,
                    Decimal(str(a["days_of_supply"])),
                    Decimal("0"),
                    "",
                ]
            )

    for m in kardex["lateral_transfer_matches"]:
        from_h, _, from_b = str(m["from_site"]).partition("/")
        rows.append(
            [
                "LATERAL_FEFO_TRANSFER",
                from_h,
                from_b,
                str(m["sku"]),
                "",
                "",
                Decimal(str(m["at_risk_units"])),
                None,
                Decimal(str(m["to_days_of_supply"])),
                Decimal(str(m["exposure_clp"])),
                str(m["to_site"]),
            ]
        )
    return headers, rows


def _build_consignment_alerts_sheet(
    consignment: Mapping[str, Any] | None,
    *,
    include_unlogged_gaps: bool,
) -> tuple[tuple[str, ...], list[list[Any]]]:
    headers = (
        "tipo_alerta",
        "case_id_anon",
        "pabellon",
        "sku",
        "invoice_id",
        "qty_used_or",
        "qty_billed_account",
        "qty_invoiced_vendor",
        "contract_unit_price_clp",
        "invoiced_unit_price_clp",
        "monto_impacto_clp",
    )
    rows: list[list[Any]] = []
    if consignment is None:
        return headers, rows

    for a in consignment["alerts"]:
        rows.append(
            [
                str(a["alert"]),
                str(a["case_id_anon"]),
                str(a["pabellon"]),
                str(a["sku"]),
                str(a.get("invoice_id", "")),
                _opt_decimal(a, "qty_used_or"),
                _opt_decimal(a, "qty_billed_account"),
                _opt_decimal(a, "qty_invoiced_vendor"),
                _opt_decimal(a, "contract_unit_price_clp"),
                _opt_decimal(a, "invoiced_unit_price_clp"),
                _consignment_alert_impact_clp(a),
            ]
        )
    if include_unlogged_gaps:
        for g in consignment.get("unlogged_bill_or_gap_alerts", ()):
            rows.append(
                [
                    str(g["alert"]),
                    str(g["case_id_anon"]),
                    str(g["pabellon"]),
                    str(g["sku"]),
                    "",
                    Decimal(str(g["qty_used_or"])),
                    Decimal(str(g["qty_billed_account"])),
                    None,
                    None,
                    None,
                    Decimal("0"),
                ]
            )
    return headers, rows


def _build_brechas_sin_uso_sheet(
    consignment: Mapping[str, Any],
) -> tuple[tuple[str, ...], list[list[Any]]]:
    headers = (
        "tipo_alerta",
        "case_id_anon",
        "pabellon",
        "sku",
        "qty_used_or",
        "qty_billed_account",
        "unlogged_or_gap_qty",
    )
    rows: list[list[Any]] = [
        [
            str(g["alert"]),
            str(g["case_id_anon"]),
            str(g["pabellon"]),
            str(g["sku"]),
            Decimal(str(g["qty_used_or"])),
            Decimal(str(g["qty_billed_account"])),
            Decimal(str(g["unlogged_or_gap_qty"])),
        ]
        for g in consignment.get("unlogged_bill_or_gap_alerts", ())
    ]
    return headers, rows


def _build_actions_sheet(
    action_rows: Sequence[Mapping[str, str]],
) -> tuple[tuple[str, ...], list[list[Any]]]:
    rows: list[list[Any]] = [
        [
            row["org_id"],
            row["tipo_hallazgo"],
            row["prioridad"],
            row["ambito"],
            row["identificador"],
            Decimal(row["monto_recuperable_clp"]),
            row["accion_sugerida"],
            row["responsable_sugerido"],
            row["estado"],
        ]
        for row in action_rows
    ]
    return ACTION_CSV_HEADERS, rows


def _build_quarantine_sheet(
    *,
    pareto: Mapping[str, Any] | None = None,
    dispersion: Mapping[str, Any] | None = None,
    consignment: Mapping[str, Any] | None = None,
) -> tuple[tuple[str, ...], list[list[Any]]]:
    headers = ("modulo", "table", "row_index", "reason", "field")
    rows: list[list[Any]] = []

    def _extend_from(modulo: str, details: Sequence[Mapping[str, Any]]) -> None:
        for entry in details:
            rows.append(
                [
                    modulo,
                    str(entry["table"]),
                    int(entry["row_index"]),
                    str(entry["reason"]),
                    str(entry["field"]),
                ]
            )

    if pareto is not None:
        _extend_from("B1_PARETO", pareto.get("quarantined_details", ()))
    if dispersion is not None:
        _extend_from("B1B_DISPERSION", dispersion.get("quarantined_details", ()))
        _extend_from(
            "B1B_AGREED_PRICES",
            dispersion.get("agreed_prices_quarantined_details", ()),
        )
    if consignment is not None:
        _extend_from("B3_OR_CONSIGNMENT", consignment.get("quarantined_details", ()))
        agreed_acc = consignment.get("agreed_prices_accounting")
        if isinstance(agreed_acc, Mapping):
            _extend_from("B3_AGREED_PRICES", agreed_acc.get("quarantined_details", ()))

    return headers, rows


def _build_clinic_xlsx_sheets(
    *,
    org_id: str | None,
    erp_profile: str,
    pareto: Mapping[str, Any],
    dispersion: Mapping[str, Any],
    kardex: Mapping[str, Any] | None,
    consignment: Mapping[str, Any] | None,
    total_recoverable: Decimal,
    drafts_count: int,
    action_rows: Sequence[Mapping[str, str]],
) -> dict[str, tuple[Sequence[str], Sequence[Sequence[Any]]]]:
    resumen_headers = ("seccion", "metrica", "valor", "unidad", "observacion")
    resumen_rows: list[list[Any]] = [
        [
            "GENERAL",
            "org_id",
            org_id if org_id is not None else "",
            "texto",
            "Identificador organizacion (vacio si omitido)",
        ],
        ["GENERAL", "erp_profile_solicitado", erp_profile, "texto", "Perfil ERP solicitado"],
        [
            "GENERAL",
            "total_recuperable_clp",
            total_recoverable,
            "CLP",
            "Exposicion total recuperable o controlable consolidada",
        ],
        [
            "GENERAL",
            "safe_staging_drafts_count",
            int(drafts_count),
            "borradores",
            "Borradores solo-lectura con firma humana (TTL 900s)",
        ],
        [
            "GENERAL",
            "action_items_count",
            len(action_rows),
            "acciones",
            "Hallazgos priorizados en plan de recuperacion",
        ],
        [
            "B1_PARETO",
            "erp_profile_resuelto",
            str(pareto["erp_profile_resolved"]),
            "texto",
            "Perfil ERP resuelto para compras",
        ],
        [
            "B1_PARETO",
            "total_clp_spend",
            Decimal(str(pareto["total_clp_spend"])),
            "CLP",
            "Gasto CLP valido auditado",
        ],
        [
            "B1_PARETO",
            "clp_valid_rows",
            int(pareto["clp_valid_rows"]),
            "filas",
            "Lineas CLP validas",
        ],
        [
            "B1_PARETO",
            "unique_skus",
            int(pareto["unique_skus"]),
            "skus",
            "SKUs unicos auditados",
        ],
        [
            "B1_PARETO",
            "top_10pct_sku_share_pct",
            Decimal(str(pareto["sku_pareto"]["top_10pct"])),
            "%",
            f"Top 10% SKUs ({pareto['sku_pareto']['top_10pct_count']})",
        ],
        [
            "B1_PARETO",
            "quarantined_rows",
            int(pareto["quarantined_rows"]),
            "filas",
            "Filas cuarentenadas en Pareto",
        ],
        [
            "B1B_DISPERSION",
            "erp_profile_resuelto",
            str(dispersion["erp_profile_resolved"]),
            "texto",
            "Perfil ERP resuelto para dispersion",
        ],
        [
            "B1B_DISPERSION",
            "off_contract_overprice_clp",
            Decimal(str(dispersion["total_off_contract_overprice_clp"])),
            "CLP",
            "Sobreprecio fuera de convenio",
        ],
        [
            "B1B_DISPERSION",
            "off_contract_overprice_lines",
            int(dispersion["buckets"]["off_contract_overprice_lines"]),
            "lineas",
            "Lineas con sobreprecio fuera de convenio",
        ],
        [
            "B1B_DISPERSION",
            "pack_suspect_lines",
            int(dispersion["buckets"]["pack_suspect_lines"]),
            "lineas",
            "Sospechas de empaque 2x-6x (excluidas del recuperable)",
        ],
        [
            "B1B_DISPERSION",
            "suspect_pack_overprice_clp",
            Decimal(str(dispersion["suspect_pack_overprice_clp"])),
            "CLP",
            "Referencia separada de sospechas de empaque",
        ],
        [
            "B1B_DISPERSION",
            "pack_vetoed_lines",
            int(dispersion["buckets"]["pack_vetoed_lines"]),
            "lineas",
            "Alertas vetadas por posible error caja vs unidad",
        ],
        [
            "B1B_DISPERSION",
            "cross_bodega_dispersion_alerts",
            len(dispersion["cross_bodega_dispersion_alerts"]),
            "skus",
            "SKUs con dispersion entre bodegas",
        ],
        [
            "B1B_DISPERSION",
            "quarantined_rows",
            int(dispersion["quarantined_rows"]),
            "filas",
            "Filas PO cuarentenadas en dispersion",
        ],
        [
            "B1B_AGREED_PRICES",
            "quarantined_rows",
            int(dispersion["agreed_prices_quarantined_rows"]),
            "filas",
            "Filas catalogo convenios cuarentenadas",
        ],
    ]

    if kardex is not None:
        resumen_rows.extend(
            [
                [
                    "B2_KARDEX",
                    "erp_profile_resuelto",
                    str(kardex["erp_profile_resolved"]),
                    "texto",
                    "Perfil ERP resuelto para Kardex",
                ],
                [
                    "B2_KARDEX",
                    "at_risk_exposure_clp",
                    Decimal(str(kardex["total_at_risk_exposure_clp"])),
                    "CLP",
                    "Exposicion por caducidad recuperable",
                ],
                [
                    "B2_KARDEX",
                    "expired_exposure_clp",
                    Decimal(str(kardex["total_expired_exposure_clp"])),
                    "CLP",
                    "Merma lotes vencidos (excluida del recuperable)",
                ],
                [
                    "B2_KARDEX",
                    "lateral_transfer_matches",
                    len(kardex["lateral_transfer_matches"]),
                    "traslados",
                    "Traslados laterales FEFO propuestos",
                ],
            ]
        )
    else:
        resumen_rows.append(
            ["B2_KARDEX", "estado_modulo", "NO_PROVISTO", "texto", "Modulo Kardex FEFO no ejecutado"]
        )

    if consignment is not None:
        resumen_rows.extend(
            [
                [
                    "B3_OR_CONSIGNMENT",
                    "modalidad",
                    str(consignment["mode"]),
                    "texto",
                    "Modalidad de conciliacion pabellon",
                ],
                [
                    "B3_OR_CONSIGNMENT",
                    "total_recoverable_or_exposure_clp",
                    Decimal(str(consignment["total_recoverable_or_exposure_clp"])),
                    "CLP",
                    "Exposicion recuperable de pabellon",
                ],
                [
                    "B3_OR_CONSIGNMENT",
                    "unbilled_or_capture_leakage_clp",
                    Decimal(str(consignment["unbilled_or_capture_leakage_clp"])),
                    "CLP",
                    "Fuga consumo pabellon no cargado a cuenta",
                ],
                [
                    "B3_OR_CONSIGNMENT",
                    "vendor_overcharge_clp",
                    Decimal(str(consignment["vendor_overcharge_clp"])),
                    "CLP",
                    "Sobreprecio en factura de consignacion",
                ],
                [
                    "B3_OR_CONSIGNMENT",
                    "phantom_vendor_billed_clp",
                    Decimal(str(consignment["phantom_vendor_billed_clp"])),
                    "CLP",
                    "Cobro proveedor sin uso registrado",
                ],
                [
                    "B3_OR_CONSIGNMENT",
                    "unlogged_bill_or_gap_count",
                    int(consignment["unlogged_bill_or_gap_count"]),
                    "casos",
                    "Brechas cuenta > uso (control separado)",
                ],
                [
                    "B3_OR_CONSIGNMENT",
                    "quarantined_rows",
                    int(consignment["quarantined_rows"]),
                    "filas",
                    "Filas cuarentenadas en consignacion",
                ],
            ]
        )
    else:
        resumen_rows.append(
            [
                "B3_OR_CONSIGNMENT",
                "estado_modulo",
                "NO_PROVISTO",
                "texto",
                "Modulo Consignacion OR no ejecutado",
            ]
        )

    return {
        "Resumen": (resumen_headers, resumen_rows),
        "Sobreprecios": _build_sobreprecios_sheet(dispersion),
        "Empaques_Sospechosos": _build_empaques_sheet(dispersion),
        "Kardex_FEFO": _build_kardex_sheet(kardex),
        "Consignacion_OR": _build_consignment_alerts_sheet(
            consignment,
            include_unlogged_gaps=True,
        ),
        "Acciones_Recuperacion": _build_actions_sheet(action_rows),
        "Cuarentena": _build_quarantine_sheet(
            pareto=pareto,
            dispersion=dispersion,
            consignment=consignment,
        ),
    }


def _build_consignment_xlsx_sheets(
    *,
    org_id: str | None,
    erp_profile: str,
    consignment: Mapping[str, Any],
    total_recoverable: Decimal,
    drafts_count: int,
    action_rows: Sequence[Mapping[str, str]],
) -> dict[str, tuple[Sequence[str], Sequence[Sequence[Any]]]]:
    resumen_headers = ("seccion", "metrica", "valor", "unidad", "observacion")
    resumen_rows: list[list[Any]] = [
        [
            "GENERAL",
            "org_id",
            org_id if org_id is not None else "",
            "texto",
            "Identificador organizacion (vacio si omitido)",
        ],
        ["GENERAL", "erp_profile_solicitado", erp_profile, "texto", "Perfil ERP solicitado"],
        [
            "GENERAL",
            "modalidad",
            str(consignment["mode"]),
            "texto",
            "Modalidad de conciliacion pabellon",
        ],
        [
            "GENERAL",
            "total_recoverable_exposure_clp",
            total_recoverable,
            "CLP",
            "Exposicion recuperable detectada",
        ],
        [
            "GENERAL",
            "safe_staging_drafts_count",
            int(drafts_count),
            "borradores",
            "Borradores solo-lectura con firma humana (TTL 900s)",
        ],
        [
            "GENERAL",
            "action_items_count",
            len(action_rows),
            "acciones",
            "Hallazgos priorizados en plan de recuperacion",
        ],
        [
            "B3_OR_CONSIGNMENT",
            "total_vendor_invoiced_clp",
            Decimal(str(consignment["total_vendor_invoiced_clp"])),
            "CLP",
            "Total facturado por proveedores",
        ],
        [
            "B3_OR_CONSIGNMENT",
            "authorized_contract_value_clp",
            Decimal(str(consignment["authorized_contract_value_clp"])),
            "CLP",
            "Valor autorizado segun convenio",
        ],
        [
            "B3_OR_CONSIGNMENT",
            "unbilled_or_capture_leakage_clp",
            Decimal(str(consignment["unbilled_or_capture_leakage_clp"])),
            "CLP",
            "Fuga por consumo en pabellon no cargado a cuenta",
        ],
        [
            "B3_OR_CONSIGNMENT",
            "vendor_overcharge_clp",
            Decimal(str(consignment["vendor_overcharge_clp"])),
            "CLP",
            "Sobreprecio en factura de consignacion",
        ],
        [
            "B3_OR_CONSIGNMENT",
            "phantom_vendor_billed_clp",
            Decimal(str(consignment["phantom_vendor_billed_clp"])),
            "CLP",
            "Cobro proveedor sin uso registrado",
        ],
        [
            "B3_OR_CONSIGNMENT",
            "no_contract_ref_invoiced_clp",
            Decimal(str(consignment["no_contract_ref_invoiced_clp"])),
            "CLP",
            "Facturado sin precio convenio de referencia",
        ],
        [
            "B3_OR_CONSIGNMENT",
            "unlogged_bill_or_gap_count",
            int(consignment["unlogged_bill_or_gap_count"]),
            "casos",
            "Brechas cuenta > uso (control separado)",
        ],
        [
            "B3_OR_CONSIGNMENT",
            "quarantined_rows",
            int(consignment["quarantined_rows"]),
            "filas",
            "Filas cuarentenadas en consignacion",
        ],
    ]

    if "erp_profile_resolved" in consignment:
        resumen_rows.append(
            [
                "B3_OR_CONSIGNMENT",
                "erp_profile_resuelto",
                str(consignment["erp_profile_resolved"]),
                "texto",
                "Perfil ERP resuelto",
            ]
        )
    elif isinstance(consignment.get("erp_profiles_resolved"), Mapping):
        for tbl, prof in sorted(consignment["erp_profiles_resolved"].items()):
            resumen_rows.append(
                [
                    "B3_OR_CONSIGNMENT",
                    f"erp_profile_{tbl}",
                    str(prof),
                    "texto",
                    f"Perfil ERP resuelto para {tbl}",
                ]
            )

    agreed_acc = consignment.get("agreed_prices_accounting")
    if isinstance(agreed_acc, Mapping):
        resumen_rows.append(
            [
                "B3_AGREED_PRICES",
                "quarantined_rows",
                int(agreed_acc["quarantined_rows"]),
                "filas",
                "Filas catalogo convenios cuarentenadas",
            ]
        )

    return {
        "Resumen": (resumen_headers, resumen_rows),
        "Hallazgos_OR": _build_consignment_alerts_sheet(
            consignment,
            include_unlogged_gaps=False,
        ),
        "Brechas_Sin_Uso": _build_brechas_sin_uso_sheet(consignment),
        "Acciones_Recuperacion": _build_actions_sheet(action_rows),
        "Cuarentena": _build_quarantine_sheet(consignment=consignment),
    }


def _format_quarantine_md_lines(
    entries: Sequence[tuple[str, int, Mapping[str, int]]],
    *,
    workbook_filename: str,
) -> list[str]:
    total_q = sum(count for _, count, _ in entries)
    lines = [
        f"- Cuarentena trazable (hoja `Cuarentena` en `{workbook_filename}`, cero valores crudos): `{total_q}` filas cuarentenadas.",
    ]
    for modulo, count, reasons in entries:
        if count <= 0:
            continue
        reasons_txt = ", ".join(f"{code}={val}" for code, val in reasons.items())
        lines.append(f"  - `{modulo}`: `{count}` filas ({reasons_txt}).")
    return lines


def run_clinic_48h_audit(
    *,
    po_csv: Path,
    agreed_prices_csv: Path | None = None,
    kardex_csv: Path | None = None,
    movements_csv: Path | None = None,
    consignment_csv: Path | None = None,
    or_usage_csv: Path | None = None,
    account_charges_csv: Path | None = None,
    vendor_invoices_csv: Path | None = None,
    fx_rates: Mapping[str, Decimal] | None = None,
    org_id: str | None = None,
    erp_profile: str = "auto",
    out_dir: Path,
) -> dict[str, Any]:
    """Run deterministic 48h private clinic audit across POs, price dispersion, FEFO Kardex, and OR consignment."""
    _validate_erp_profile(erp_profile)
    if movements_csv is not None and kardex_csv is None:
        raise ValueError("movements_csv requires kardex_csv")

    consignment_mode = _validate_consignment_inputs(
        consignment_csv=consignment_csv,
        or_usage_csv=or_usage_csv,
        account_charges_csv=account_charges_csv,
        vendor_invoices_csv=vendor_invoices_csv,
        require_one_mode=False,
    )
    org_id_norm = _normalize_org_id(org_id)

    input_paths = [
        p
        for p in (
            po_csv,
            agreed_prices_csv,
            kardex_csv,
            movements_csv,
            consignment_csv,
            or_usage_csv,
            account_charges_csv,
            vendor_invoices_csv,
        )
        if p is not None
    ]
    seal = seal_inputs(input_paths)

    pareto = analyze_procurement_pareto(
        po_csv,
        fx_rates=fx_rates,
        erp_profile=erp_profile,
    )
    dispersion = audit_price_dispersion(
        po_csv,
        agreed_prices_csv,
        fx_rates=fx_rates,
        erp_profile=erp_profile,
    )
    kardex = (
        audit_kardex_fefo(
            kardex_csv,
            movements_file=movements_csv,
            erp_profile=erp_profile,
        )
        if kardex_csv is not None
        else None
    )

    consignment: dict[str, Any] | None = None
    if consignment_mode == "1way" and consignment_csv is not None:
        consignment = audit_or_consignment(
            consignment_csv,
            fx_rates=fx_rates,
            erp_profile=erp_profile,
        )
    elif (
        consignment_mode == "3way"
        and or_usage_csv is not None
        and account_charges_csv is not None
        and vendor_invoices_csv is not None
    ):
        consignment = audit_or_consignment_3way(
            or_usage_csv,
            account_charges_csv,
            vendor_invoices_csv,
            agreed_prices_file=agreed_prices_csv,
            fx_rates=fx_rates,
            erp_profile=erp_profile,
        )

    bundle_created_at_utc = datetime.now(timezone.utc).replace(microsecond=0)
    draft_specs: list[tuple[str, str, str, Mapping[str, Any]]] = []
    for a in dispersion["off_contract_alerts"]:
        draft_specs.append(
            (
                "DISPUTE_OFF_CONTRACT_PO",
                f"{a['bodega']}/{a['sku']}",
                f"Sobreprecio OC {a['orden_compra']}: +{a['overprice_clp']} CLP sobre convenio.",
                a,
            )
        )
    if kardex is not None:
        for m in kardex["lateral_transfer_matches"]:
            draft_specs.append(
                (
                    "LATERAL_FEFO_TRANSFER",
                    m["sku"],
                    (
                        f"Trasladar {m['at_risk_units']} u desde {m['from_site']} a "
                        f"{m['to_site']} antes de vencimiento."
                    ),
                    m,
                )
            )
        for a in kardex["alerts"]:
            if a["alert"] == "EXPIRED_LOT_QUARANTINE":
                draft_specs.append(
                    (
                        "QUARANTINE_EXPIRED_LOT",
                        f"{a['hospital_id']}/{a['bodega']}/{a['sku']}",
                        (
                            f"Cuarentena lote vencido {a['lot_id']}: {a['expired_units']} u "
                            f"(dte={a['days_to_expiry']})."
                        ),
                        a,
                    )
                )
    if consignment is not None:
        draft_specs.extend(_collect_consignment_draft_specs(consignment))

    drafts = _build_indexed_drafts(
        draft_specs,
        org_id=org_id_norm,
        bundle_created_at_utc=bundle_created_at_utc,
    )

    drafts_bundle: dict[str, Any] = {
        "schema": "valar-clinic-safe-staging-bundle/1",
        "mode": "READ_ONLY_DRAFT_NO_AUTOWRITE",
        "drafts_count": len(drafts),
        "drafts": drafts,
    }
    if org_id_norm is not None:
        drafts_bundle["org_id"] = org_id_norm
    assert_no_floats(drafts_bundle)
    assert_no_phi_or_samd(drafts_bundle)
    drafts_bundle["canonical_sha256"] = canonical_sha256(drafts_bundle)

    stream_items: list[dict[str, Any]] = [
        {"kind": "seal", "stream": "valar-clinic/48h-audit", "payload": seal},
        {"kind": "record", "stream": "valar-clinic/48h-audit", "module": "B1_PARETO", "payload": pareto},
        {"kind": "record", "stream": "valar-clinic/48h-audit", "module": "B1B_DISPERSION", "payload": dispersion},
    ]
    if kardex is not None:
        stream_items.append(
            {"kind": "record", "stream": "valar-clinic/48h-audit", "module": "B2_KARDEX", "payload": kardex}
        )
    if consignment is not None:
        stream_items.append(
            {
                "kind": "record",
                "stream": "valar-clinic/48h-audit",
                "module": "B3_OR_CONSIGNMENT",
                "payload": consignment,
            }
        )
    stream_items.append(
        {
            "kind": "record",
            "stream": "valar-clinic/48h-audit",
            "module": "SAFE_STAGING",
            "payload": drafts_bundle,
        }
    )

    chain: list[dict[str, Any]] = []
    prev: dict[str, Any] | None = None
    for item in stream_items:
        ev = seal_event(item, prev, org_id=org_id_norm)
        chain.append(ev)
        prev = ev
    chain_errs = verify_chain(chain)
    if chain_errs:
        raise RuntimeError(f"Clinic audit event chain invalid: {chain_errs}")

    action_rows = _build_action_rows(
        org_id=org_id_norm,
        dispersion=dispersion,
        kardex=kardex,
        consignment=consignment,
    )
    _prepare_sanitized_action_csv(action_rows)

    total_recoverable = (
        Decimal(dispersion["total_off_contract_overprice_clp"])
        + (Decimal(kardex["total_at_risk_exposure_clp"]) if kardex is not None else Decimal("0"))
        + (Decimal(consignment["total_recoverable_or_exposure_clp"]) if consignment is not None else Decimal("0"))
    )

    xlsx_sheets = _build_clinic_xlsx_sheets(
        org_id=org_id_norm,
        erp_profile=erp_profile,
        pareto=pareto,
        dispersion=dispersion,
        kardex=kardex,
        consignment=consignment,
        total_recoverable=total_recoverable,
        drafts_count=len(drafts),
        action_rows=action_rows,
    )
    assert_no_floats(xlsx_sheets)

    lines = [
        "# Informe Ejecutivo Auditoría Clínica 48h (Nivel 0 / Solo Lectura)",
        "",
    ]
    if org_id_norm is not None:
        lines.append(f"**Organización (`org_id`):** `{org_id_norm}`")
    lines += [
        f"**Exposición Total Recuperable / Controlable Detectada:** **`${total_recoverable:,.0f} CLP`** (`|Δ| = 0` · Cero PHI · Borradores con Firma Humana)",
        "",
        "## 1. Concentración de Gasto (Pareto)",
        f"- Gasto CLP válido auditado: `${Decimal(pareto['total_clp_spend']):,.0f} CLP` en `{pareto['clp_valid_rows']}` líneas (`{pareto['unique_skus']}` SKUs).",
        f"- El Top 10% de SKUs concentra **`{pareto['sku_pareto']['top_10pct']}%`** del gasto (`{pareto['sku_pareto']['top_10pct_count']}`).",
    ]
    if pareto.get("unconverted_foreign_currency_rows", 0) > 0:
        lines.append(
            f"- Líneas en moneda extranjera sin tipo de cambio provisto (`unconverted_foreign_currency_rows`): `{pareto['unconverted_foreign_currency_rows']}` (aisladas en `by_currency`)."
        )

    pack_suspect_lines = dispersion["buckets"]["pack_suspect_lines"]
    suspect_overprice = Decimal(dispersion["suspect_pack_overprice_clp"])
    lines += [
        "",
        "## 2. Sobreprecios, Empaques y Dispersión entre Bodegas",
        f"- Sobreprecio fuera de convenio: **`${Decimal(dispersion['total_off_contract_overprice_clp']):,.0f} CLP`** (`{dispersion['buckets']['off_contract_overprice_lines']}` líneas).",
        f"- Sospechas de empaque 2x–6x (`PACK_MISMATCH_SUSPECT`, excluidas del monto recuperable hasta validar unidad): `{pack_suspect_lines}` líneas (referencia separada: `${suspect_overprice:,.0f} CLP`).",
        f"- Alertas vetadas por posible error caja vs. unidad (`PACK_MISMATCH_VETO`): `{dispersion['buckets']['pack_vetoed_lines']}` | SKUs con dispersión entre bodegas: `{len(dispersion['cross_bodega_dispersion_alerts'])}`.",
    ]
    if dispersion["buckets"].get("unconverted_foreign_currency_lines", 0) > 0:
        lines.append(
            f"- Líneas PO en moneda extranjera sin tasa de conversión: `{dispersion['buckets']['unconverted_foreign_currency_lines']}` (reportadas en moneda nativa en `by_currency`)."
        )

    if kardex is not None:
        expired_alerts = [a for a in kardex["alerts"] if a["alert"] == "EXPIRED_LOT_QUARANTINE"]
        vital_alerts = [a for a in kardex["alerts"] if a["alert"] == "STOCKOUT_IMMINENT_VITAL"]
        lines += [
            "",
            "## 3. Farmacia & Bodegas (VEN / FEFO)",
            f"- Exposición por caducidad recuperable: **`${Decimal(kardex['total_at_risk_exposure_clp']):,.0f} CLP`** (`{kardex['total_at_risk_expiry_units']}` u).",
            f"- Lotes vencidos en cuarentena (`EXPIRED_LOT_QUARANTINE`, merma excluida de traslados y del monto recuperable): `{len(expired_alerts)}` lotes (`{kardex['total_expired_units']}` u · `${Decimal(kardex['total_expired_exposure_clp']):,.0f} CLP`).",
            f"- Alertas de quiebre inminente en insumos VITAL (`STOCKOUT_IMMINENT_VITAL`): `{len(vital_alerts)}` | Traslados laterales FEFO propuestos: `{len(kardex['lateral_transfer_matches'])}`.",
        ]
        if "movements_source" in kardex:
            mov_applied = kardex.get("movements_applied_skus", 0)
            explicit_skus = kardex.get("kardex_explicit_demand_skus", 0)
            if mov_applied > 0:
                lines.append(
                    f"- Demanda derivada desde movimientos (`{kardex['movements_source']}`, ventana `{kardex['movements_window_days']}` días) en `{mov_applied}` SKU-bodega (demanda explícita en Kardex: `{explicit_skus}`)."
                )
            else:
                lines.append(
                    f"- Movimientos provistos como respaldo (`{kardex['movements_source']}`, ventana `{kardex['movements_window_days']}` días) pero no requeridos: todos los `{explicit_skus}` SKU-bodega incluyeron `daily_demand` explícito en el Kardex."
                )

    if consignment is not None:
        lines += [
            "",
            f"## 4. Pabellón & Consignaciones ({consignment['mode']})",
            f"- Fuga por consumo en pabellón no cargado a cuenta: **`${Decimal(consignment['unbilled_or_capture_leakage_clp']):,.0f} CLP`**.",
            f"- Sobreprecio en factura consignación: **`${Decimal(consignment['vendor_overcharge_clp']):,.0f} CLP`** | Cobro proveedor sin uso registrado (`PHANTOM`): **`${Decimal(consignment['phantom_vendor_billed_clp']):,.0f} CLP`**.",
            f"- Facturado sin referencia de precio convenio (`MISSING_CONTRACT_PRICE`): `${Decimal(consignment['no_contract_ref_invoiced_clp']):,.0f} CLP`.",
            f"- Brechas de registro cuenta > uso pabellón (`UNLOGGED_BILL_OR_GAP`, control operativo excluido del monto recuperable): `{consignment['unlogged_bill_or_gap_count']}` casos.",
        ]
        if consignment.get("unconverted_foreign_currency_rows", 0) > 0:
            lines.append(
                f"- Filas de consignación en moneda extranjera sin tasa de conversión: `{consignment['unconverted_foreign_currency_rows']}`."
            )

    quarantine_summary_entries: list[tuple[str, int, Mapping[str, int]]] = [
        ("B1_PARETO", int(pareto["quarantined_rows"]), pareto.get("quarantine_reasons", {})),
        (
            "B1B_DISPERSION",
            int(dispersion["quarantined_rows"]),
            dispersion.get("quarantine_reasons", {}),
        ),
        (
            "B1B_AGREED_PRICES",
            int(dispersion["agreed_prices_quarantined_rows"]),
            dispersion.get("agreed_prices_quarantine_reasons", {}),
        ),
    ]
    if consignment is not None:
        quarantine_summary_entries.append(
            (
                "B3_OR_CONSIGNMENT",
                int(consignment["quarantined_rows"]),
                consignment.get("quarantine_reasons", {}),
            )
        )
        agreed_acc = consignment.get("agreed_prices_accounting")
        if isinstance(agreed_acc, Mapping):
            quarantine_summary_entries.append(
                (
                    "B3_AGREED_PRICES",
                    int(agreed_acc["quarantined_rows"]),
                    agreed_acc.get("quarantine_reasons", {}),
                )
            )

    lines += [
        "",
        "## 5. Acciones Safe-Staging, Cuarentena y Plan de Recuperación",
        f"- `{len(drafts)}` borradores auditables (`TTL 900s`, `READ_ONLY_DRAFT_NO_AUTOWRITE`) sellados como registro `SAFE_STAGING` en cadena `event-envelope/1` (`{len(chain)}` sobres válidos).",
        f"- Plan de acciones priorizadas emitido en `acciones_recuperacion_clinica.csv` (`{len(action_rows)}` hallazgos) y cuaderno ejecutivo multi-hoja `informe_ejecutivo_clinica_48h.xlsx` (`{len(CLINIC_XLSX_SHEETS)}` hojas).",
        *_format_quarantine_md_lines(
            quarantine_summary_entries,
            workbook_filename="informe_ejecutivo_clinica_48h.xlsx",
        ),
    ]
    md_text = "\n".join(lines) + "\n"
    assert_no_phi_or_samd(md_text)

    # All input processing & in-memory validations finished; write XLSX first (atomic, validates in memory before mkdir).
    xlsx_meta = write_xlsx_safe(out_dir / "informe_ejecutivo_clinica_48h.xlsx", xlsx_sheets)

    report: dict[str, Any] = {
        "schema": "valar-clinic-48h-audit/1",
        "generated_at_utc": bundle_created_at_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "erp_profile_requested": erp_profile,
        "input_seal": seal,
        "pareto": pareto,
        "price_dispersion": dispersion,
        "kardex_fefo": kardex,
        "or_consignment": consignment,
        "total_recoverable_exposure_clp": str(total_recoverable),
        "safe_staging_drafts_count": len(drafts),
        "safe_staging_bundle_sha256": drafts_bundle["canonical_sha256"],
        "action_items_count": len(action_rows),
        "workbook_artifact": xlsx_meta,
        "event_chain": {"events_count": len(chain), "valid": True, "errors_count": 0},
    }
    if org_id_norm is not None:
        report["org_id"] = org_id_norm
    assert_no_floats(report)
    assert_no_phi_or_samd(report)
    report["canonical_sha256"] = canonical_sha256(report)

    out_dir.mkdir(parents=True, exist_ok=True)
    write_jsonl(out_dir / "clinic_audit_events.jsonl", chain)
    (out_dir / "clinic_safe_staging_drafts.json").write_text(
        json.dumps(drafts_bundle, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (out_dir / "clinic_audit_report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (out_dir / "informe_ejecutivo_clinica_48h.md").write_text(md_text, encoding="utf-8")
    _write_action_csv(out_dir / "acciones_recuperacion_clinica.csv", action_rows)
    return report


def run_consignment_audit(
    *,
    consignment_csv: Path | None = None,
    or_usage_csv: Path | None = None,
    account_charges_csv: Path | None = None,
    vendor_invoices_csv: Path | None = None,
    agreed_prices_csv: Path | None = None,
    fx_rates: Mapping[str, Decimal] | None = None,
    org_id: str | None = None,
    erp_profile: str = "auto",
    out_dir: Path,
) -> dict[str, Any]:
    """Run standalone deterministic OR consignment audit (1-way consolidated or 3-way separate tables)."""
    _validate_erp_profile(erp_profile)
    mode = _validate_consignment_inputs(
        consignment_csv=consignment_csv,
        or_usage_csv=or_usage_csv,
        account_charges_csv=account_charges_csv,
        vendor_invoices_csv=vendor_invoices_csv,
        require_one_mode=True,
    )
    org_id_norm = _normalize_org_id(org_id)

    input_paths = [
        p
        for p in (
            consignment_csv,
            or_usage_csv,
            account_charges_csv,
            vendor_invoices_csv,
            agreed_prices_csv,
        )
        if p is not None
    ]
    seal = seal_inputs(input_paths)

    if mode == "1way" and consignment_csv is not None:
        consignment = audit_or_consignment(
            consignment_csv,
            fx_rates=fx_rates,
            erp_profile=erp_profile,
        )
    else:
        assert or_usage_csv is not None
        assert account_charges_csv is not None
        assert vendor_invoices_csv is not None
        consignment = audit_or_consignment_3way(
            or_usage_csv,
            account_charges_csv,
            vendor_invoices_csv,
            agreed_prices_file=agreed_prices_csv,
            fx_rates=fx_rates,
            erp_profile=erp_profile,
        )

    bundle_created_at_utc = datetime.now(timezone.utc).replace(microsecond=0)
    drafts = _build_indexed_drafts(
        _collect_consignment_draft_specs(consignment),
        org_id=org_id_norm,
        bundle_created_at_utc=bundle_created_at_utc,
    )
    drafts_bundle: dict[str, Any] = {
        "schema": "valar-consignment-safe-staging-bundle/1",
        "mode": "READ_ONLY_DRAFT_NO_AUTOWRITE",
        "drafts_count": len(drafts),
        "drafts": drafts,
    }
    if org_id_norm is not None:
        drafts_bundle["org_id"] = org_id_norm
    assert_no_floats(drafts_bundle)
    assert_no_phi_or_samd(drafts_bundle)
    drafts_bundle["canonical_sha256"] = canonical_sha256(drafts_bundle)

    stream_items: list[dict[str, Any]] = [
        {"kind": "seal", "stream": "valar-clinic/consignment-audit", "payload": seal},
        {
            "kind": "record",
            "stream": "valar-clinic/consignment-audit",
            "module": "B3_OR_CONSIGNMENT",
            "payload": consignment,
        },
        {
            "kind": "record",
            "stream": "valar-clinic/consignment-audit",
            "module": "SAFE_STAGING",
            "payload": drafts_bundle,
        },
    ]

    chain: list[dict[str, Any]] = []
    prev: dict[str, Any] | None = None
    for item in stream_items:
        ev = seal_event(item, prev, org_id=org_id_norm)
        chain.append(ev)
        prev = ev
    chain_errs = verify_chain(chain)
    if chain_errs:
        raise RuntimeError(f"Consignment audit event chain invalid: {chain_errs}")

    action_rows = _build_action_rows(org_id=org_id_norm, consignment=consignment)
    _prepare_sanitized_action_csv(action_rows)
    total_recoverable = Decimal(consignment["total_recoverable_or_exposure_clp"])

    xlsx_sheets = _build_consignment_xlsx_sheets(
        org_id=org_id_norm,
        erp_profile=erp_profile,
        consignment=consignment,
        total_recoverable=total_recoverable,
        drafts_count=len(drafts),
        action_rows=action_rows,
    )
    assert_no_floats(xlsx_sheets)

    lines = [
        "# Informe Ejecutivo Auditoría de Consignación de Pabellón (Nivel 0 / Solo Lectura)",
        "",
    ]
    if org_id_norm is not None:
        lines.append(f"**Organización (`org_id`):** `{org_id_norm}`")
    lines += [
        f"**Modalidad:** `{consignment['mode']}` | **Exposición Recuperable Detectada:** **`${total_recoverable:,.0f} CLP`** (`|Δ| = 0` · Cero PHI)",
        "",
        "## 1. Conciliación Financiera de Pabellón",
        f"- Total facturado por proveedores (CLP): `${Decimal(consignment['total_vendor_invoiced_clp']):,.0f} CLP` | Valor autorizado según convenio: `${Decimal(consignment['authorized_contract_value_clp']):,.0f} CLP`.",
        f"- Fuga por consumo en pabellón no cargado a cuenta (`UNBILLED_OR_CONSUMPTION`): **`${Decimal(consignment['unbilled_or_capture_leakage_clp']):,.0f} CLP`**.",
        f"- Sobreprecio en factura de consignación (`CONSIGNMENT_INVOICE_OVERCHARGE`): **`${Decimal(consignment['vendor_overcharge_clp']):,.0f} CLP`**.",
        f"- Cobro proveedor sin uso registrado (`PHANTOM_VENDOR_INVOICE`): **`${Decimal(consignment['phantom_vendor_billed_clp']):,.0f} CLP`**.",
        f"- Facturado sin precio convenio de referencia (`MISSING_CONTRACT_PRICE`): `${Decimal(consignment['no_contract_ref_invoiced_clp']):,.0f} CLP`.",
        "",
        "## 2. Control Operativo Separado",
        f"- Brechas cuenta > uso registrado (`UNLOGGED_BILL_OR_GAP`, excluido del monto recuperable): `{consignment['unlogged_bill_or_gap_count']}` casos.",
    ]
    if consignment.get("unconverted_foreign_currency_rows", 0) > 0:
        lines.append(
            f"- Filas en moneda extranjera sin tasa de conversión: `{consignment['unconverted_foreign_currency_rows']}` (aisladas en `by_currency`)."
        )

    quarantine_summary_entries: list[tuple[str, int, Mapping[str, int]]] = [
        (
            "B3_OR_CONSIGNMENT",
            int(consignment["quarantined_rows"]),
            consignment.get("quarantine_reasons", {}),
        )
    ]
    agreed_acc = consignment.get("agreed_prices_accounting")
    if isinstance(agreed_acc, Mapping):
        quarantine_summary_entries.append(
            (
                "B3_AGREED_PRICES",
                int(agreed_acc["quarantined_rows"]),
                agreed_acc.get("quarantine_reasons", {}),
            )
        )

    lines += [
        "",
        "## 3. Acciones Safe-Staging, Cuarentena y Plan de Recuperación",
        f"- `{len(drafts)}` borradores auditables (`TTL 900s`, `READ_ONLY_DRAFT_NO_AUTOWRITE`) sellados como registro `SAFE_STAGING` en `consignment_audit_events.jsonl` (`{len(chain)}` sobres válidos).",
        f"- Plan de acciones priorizadas emitido en `acciones_recuperacion_clinica.csv` (`{len(action_rows)}` hallazgos) y cuaderno ejecutivo multi-hoja `informe_ejecutivo_consignacion.xlsx` (`{len(CONSIGNMENT_XLSX_SHEETS)}` hojas).",
        *_format_quarantine_md_lines(
            quarantine_summary_entries,
            workbook_filename="informe_ejecutivo_consignacion.xlsx",
        ),
    ]
    md_text = "\n".join(lines) + "\n"
    assert_no_phi_or_samd(md_text)

    # Write XLSX first once all in-memory validations pass (creates out_dir only after full validation).
    xlsx_meta = write_xlsx_safe(out_dir / "informe_ejecutivo_consignacion.xlsx", xlsx_sheets)

    report: dict[str, Any] = {
        "schema": "valar-consignment-audit/1",
        "mode": consignment["mode"],
        "generated_at_utc": bundle_created_at_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "erp_profile_requested": erp_profile,
        "input_seal": seal,
        "or_consignment": consignment,
        "total_recoverable_exposure_clp": str(total_recoverable),
        "safe_staging_drafts_count": len(drafts),
        "safe_staging_bundle_sha256": drafts_bundle["canonical_sha256"],
        "action_items_count": len(action_rows),
        "workbook_artifact": xlsx_meta,
        "event_chain": {"events_count": len(chain), "valid": True, "errors_count": 0},
    }
    if org_id_norm is not None:
        report["org_id"] = org_id_norm
    assert_no_floats(report)
    assert_no_phi_or_samd(report)
    report["canonical_sha256"] = canonical_sha256(report)

    out_dir.mkdir(parents=True, exist_ok=True)
    write_jsonl(out_dir / "consignment_audit_events.jsonl", chain)
    (out_dir / "consignment_safe_staging_drafts.json").write_text(
        json.dumps(drafts_bundle, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (out_dir / "consignment_audit_report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (out_dir / "informe_ejecutivo_consignacion.md").write_text(md_text, encoding="utf-8")
    _write_action_csv(out_dir / "acciones_recuperacion_clinica.csv", action_rows)
    return report
