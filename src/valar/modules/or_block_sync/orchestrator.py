"""End-to-End Orchestrator for Module A3: Offline OR Block Productivity & Sync Audit.

Produces 6 deterministic, zero-PHI, zero-float artifacts:
1. ``or_block_audit_report.json``
2. ``or_block_audit_events.jsonl`` (hash-chained ``event-envelope/1`` + ``SAFE_STAGING``)
3. ``or_block_safe_staging_drafts.json`` (compatible with ``valar signoff``)
4. ``acciones_productividad_pabellon.csv`` (semicolon UTF-8-SIG, formula-neutralized)
5. ``informe_ejecutivo_pabellon_bloques.md`` (Spanish executive report, zero forbidden lexicon)
6. ``informe_ejecutivo_pabellon_bloques.xlsx`` (7-sheet workbook via ``write_xlsx_safe``)
"""

from __future__ import annotations

import csv
import json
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
    quantize_2,
    sanitize_spreadsheet_cell,
    seal_event,
    seal_inputs,
    verify_chain,
    write_jsonl,
    write_xlsx_safe,
)

from .block_audit import audit_or_blocks, validate_audit_parameters

OR_BLOCK_ACTION_CSV_HEADERS: tuple[str, ...] = (
    "org_id",
    "tipo_hallazgo",
    "prioridad",
    "ambito",
    "identificador",
    "minutos_impacto",
    "costo_estimado_clp",
    "accion_sugerida",
    "responsable_sugerido",
    "estado",
)

OR_BLOCK_XLSX_SHEETS: tuple[str, ...] = (
    "Resumen",
    "Bloques_Dia",
    "Suspensiones",
    "Recambios_y_Atrasos",
    "Buffers_DBR",
    "Acciones_Productividad",
    "Cuarentena",
)

_PRIORITY_RANK: dict[str, int] = {
    "P1_CRITICA": 1,
    "P2_ALTA": 2,
    "P3_REVISION": 3,
}


def _normalize_org_id(org_id: str | None) -> str | None:
    if org_id is None:
        return None
    if not isinstance(org_id, str):
        raise ValueError("org_id must be a non-empty string")
    assert_no_phi_or_samd({"org_id": org_id})
    cleaned = org_id.strip()
    if not cleaned:
        raise ValueError("org_id must be a non-empty string")
    return cleaned


def _collect_draft_specs(
    audit: Mapping[str, Any],
) -> list[tuple[str, str, str, Mapping[str, Any]]]:
    specs: list[tuple[str, str, str, Mapping[str, Any]]] = []
    for alert in audit["alerts"]:
        atype = str(alert["alert"])
        scope = f"{alert['fecha']}/{alert['pabellon']}/{alert['bloque_id']}"
        if atype == "SUSPENSION_CEYE_ESTERILIZACION":
            specs.append(
                (
                    "RESOLVE_CEYE_SUSPENSION",
                    scope,
                    (
                        f"Suspension por CEYE/esterilizacion en caso {alert['case_id_anon']} "
                        f"({alert['unrecovered_min']} min netos perdidos en bloque)."
                    ),
                    alert,
                )
            )
        elif atype == "SUSPENSION_INSUMO_CAJA_CONSIGNACION":
            specs.append(
                (
                    "RESOLVE_CONSIGNMENT_SUSPENSION",
                    scope,
                    (
                        f"Suspension por insumo/caja de consignacion en caso {alert['case_id_anon']} "
                        f"({alert['unrecovered_min']} min netos perdidos en bloque)."
                    ),
                    alert,
                )
            )
        elif atype == "FCOTS_LATE_START":
            specs.append(
                (
                    "MITIGATE_FCOTS_DELAY",
                    scope,
                    (
                        f"Atraso de inicio primer caso (FCOTS) de {alert['fcots_raw_delay_min']} min "
                        f"sobre tolerancia de {alert['fcots_tolerance_min']} min."
                    ),
                    alert,
                )
            )
        elif atype == "TURNOVER_DELAY":
            specs.append(
                (
                    "MITIGATE_TURNOVER_DELAY",
                    scope,
                    (
                        f"Recambio #{alert['gap_index']} de {alert['net_turnover_min']} min "
                        f"supera umbral de alerta ({alert['turnover_alert_min']} min)."
                    ),
                    alert,
                )
            )
        elif atype == "EMPTY_ASSIGNED_BLOCK":
            specs.append(
                (
                    "REALLOCATE_EMPTY_OR_BLOCK",
                    scope,
                    (
                        f"Bloque asignado sin cirugias ejecutadas ni suspensiones "
                        f"({alert['assigned_minutes']} min de tiempo muerto)."
                    ),
                    alert,
                )
            )
        elif atype == "BLOCK_OVERTIME":
            specs.append(
                (
                    "REVIEW_BLOCK_OVERTIME",
                    scope,
                    (
                        f"Sobretiempo de {alert['overtime_total_min']} min "
                        f"({alert['overtime_occupied_min']} min ocupados fuera de bloque)."
                    ),
                    alert,
                )
            )
        elif atype == "OVERLAPPING_EXECUTED_CASES":
            specs.append(
                (
                    "INVESTIGATE_OVERLAPPING_CASES",
                    scope,
                    (
                        f"Solapamiento horario de {alert['overlap_minutes']} min entre "
                        "casos ejecutados en el mismo pabellon."
                    ),
                    alert,
                )
            )
        elif atype == "DBR_CEYE_BUFFER_BREACH":
            specs.append(
                (
                    "ESCALATE_DBR_CEYE_BUFFER",
                    scope,
                    (
                        f"Quiebre buffer CEYE T-180 en caso {alert['case_id_anon']}: "
                        f"antelacion real {alert['actual_lead_min']} min (deficit {alert['deficit_min']} min)."
                    ),
                    alert,
                )
            )
        elif atype == "DBR_CONSIGNMENT_BUFFER_BREACH":
            specs.append(
                (
                    "ESCALATE_DBR_CONSIGNMENT_BUFFER",
                    scope,
                    (
                        f"Quiebre buffer consignacion T-120 en caso {alert['case_id_anon']}: "
                        f"antelacion real {alert['actual_lead_min']} min (deficit {alert['deficit_min']} min)."
                    ),
                    alert,
                )
            )
    return specs


def _build_indexed_drafts(
    draft_specs: Sequence[tuple[str, str, str, Mapping[str, Any]]],
    *,
    org_id: str | None,
    bundle_created_at_utc: datetime,
) -> list[dict[str, Any]]:
    """Build deterministic DRF-001-<sha8> drafts sharing one bundle_created_at_utc."""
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


def _estimate_clp(minutes_str: str, rate_per_hr: Decimal | None) -> str:
    if rate_per_hr is None:
        return "0"
    val = Decimal(minutes_str) * rate_per_hr / Decimal("60")
    return quantize_2(val)


def _build_action_rows(
    *,
    org_id: str | None,
    audit: Mapping[str, Any],
    idle_cost_clp_hr: Decimal | None,
    overtime_cost_clp_hr: Decimal | None,
) -> list[dict[str, str]]:
    org_cell = org_id if org_id is not None else ""
    rows: list[dict[str, str]] = []

    def _add(
        *,
        tipo_hallazgo: str,
        prioridad: str,
        ambito: str,
        identificador: str,
        minutos_impacto: str,
        costo_estimado_clp: str,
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
                "minutos_impacto": minutos_impacto,
                "costo_estimado_clp": costo_estimado_clp,
                "accion_sugerida": accion_sugerida,
                "responsable_sugerido": responsable_sugerido,
                "estado": estado,
            }
        )

    for a in audit["alerts"]:
        atype = str(a["alert"])
        scope = f"{a['fecha']}/{a['pabellon']}/{a['bloque_id']}"
        impact = str(a.get("impact_minutes", "0"))

        if atype == "SUSPENSION_CEYE_ESTERILIZACION":
            _add(
                tipo_hallazgo=atype,
                prioridad="P1_CRITICA",
                ambito=scope,
                identificador=str(a["case_id_anon"]),
                minutos_impacto=impact,
                costo_estimado_clp=_estimate_clp(impact, idle_cost_clp_hr),
                accion_sugerida=(
                    f"Auditar liberacion CEYE y asegurar ciclo de esterilizacion T-180 "
                    f"para caso {a['case_id_anon']} ({a['unrecovered_min']} min perdidos)."
                ),
                responsable_sugerido="Jefatura CEYE / Pabellon",
            )
        elif atype == "SUSPENSION_INSUMO_CAJA_CONSIGNACION":
            _add(
                tipo_hallazgo=atype,
                prioridad="P1_CRITICA",
                ambito=scope,
                identificador=str(a["case_id_anon"]),
                minutos_impacto=impact,
                costo_estimado_clp=_estimate_clp(impact, idle_cost_clp_hr),
                accion_sugerida=(
                    f"Exigir verificacion T-120 de caja/insumo de consignacion para caso "
                    f"{a['case_id_anon']} ({a['unrecovered_min']} min perdidos)."
                ),
                responsable_sugerido="Abastecimiento / Consignaciones",
            )
        elif atype == "SUSPENSION_OTRA_OPERATIVA":
            _add(
                tipo_hallazgo=atype,
                prioridad="P2_ALTA",
                ambito=scope,
                identificador=str(a["case_id_anon"]),
                minutos_impacto=impact,
                costo_estimado_clp=_estimate_clp(impact, idle_cost_clp_hr),
                accion_sugerida=(
                    f"Revisar causa operativa y regla de relleno de tabla para caso "
                    f"{a['case_id_anon']} ({a['unrecovered_min']} min perdidos)."
                ),
                responsable_sugerido="Coordinacion Pabellon",
            )
        elif atype == "EMPTY_ASSIGNED_BLOCK":
            _add(
                tipo_hallazgo=atype,
                prioridad="P1_CRITICA",
                ambito=scope,
                identificador=str(a["bloque_id"]),
                minutos_impacto=impact,
                costo_estimado_clp=_estimate_clp(impact, idle_cost_clp_hr),
                accion_sugerida=(
                    f"Liberar o reasignar bloque ocioso {a['bloque_id']} con 72h de antelacion "
                    f"({a['assigned_minutes']} min sin uso)."
                ),
                responsable_sugerido="Direccion Medica / Coordinacion Pabellon",
            )
        elif atype == "FCOTS_LATE_START":
            _add(
                tipo_hallazgo=atype,
                prioridad="P2_ALTA",
                ambito=scope,
                identificador=str(a["bloque_id"]),
                minutos_impacto=impact,
                costo_estimado_clp=_estimate_clp(impact, idle_cost_clp_hr),
                accion_sugerida=(
                    f"Corregir secuencia de ingreso primer caso en {a['pabellon']} "
                    f"(atraso bruto {a['fcots_raw_delay_min']} min, neto no suspendido "
                    f"{a['atraso_primer_caso_min']} min vs tolerancia {a['fcots_tolerance_min']} min)."
                ),
                responsable_sugerido="Enfermeria Pabellon / Anestesia",
            )
        elif atype == "TURNOVER_DELAY":
            _add(
                tipo_hallazgo=atype,
                prioridad="P2_ALTA",
                ambito=scope,
                identificador=f"{a['bloque_id']}_GAP_{a['gap_index']}",
                minutos_impacto=impact,
                costo_estimado_clp=_estimate_clp(impact, idle_cost_clp_hr),
                accion_sugerida=(
                    f"Estandarizar cuadrilla paralela de aseo y armado en recambio #{a['gap_index']} "
                    f"({a['net_turnover_min']} min netos vs alerta {a['turnover_alert_min']} min)."
                ),
                responsable_sugerido="Enfermeria Pabellon / Aseo Clinico",
            )
        elif atype == "BLOCK_OVERTIME":
            _add(
                tipo_hallazgo=atype,
                prioridad="P2_ALTA",
                ambito=scope,
                identificador=str(a["bloque_id"]),
                minutos_impacto=impact,
                costo_estimado_clp=_estimate_clp(impact, overtime_cost_clp_hr),
                accion_sugerida=(
                    f"Ajustar programacion de duracion y corte de bloque {a['bloque_id']} "
                    f"({a['overtime_total_min']} min de sobretiempo)."
                ),
                responsable_sugerido="Coordinacion Pabellon / Control Gestion",
            )
        elif atype == "OVERLAPPING_EXECUTED_CASES":
            _add(
                tipo_hallazgo=atype,
                prioridad="P2_ALTA",
                ambito=scope,
                identificador=str(a["bloque_id"]),
                minutos_impacto=impact,
                costo_estimado_clp="0",
                accion_sugerida=(
                    f"Auditar marcas de ingreso/egreso solapadas ({a['overlap_minutes']} min) "
                    f"en {a['pabellon']} bloque {a['bloque_id']}."
                ),
                responsable_sugerido="Control Gestion / TI Pabellon",
            )
        elif atype == "DBR_CEYE_BUFFER_BREACH":
            _add(
                tipo_hallazgo=atype,
                prioridad="P2_ALTA",
                ambito=scope,
                identificador=str(a["case_id_anon"]),
                minutos_impacto=impact,
                costo_estimado_clp="0",
                accion_sugerida=(
                    f"Adelantar despacho de cajas esteriles CEYE para cumplir meta T-180 "
                    f"(caso {a['case_id_anon']}: {a['actual_lead_min']} min)."
                ),
                responsable_sugerido="Jefatura CEYE",
            )
        elif atype == "DBR_CONSIGNMENT_BUFFER_BREACH":
            _add(
                tipo_hallazgo=atype,
                prioridad="P2_ALTA",
                ambito=scope,
                identificador=str(a["case_id_anon"]),
                minutos_impacto=impact,
                costo_estimado_clp="0",
                accion_sugerida=(
                    f"Adelantar recepcion y check de consignacion para cumplir meta T-120 "
                    f"(caso {a['case_id_anon']}: {a['actual_lead_min']} min)."
                ),
                responsable_sugerido="Abastecimiento / Consignaciones",
            )

    for st in audit["integrity"]["stale_node_alerts"]:
        _add(
            tipo_hallazgo="STALE_NODE",
            prioridad="P3_REVISION",
            ambito=f"{st['period']}/{st['node_id']}",
            identificador=str(st["node_id"]),
            minutos_impacto="0",
            costo_estimado_clp="0",
            accion_sugerida=(
                f"Confirmar si pabellon {st['node_id']} estuvo cerrado o faltaron registros "
                f"en fecha {st['period']}."
            ),
            responsable_sugerido="Control Gestion / Pabellon",
        )

    for drop in audit["integrity"]["capacity_drop_alerts"]:
        _add(
            tipo_hallazgo="ANOMALY_DROP",
            prioridad="P3_REVISION",
            ambito=f"{drop['period']}/{drop['node_id']}",
            identificador=str(drop["node_id"]),
            minutos_impacto="0",
            costo_estimado_clp="0",
            accion_sugerida=(
                f"Verificar caida de {drop['drop_pct']}% en minutos asignados de {drop['node_id']} "
                f"({drop['prev_baseline']} -> {drop['curr_baseline']} min)."
            ),
            responsable_sugerido="Coordinacion Pabellon / Control Gestion",
        )

    rows.sort(
        key=lambda r: (
            _PRIORITY_RANK.get(r["prioridad"], 99),
            -Decimal(r["minutos_impacto"]),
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
    safe_headers = [sanitize_spreadsheet_cell(col) for col in OR_BLOCK_ACTION_CSV_HEADERS]
    safe_rows = [
        [sanitize_spreadsheet_cell(row[col]) for col in OR_BLOCK_ACTION_CSV_HEADERS]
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


def _build_xlsx_sheets(
    *,
    org_id: str | None,
    erp_profile: str,
    audit: Mapping[str, Any],
    drafts_count: int,
    action_rows: Sequence[Mapping[str, str]],
) -> dict[str, tuple[Sequence[str], Sequence[Sequence[Any]]]]:
    sm = audit["summary_minutes"]
    kpis = audit["kpis"]
    fin = audit["financial_valuation"]
    cons = audit["conservation"]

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
            "erp_profile_resuelto",
            str(audit["erp_profile_resolved"]),
            "texto",
            "Perfil ERP resuelto para or_blocks",
        ],
        [
            "GENERAL",
            "bloques_auditados",
            int(audit["blocks_audited"]),
            "bloques",
            "Total bloques-dia auditados",
        ],
        [
            "GENERAL",
            "casos_realizados",
            int(audit["total_executed_cases"]),
            "casos",
            "Cirugias ejecutadas validas",
        ],
        [
            "GENERAL",
            "casos_suspendidos",
            int(audit["total_suspended_cases"]),
            "casos",
            "Cirugias suspendidas validas",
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
            "Hallazgos priorizados de productividad",
        ],
        [
            "CONSERVACION",
            "minutos_asignados",
            Decimal(str(sm["minutos_asignados"])),
            "min",
            "Capacidad total asignada de bloque (I1)",
        ],
        [
            "CONSERVACION",
            "tiempo_ocupado_en_bloque_min",
            Decimal(str(sm["tiempo_ocupado_en_bloque_min"])),
            "min",
            "Tiempo quirurgico dentro de ventana de bloque",
        ],
        [
            "CONSERVACION",
            "atraso_primer_caso_min",
            Decimal(str(sm["atraso_primer_caso_min"])),
            "min",
            "Atraso neto primer caso dentro de bloque",
        ],
        [
            "CONSERVACION",
            "recambio_en_bloque_min",
            Decimal(str(sm["recambio_en_bloque_min"])),
            "min",
            "Tiempo de recambio entre casos en bloque",
        ],
        [
            "CONSERVACION",
            "tiempo_muerto_min",
            Decimal(str(sm["tiempo_muerto_min"])),
            "min",
            "Tiempo muerto sin ocupacion ni suspension",
        ],
        [
            "CONSERVACION",
            "minutos_suspendidos_ceye_min",
            Decimal(str(sm["minutos_suspendidos_ceye_min"])),
            "min",
            "Minutos netos perdidos por CEYE / esterilizacion",
        ],
        [
            "CONSERVACION",
            "minutos_suspendidos_insumo_caja_min",
            Decimal(str(sm["minutos_suspendidos_insumo_caja_min"])),
            "min",
            "Minutos netos perdidos por insumo / caja consignacion",
        ],
        [
            "CONSERVACION",
            "minutos_suspendidos_otra_min",
            Decimal(str(sm["minutos_suspendidos_otra_min"])),
            "min",
            "Minutos netos perdidos por otra causa operativa",
        ],
        [
            "CONSERVACION",
            "minutos_suspendidos_recuperados_min",
            Decimal(str(sm["minutos_suspendidos_recuperados_min"])),
            "min",
            "Minutos de ranura suspendida recuperados (I4)",
        ],
        [
            "CONSERVACION",
            "minutos_anticipado_total",
            Decimal(str(sm["minutos_anticipado_total"])),
            "min",
            "Extension pre-bloque total (I2)",
        ],
        [
            "CONSERVACION",
            "sobretiempo_total_min",
            Decimal(str(sm["sobretiempo_total_min"])),
            "min",
            "Sobretiempo post-bloque total (I2)",
        ],
        [
            "CONSERVACION",
            "solapamiento_raw_min",
            Decimal(str(sm["solapamiento_raw_min"])),
            "min",
            "Solapamiento crudo entre casos ejecutados (I3)",
        ],
        [
            "CONSERVACION",
            "identidades_I1_a_I5_conservadas",
            bool(cons["conserved"]),
            "bool",
            "Verificacion fail-closed |delta| == 0",
        ],
        [
            "INDICADORES",
            "utilizacion_en_bloque_pct",
            Decimal(str(kpis["utilizacion_en_bloque_pct"])),
            "%",
            "Porcentaje ocupado dentro de ventana asignada",
        ],
        [
            "INDICADORES",
            "utilizacion_total_pct",
            Decimal(str(kpis["utilizacion_total_pct"])),
            "%",
            "Porcentaje ocupado total respecto a minutos asignados",
        ],
        [
            "INDICADORES",
            "fcots_rate_pct",
            _opt_decimal(kpis, "fcots_rate_pct"),
            "%",
            f"Inicio a tiempo ({kpis['fcots_on_time_blocks']}/{kpis['fcots_evaluated_blocks']} bloques)",
        ],
        [
            "INDICADORES",
            "turnover_delays_count",
            int(kpis["turnover_delays_count"]),
            "recambios",
            "Recambios sobre umbral de alerta",
        ],
        [
            "INDICADORES",
            "dbr_ceye_breaches",
            int(kpis["dbr_ceye_breaches"]),
            "casos",
            f"Quiebres CEYE T-180 sobre {kpis['dbr_ceye_checked']} evaluados",
        ],
        [
            "INDICADORES",
            "dbr_consignment_breaches",
            int(kpis["dbr_consignment_breaches"]),
            "casos",
            f"Quiebres consignacion T-120 sobre {kpis['dbr_consignment_checked']} evaluados",
        ],
        [
            "CALIDAD_DATOS",
            "quarantined_rows",
            int(audit["quarantined_rows"]),
            "filas",
            "Filas cuarentenadas en or_blocks (I5)",
        ],
        [
            "CALIDAD_DATOS",
            "subminute_normalized_timestamps",
            int(audit["subminute_normalized_timestamps"]),
            "marcas",
            "Timestamps con segundos normalizados ROUND_HALF_UP",
        ],
        [
            "CALIDAD_DATOS",
            "invalid_buffer_timestamps_count",
            int(audit["invalid_buffer_timestamps_count"]),
            "marcas",
            "Celdas de buffer DBR invalidas omitidas sin botar cirugias",
        ],
    ]
    resumen_rows.append(
        [
            "VALORIZACION",
            "valuation_basis",
            str(fin["valuation_basis"]),
            "modo",
            "Modo de valorizacion (MINUTES_ONLY o PARAMETRIC_USER_SUPPLIED_RATE)",
        ]
    )
    if fin["idle_opportunity_cost_clp"] is not None:
        resumen_rows.append(
            [
                "VALORIZACION",
                "idle_opportunity_cost_clp",
                Decimal(str(fin["idle_opportunity_cost_clp"])),
                "CLP",
                f"Costo tiempo no productivo en bloque ({fin['valuation_basis']}, tarifa {fin['idle_cost_clp_hr']} CLP/hr)",
            ]
        )
    if fin["overtime_cost_clp"] is not None:
        resumen_rows.append(
            [
                "VALORIZACION",
                "overtime_cost_clp",
                Decimal(str(fin["overtime_cost_clp"])),
                "CLP",
                f"Costo sobretiempo total ({fin['valuation_basis']}, tarifa {fin['overtime_cost_clp_hr']} CLP/hr)",
            ]
        )

    bloques_headers = (
        "fecha",
        "pabellon",
        "bloque_id",
        "especialidad",
        "hora_inicio_bloque",
        "hora_fin_bloque",
        "casos_realizados",
        "casos_suspendidos",
        "minutos_asignados",
        "tiempo_ocupado_en_bloque_min",
        "atraso_primer_caso_min",
        "fcots_raw_delay_min",
        "recambio_en_bloque_min",
        "tiempo_muerto_min",
        "minutos_suspendidos_ceye_min",
        "minutos_suspendidos_insumo_caja_min",
        "minutos_suspendidos_otra_min",
        "minutos_suspendidos_recuperados_min",
        "minutos_anticipado_total",
        "sobretiempo_total_min",
        "solapamiento_raw_min",
        "utilizacion_en_bloque_pct",
    )
    bloques_rows = [
        [
            str(b["fecha"]),
            str(b["pabellon"]),
            str(b["bloque_id"]),
            str(b["especialidad"]),
            str(b["hora_inicio_bloque"]),
            str(b["hora_fin_bloque"]),
            int(b["casos_realizados"]),
            int(b["casos_suspendidos"]),
            Decimal(str(b["minutos_asignados"])),
            Decimal(str(b["tiempo_ocupado_en_bloque_min"])),
            Decimal(str(b["atraso_primer_caso_min"])),
            _opt_decimal(b, "fcots_raw_delay_min"),
            Decimal(str(b["recambio_en_bloque_min"])),
            Decimal(str(b["tiempo_muerto_min"])),
            Decimal(str(b["minutos_suspendidos_ceye_min"])),
            Decimal(str(b["minutos_suspendidos_insumo_caja_min"])),
            Decimal(str(b["minutos_suspendidos_otra_min"])),
            Decimal(str(b["minutos_suspendidos_recuperados_min"])),
            Decimal(str(b["minutos_anticipado_total"])),
            Decimal(str(b["sobretiempo_total_min"])),
            Decimal(str(b["solapamiento_raw_min"])),
            Decimal(str(b["utilizacion_en_bloque_pct"])),
        ]
        for b in audit["bloques_dia"]
    ]

    susp_headers = (
        "fecha",
        "pabellon",
        "bloque_id",
        "case_id_anon",
        "especialidad",
        "cause_category",
        "scheduled_start",
        "scheduled_end",
        "scheduled_duration_min",
        "in_block_scheduled_min",
        "recovered_min",
        "unrecovered_min",
    )
    susp_rows = [
        [
            str(s["fecha"]),
            str(s["pabellon"]),
            str(s["bloque_id"]),
            str(s["case_id_anon"]),
            str(s["especialidad"]),
            str(s["cause_category"]),
            str(s["scheduled_start"]),
            str(s["scheduled_end"]),
            Decimal(str(s["scheduled_duration_min"])),
            Decimal(str(s["in_block_scheduled_min"])),
            Decimal(str(s["recovered_min"])),
            Decimal(str(s["unrecovered_min"])),
        ]
        for s in audit["suspensions"]
    ]

    recambios_headers = (
        "tipo_evento",
        "fecha",
        "pabellon",
        "bloque_id",
        "especialidad",
        "referencia",
        "minutos_brutos",
        "minutos_suspendidos_en_brecha",
        "minutos_netos",
        "umbral_min",
        "excedente_min",
        "alerta_activa",
    )
    recambios_rows: list[list[Any]] = []
    for b in audit["bloques_dia"]:
        if b.get("has_in_block_execution") and b["fcots_raw_delay_min"] is not None:
            delay_val = Decimal(str(b["fcots_raw_delay_min"]))
            susp_ov_val = Decimal(str(b.get("fcots_suspended_overlap_min") or "0"))
            net_fcots_val = Decimal(str(b["atraso_primer_caso_min"]))
            if delay_val - susp_ov_val != net_fcots_val:
                raise RuntimeError(
                    f"FCOTS arithmetic mismatch for {b['fecha']}/{b['pabellon']}/{b['bloque_id']}: "
                    f"{delay_val} - {susp_ov_val} != {net_fcots_val}"
                )
            tol_val = Decimal(str(audit["parameters"]["fcots_tolerance_min"]))
            recambios_rows.append(
                [
                    "FCOTS_PRIMER_CASO",
                    str(b["fecha"]),
                    str(b["pabellon"]),
                    str(b["bloque_id"]),
                    str(b["especialidad"]),
                    "INICIO_BLOQUE",
                    delay_val,
                    susp_ov_val,
                    net_fcots_val,
                    tol_val,
                    max(Decimal("0"), delay_val - tol_val),
                    not bool(b["fcots_on_time"]),
                ]
            )
    for g in audit["turnover_gaps"]:
        recambios_rows.append(
            [
                "RECAMBIO_INTER_CASO",
                str(g["fecha"]),
                str(g["pabellon"]),
                str(g["bloque_id"]),
                str(g["especialidad"]),
                f"GAP_{g['gap_index']} ({g['gap_start']}-{g['gap_end']})",
                Decimal(str(g["raw_gap_min"])),
                Decimal(str(g["suspended_overlap_min"])),
                Decimal(str(g["net_turnover_min"])),
                Decimal(str(g["turnover_alert_min"])),
                Decimal(str(g["excess_over_target_min"])),
                bool(g["alert_triggered"]),
            ]
        )

    buffers_headers = (
        "fecha",
        "pabellon",
        "bloque_id",
        "case_id_anon",
        "estado_caso",
        "especialidad",
        "buffer_type",
        "target_lead_min",
        "actual_lead_min",
        "deficit_min",
        "status",
    )
    buffers_rows = [
        [
            str(buf["fecha"]),
            str(buf["pabellon"]),
            str(buf["bloque_id"]),
            str(buf["case_id_anon"]),
            str(buf["estado_caso"]),
            str(buf["especialidad"]),
            str(buf["buffer_type"]),
            Decimal(str(buf["target_lead_min"])),
            Decimal(str(buf["actual_lead_min"])),
            Decimal(str(buf["deficit_min"])),
            str(buf["status"]),
        ]
        for buf in audit["dbr_buffers"]
    ]

    acciones_rows = [
        [
            row["org_id"],
            row["tipo_hallazgo"],
            row["prioridad"],
            row["ambito"],
            row["identificador"],
            Decimal(row["minutos_impacto"]),
            Decimal(row["costo_estimado_clp"]),
            row["accion_sugerida"],
            row["responsable_sugerido"],
            row["estado"],
        ]
        for row in action_rows
    ]

    quarantine_headers = ("modulo", "table", "row_index", "reason", "field")
    quarantine_rows = [
        [
            "A3_OR_BLOCK_SYNC",
            str(entry["table"]),
            int(entry["row_index"]),
            str(entry["reason"]),
            str(entry["field"]),
        ]
        for entry in audit["quarantined_details"]
    ]

    return {
        "Resumen": (resumen_headers, resumen_rows),
        "Bloques_Dia": (bloques_headers, bloques_rows),
        "Suspensiones": (susp_headers, susp_rows),
        "Recambios_y_Atrasos": (recambios_headers, recambios_rows),
        "Buffers_DBR": (buffers_headers, buffers_rows),
        "Acciones_Productividad": (OR_BLOCK_ACTION_CSV_HEADERS, acciones_rows),
        "Cuarentena": (quarantine_headers, quarantine_rows),
    }


def _build_executive_markdown(
    *,
    org_id: str | None,
    audit: Mapping[str, Any],
    drafts_count: int,
    chain_len: int,
    action_rows_count: int,
) -> str:
    sm = audit["summary_minutes"]
    kpis = audit["kpis"]
    fin = audit["financial_valuation"]
    integ = audit["integrity"]

    lines = [
        "# Informe Ejecutivo de Productividad de Pabellón y Bloques Quirúrgicos (Nivel 0 / Solo Lectura)",
        "",
    ]
    if org_id is not None:
        lines.append(f"**Organización (`org_id`):** `{org_id}`")

    lines += [
        (
            f"**Conservación Matemática (`I1..I5`):** `|Δ| = 0` verificada fail-closed · "
            f"**Bloques auditados:** `{audit['blocks_audited']}` · "
            f"**Minutos asignados:** `{sm['minutos_asignados']} min` · Cero PHI / Cero RUT"
        ),
        "",
        "## 1. Conservación de Minutos e Indicadores de Capacidad",
        (
            f"- Minutos ocupados en bloque: **`{sm['tiempo_ocupado_en_bloque_min']} min`** "
            f"(utilización en bloque: **`{kpis['utilizacion_en_bloque_pct']}%`**, "
            f"utilización total incl. anticipado/sobretiempo: `{kpis['utilizacion_total_pct']}%`)."
        ),
        (
            f"- Descomposición de capacidad asignada (`{sm['minutos_asignados']} min`): "
            f"ocupado `{sm['tiempo_ocupado_en_bloque_min']} min` + "
            f"atraso primer caso `{sm['atraso_primer_caso_min']} min` + "
            f"recambio `{sm['recambio_en_bloque_min']} min` + "
            f"tiempo muerto `{sm['tiempo_muerto_min']} min` + "
            f"suspensiones netas `{sm['minutos_suspendidos_total_min']} min`."
        ),
        (
            f"- Extensiones fuera de ventana: inicio anticipado `{sm['minutos_anticipado_total']} min` "
            f"(ocupado `{sm['tiempo_ocupado_anticipado_min']} min`) | "
            f"sobretiempo total `{sm['sobretiempo_total_min']} min` "
            f"(ocupado `{sm['sobretiempo_ocupado_min']} min`)."
        ),
        (
            f"- Solapamiento crudo detectado (`I3`): `{sm['solapamiento_raw_min']} min` | "
            f"Casos realizados: `{audit['total_executed_cases']}` | "
            f"Casos suspendidos: `{audit['total_suspended_cases']}`."
        ),
        "",
        "## 2. Taxonomía Causal de Suspensiones (Cerrada, Sin Texto Crudo)",
        (
            f"- Minutos perdidos por `CEYE_ESTERILIZACION`: **`{sm['minutos_suspendidos_ceye_min']} min`** | "
            f"`INSUMO_CAJA_CONSIGNACION`: **`{sm['minutos_suspendidos_insumo_caja_min']} min`** | "
            f"`OTRA_OPERATIVA`: `{sm['minutos_suspendidos_otra_min']} min`."
        ),
        (
            f"- Minutos de ranura suspendida recuperados por otro caso (`I4`): "
            f"`{sm['minutos_suspendidos_recuperados_min']} min`."
        ),
        "",
        "## 3. Inicio Primer Caso (FCOTS), Recambios y Buffers DBR",
        (
            f"- Tasa FCOTS (tolerancia `{audit['parameters']['fcots_tolerance_min']} min`): "
            f"`{kpis['fcots_rate_pct'] if kpis['fcots_rate_pct'] is not None else 'N/A'}%` "
            f"(`{kpis['fcots_on_time_blocks']}/{kpis['fcots_evaluated_blocks']}` bloques a tiempo)."
        ),
        (
            f"- Recambios inter-caso evaluados: `{kpis['turnover_gaps_count']}` | "
            f"Recambios sobre alerta (`>{audit['parameters']['turnover_alert_min']} min`): "
            f"**`{kpis['turnover_delays_count']}`**."
        ),
        (
            f"- Buffers DBR pre-quirúrgicos: CEYE `T-180` `{kpis['dbr_ceye_breaches']}/{kpis['dbr_ceye_checked']}` "
            f"quiebres | Consignación `T-120` `{kpis['dbr_consignment_breaches']}/{kpis['dbr_consignment_checked']}` quiebres "
            f"(celdas de buffer inválidas omitidas: `{audit['invalid_buffer_timestamps_count']}`)."
        ),
    ]

    has_fin = fin["idle_opportunity_cost_clp"] is not None or fin["overtime_cost_clp"] is not None
    if has_fin:
        lines += [
            "",
            f"## 4. Valorización Financiera Referencial (`{fin['valuation_basis']}`)",
        ]
        if fin["idle_opportunity_cost_clp"] is not None:
            lines.append(
                f"- Costo de oportunidad por tiempo no productivo en bloque "
                f"(tarifa `{fin['idle_cost_clp_hr']} CLP/hr`): **`${Decimal(str(fin['idle_opportunity_cost_clp'])):,.2f} CLP`** "
                f"(suspensiones: `${Decimal(str(fin['suspension_cost_clp'])):,.2f} CLP`, "
                f"tiempo muerto: `${Decimal(str(fin['dead_time_cost_clp'])):,.2f} CLP`, "
                f"atraso primer caso: `${Decimal(str(fin['fcots_delay_cost_clp'])):,.2f} CLP`)."
            )
        if fin["overtime_cost_clp"] is not None:
            lines.append(
                f"- Costo estimado de sobretiempo total "
                f"(tarifa `{fin['overtime_cost_clp_hr']} CLP/hr`): **`${Decimal(str(fin['overtime_cost_clp'])):,.2f} CLP`**."
            )

    q_reasons = audit.get("quarantine_reasons", {})
    reasons_txt = (
        ", ".join(f"{k}={v}" for k, v in q_reasons.items()) if q_reasons else "sin cuarentenas"
    )
    next_sec = 5 if has_fin else 4
    lines += [
        "",
        f"## {next_sec}. Integridad, Safe-Staging y Plan de Acciones",
        (
            f"- Integridad operativa: `{len(integ['stale_node_alerts'])}` alertas `STALE_NODE` | "
            f"`{len(integ['capacity_drop_alerts'])}` alertas `ANOMALY_DROP` sobre minutos asignados."
        ),
        (
            f"- Cuarentena trazable (`I5`, cero valores crudos, hoja `Cuarentena` en "
            f"`informe_ejecutivo_pabellon_bloques.xlsx`): `{audit['quarantined_rows']}` filas ({reasons_txt})."
        ),
        (
            f"- `{drafts_count}` borradores auditables (`TTL 900s`, `READ_ONLY_DRAFT_NO_AUTOWRITE`) "
            f"sellados en `or_block_audit_events.jsonl` (`{chain_len}` sobres válidos `event-envelope/1`)."
        ),
        (
            f"- Plan priorizado emitido en `acciones_productividad_pabellon.csv` (`{action_rows_count}` hallazgos) "
            f"y cuaderno ejecutivo `informe_ejecutivo_pabellon_bloques.xlsx` (`{len(OR_BLOCK_XLSX_SHEETS)}` hojas)."
        ),
    ]

    md_text = "\n".join(lines) + "\n"
    assert_no_phi_or_samd(md_text)
    return md_text


def run_or_block_audit(
    *,
    or_blocks_csv: Path,
    block_calendar_csv: Path | None = None,
    sheet_name: str | None = None,
    calendar_sheet_name: str | None = None,
    erp_profile: str = "auto",
    org_id: str | None = None,
    fcots_tolerance_min: Decimal = Decimal("10"),
    turnover_target_min: Decimal = Decimal("20"),
    turnover_alert_min: Decimal = Decimal("45"),
    idle_cost_clp_hr: Decimal | None = None,
    overtime_cost_clp_hr: Decimal | None = None,
    out_dir: Path,
) -> dict[str, Any]:
    """Run end-to-end deterministic Module A3 OR block audit and emit 6 verified artifacts."""
    validate_audit_parameters(
        erp_profile=erp_profile,
        fcots_tolerance_min=fcots_tolerance_min,
        turnover_target_min=turnover_target_min,
        turnover_alert_min=turnover_alert_min,
        idle_cost_clp_hr=idle_cost_clp_hr,
        overtime_cost_clp_hr=overtime_cost_clp_hr,
    )
    if sheet_name is not None:
        assert_no_phi_or_samd([sheet_name], as_keys=True)
    if calendar_sheet_name is not None:
        assert_no_phi_or_samd([calendar_sheet_name], as_keys=True)
    if calendar_sheet_name is not None and block_calendar_csv is None:
        raise ValueError("calendar_sheet_name requires block_calendar_csv")

    org_id_norm = _normalize_org_id(org_id)

    input_paths = [p for p in (or_blocks_csv, block_calendar_csv) if p is not None]
    seal = seal_inputs(input_paths)

    audit = audit_or_blocks(
        or_blocks_csv,
        block_calendar_file=block_calendar_csv,
        erp_profile=erp_profile,
        sheet_name=sheet_name,
        calendar_sheet_name=calendar_sheet_name,
        fcots_tolerance_min=fcots_tolerance_min,
        turnover_target_min=turnover_target_min,
        turnover_alert_min=turnover_alert_min,
        idle_cost_clp_hr=idle_cost_clp_hr,
        overtime_cost_clp_hr=overtime_cost_clp_hr,
    )

    bundle_created_at_utc = datetime.now(timezone.utc).replace(microsecond=0)
    drafts = _build_indexed_drafts(
        _collect_draft_specs(audit),
        org_id=org_id_norm,
        bundle_created_at_utc=bundle_created_at_utc,
    )

    drafts_bundle: dict[str, Any] = {
        "schema": "valar-or-block-safe-staging-bundle/1",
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
        {"kind": "seal", "stream": "valar-or-block/audit", "payload": seal},
        {
            "kind": "record",
            "stream": "valar-or-block/audit",
            "module": "A3_OR_BLOCK_SYNC",
            "payload": audit,
        },
        {
            "kind": "record",
            "stream": "valar-or-block/audit",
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
        raise RuntimeError(f"OR block audit event chain invalid: {chain_errs}")

    action_rows = _build_action_rows(
        org_id=org_id_norm,
        audit=audit,
        idle_cost_clp_hr=idle_cost_clp_hr,
        overtime_cost_clp_hr=overtime_cost_clp_hr,
    )
    _prepare_sanitized_action_csv(action_rows)

    xlsx_sheets = _build_xlsx_sheets(
        org_id=org_id_norm,
        erp_profile=erp_profile,
        audit=audit,
        drafts_count=len(drafts),
        action_rows=action_rows,
    )
    assert_no_floats(xlsx_sheets)

    md_text = _build_executive_markdown(
        org_id=org_id_norm,
        audit=audit,
        drafts_count=len(drafts),
        chain_len=len(chain),
        action_rows_count=len(action_rows),
    )

    out_path = Path(out_dir)
    # Write XLSX first once all in-memory validations pass (validates before mkdir).
    xlsx_meta = write_xlsx_safe(out_path / "informe_ejecutivo_pabellon_bloques.xlsx", xlsx_sheets)

    sm = audit["summary_minutes"]
    report: dict[str, Any] = {
        "schema": "valar-or-block-audit/1",
        "generated_at_utc": bundle_created_at_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "erp_profile_requested": erp_profile,
        "input_seal": seal,
        "or_block_audit": audit,
        "blocks_audited": int(audit["blocks_audited"]),
        "total_assigned_minutes": str(sm["minutos_asignados"]),
        "total_occupied_in_block_minutes": str(sm["tiempo_ocupado_en_bloque_min"]),
        "total_suspended_minutes": str(sm["minutos_suspendidos_total_min"]),
        "conservation_verified": bool(audit["conservation"]["conserved"]),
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

    out_path.mkdir(parents=True, exist_ok=True)
    write_jsonl(out_path / "or_block_audit_events.jsonl", chain)
    (out_path / "or_block_safe_staging_drafts.json").write_text(
        json.dumps(drafts_bundle, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (out_path / "or_block_audit_report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (out_path / "informe_ejecutivo_pabellon_bloques.md").write_text(md_text, encoding="utf-8")
    _write_action_csv(out_path / "acciones_productividad_pabellon.csv", action_rows)
    return report


__all__ = [
    "OR_BLOCK_ACTION_CSV_HEADERS",
    "OR_BLOCK_XLSX_SHEETS",
    "run_or_block_audit",
]
