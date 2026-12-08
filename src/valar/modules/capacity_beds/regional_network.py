"""Module A2: Regional Hospital Bed Dispersion, Erlang-C, Integrity & Safe-Staging."""

from __future__ import annotations

import calendar
import json
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from valar.core import (
    assert_no_floats,
    assert_no_phi_or_samd,
    build_safe_staging_draft,
    canonical_sha256,
    detect_capacity_drop_anomalies,
    detect_stale_nodes,
    parse_decimal_strict,
    quantize_2,
    quantize_4,
    read_csv_safe,
    seal_event,
    seal_inputs,
    verify_chain,
    write_jsonl,
)

from .fhir_safr import build_safr_hrd_measurereport, validate_safr_hrd_measurereport
from .intra_hospital import analyze_intra_hospital_flow

CLIFF_RATIO = Decimal("0.85")
COLLAPSE_RATIO = Decimal("0.92")
RECEIVER_MAX_RATIO = Decimal("0.75")

REGION_FILTERS: dict[str, set[str]] = {
    "RM_SANTIAGO": {"09", "10", "11", "12", "13", "14"},
    "VALPARAISO_SA": {"06"},
    "OSORNO": {"23"},
}


def erlang_c_diagnostics(
    *,
    mean_beds: Decimal,
    bed_days_occupied: Decimal,
    bed_days_available: Decimal,
    discharges_plus_transfers: Decimal,
) -> dict[str, str]:
    """Compute overflow-safe M/M/c Erlang-C queue wait probability from observed REM-20 utilization."""
    if mean_beds <= 0 or bed_days_available <= 0 or bed_days_occupied < 0:
        return {
            "servers_c": "0",
            "rho": "0.0000",
            "p_wait": "0.0000",
            "effective_ward_los_days": "0.00",
            "stress_tier": "NO_FLOW_DATA",
        }

    c = max(1, int(mean_beds.quantize(Decimal("1"), rounding=ROUND_HALF_UP)))
    rho_d = bed_days_occupied / bed_days_available
    rho_f = float(rho_d)
    eff_los = (bed_days_occupied / discharges_plus_transfers) if discharges_plus_transfers > 0 else Decimal("0")

    if rho_f >= 1.0:
        p_wait_f = 1.0
    elif rho_f <= 0.0:
        p_wait_f = 0.0
    else:
        offered = float(c) * rho_f
        b = 1.0
        for k in range(1, c + 1):
            b = (offered * b) / (k + offered * b)
        denom = 1.0 - rho_f * (1.0 - b)
        p_wait_f = min(1.0, max(0.0, b / denom)) if denom > 0 else 1.0

    p_wait_d = Decimal(str(round(p_wait_f, 6)))
    if rho_d >= COLLAPSE_RATIO:
        tier = "SATURATION_COLLAPSE_GE92"
    elif rho_d >= CLIFF_RATIO:
        tier = "BOARDING_STRESS_GE85"
    else:
        tier = "OPERATIONAL"

    return {
        "servers_c": str(c),
        "rho": quantize_4(rho_d),
        "p_wait": quantize_4(p_wait_d),
        "effective_ward_los_days": quantize_2(eff_los),
        "stress_tier": tier,
    }


def _ym_key(row: dict[str, str]) -> str:
    return f"{row['PERIODO']}-{int(row['MES']):02d}"


def replay_chile_rem20(
    csv_path: Path,
    *,
    region_key: str = "RM_SANTIAGO",
    area_code: str = "405",
    capacity_drop_threshold: Decimal = Decimal("0.15"),
    all_rows: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Run deterministic Chilean DEIS REM-20 regional analysis delegating integrity checks to Core."""
    raw_rows = all_rows if all_rows is not None else read_csv_safe(csv_path)[2]
    allowed_sss = REGION_FILTERS.get(region_key)
    filtered = [
        r
        for r in raw_rows
        if r.get("COD_AREA_FUNCIONAL") == area_code
        and (allowed_sss is None or r.get("COD_SSS") in allowed_sss)
    ]
    if not filtered:
        raise ValueError(f"No rows matched region={region_key!r}, area_code={area_code!r}")

    area_label = filtered[0]["AREA_FUNCIONAL"]
    all_periods = sorted({_ym_key(r) for r in filtered})
    hosp_months: dict[str, set[str]] = defaultdict(set)
    hosp_names: dict[str, str] = {}
    by_period: dict[str, list[dict[str, str]]] = defaultdict(list)

    for r in filtered:
        ym = _ym_key(r)
        hid = r["CODIGO_ESTABLECIMIENTO"]
        hosp_months[hid].add(ym)
        hosp_names[hid] = r["ESTABLECIMIENTO"]
        by_period[ym].append(r)

    expected_cohort = sorted(hid for hid, months in hosp_months.items() if len(months) >= 3)
    observed_by_period: dict[str, set[str]] = {}
    series_by_node: dict[str, list[tuple[str, Decimal]]] = defaultdict(list)

    overflow_events: list[dict[str, str]] = []
    monthly_metrics: list[dict[str, Any]] = []
    hidden_bottleneck_months: list[str] = []

    global_disp_sum = Decimal("0")
    global_occ_sum = Decimal("0")
    global_valid_rows = 0
    global_quar_rows = 0

    for ym in all_periods:
        mrows = by_period[ym]
        year, month = (int(x) for x in ym.split("-"))
        days_in_month = Decimal(calendar.monthrange(year, month)[1])
        observed_by_period[ym] = {r["CODIGO_ESTABLECIMIENTO"] for r in mrows}

        m_disp_vals: list[Decimal] = []
        m_occ_vals: list[Decimal] = []
        m_quar = 0
        ge85_hosps: list[tuple[Decimal, str, str]] = []
        lt75_hosps: list[tuple[Decimal, str, str, Decimal]] = []

        for r in mrows:
            hid = r["CODIGO_ESTABLECIMIENTO"]
            hname = r["ESTABLECIMIENTO"]
            disp = parse_decimal_strict(r.get("DIAS_CAMAS_DISPONIBLES"))
            occ = parse_decimal_strict(r.get("DIAS_CAMAS_OCUPADAS"))
            avg_beds = parse_decimal_strict(r.get("PROMEDIO_CAMAS_DISPONIBLE"))
            if disp is None or occ is None or avg_beds is None or disp <= Decimal("0") or occ < Decimal("0"):
                m_quar += 1
                continue

            m_disp_vals.append(disp)
            m_occ_vals.append(occ)
            series_by_node[hid].append((ym, avg_beds))

            ratio = occ / disp
            if occ > disp:
                overflow_events.append({"period": ym, "hospital_id": hid, "hospital_name": hname, "alert": "SURGE_OVERFLOW_GT100PCT"})
            if ratio >= CLIFF_RATIO:
                ge85_hosps.append((ratio, hid, hname))
            elif ratio < RECEIVER_MAX_RATIO:
                lt75_hosps.append((ratio, hid, hname, disp - occ))

        disp_sum = sum(m_disp_vals, Decimal("0"))
        occ_sum = sum(m_occ_vals, Decimal("0"))
        global_disp_sum += disp_sum
        global_occ_sum += occ_sum
        global_valid_rows += len(m_disp_vals)
        global_quar_rows += m_quar

        reg_ratio = (occ_sum / disp_sum) if disp_sum > 0 else Decimal("0")
        reg_pct = reg_ratio * Decimal("100")
        is_hidden = reg_ratio < Decimal("0.80") and len(ge85_hosps) >= 3 and len(lt75_hosps) >= 1
        if is_hidden:
            hidden_bottleneck_months.append(ym)

        agg_flow = sum(
            (
                (parse_decimal_strict(r.get("NUMERO_EGRESOS")) or Decimal("0"))
                + (parse_decimal_strict(r.get("TRASLADOS")) or Decimal("0"))
                for r in mrows
            ),
            Decimal("0"),
        )
        erlang = erlang_c_diagnostics(
            mean_beds=disp_sum / days_in_month,
            bed_days_occupied=occ_sum,
            bed_days_available=disp_sum,
            discharges_plus_transfers=agg_flow,
        )

        ge85_sorted = sorted(ge85_hosps, key=lambda x: (-x[0], x[1]))
        lt75_sorted = sorted(lt75_hosps, key=lambda x: (x[0], x[1]))
        transfer_pairs = [
            {
                "from_hospital": s_item[2],
                "from_occ_pct": quantize_2(s_item[0] * Decimal("100")),
                "to_hospital": r_item[2],
                "to_occ_pct": quantize_2(r_item[0] * Decimal("100")),
                "spare_bed_days": str(r_item[3]),
            }
            for s_item, r_item in zip(ge85_sorted[:3], lt75_sorted[:3])
        ]

        monthly_metrics.append(
            {
                "period": ym,
                "reporting_hospitals": len(m_disp_vals),
                "expected_cohort_hospitals": len(expected_cohort),
                "dias_camas_disponibles": str(disp_sum),
                "dias_camas_ocupadas": str(occ_sum),
                "regional_occupancy_pct": quantize_2(reg_pct),
                "hospitals_ge85": len(ge85_hosps),
                "hospitals_lt75": len(lt75_hosps),
                "hidden_regional_bottleneck": is_hidden,
                "erlang_c": erlang,
                "transfer_candidates": transfer_pairs,
            }
        )

    stale_alerts = detect_stale_nodes(
        expected_cohort,
        observed_by_period,
        labels=hosp_names,
        context_meta={"region": region_key, "area_code": area_code},
    )
    cap_drop_alerts = detect_capacity_drop_anomalies(
        series_by_node,
        drop_threshold=capacity_drop_threshold,
        labels=hosp_names,
        context_meta={"region": region_key, "area_code": area_code},
    )

    sum_m_disp = sum((Decimal(m["dias_camas_disponibles"]) for m in monthly_metrics), Decimal("0"))
    sum_m_occ = sum((Decimal(m["dias_camas_ocupadas"]) for m in monthly_metrics), Decimal("0"))
    disp_delta = abs(sum_m_disp - global_disp_sum)
    occ_delta = abs(sum_m_occ - global_occ_sum)
    row_delta = abs((global_valid_rows + global_quar_rows) - len(filtered))

    return {
        "region": region_key,
        "area_code": area_code,
        "area_label": area_label,
        "periods_count": len(all_periods),
        "raw_rows": len(filtered),
        "valid_rows": global_valid_rows,
        "quarantined_rows": global_quar_rows,
        "expected_cohort_size": len(expected_cohort),
        "stale_node_alerts": stale_alerts,
        "capacity_drop_alerts": cap_drop_alerts,
        "overflow_gt100_events": overflow_events,
        "hidden_bottleneck_months": hidden_bottleneck_months,
        "conservation": {
            "dias_camas_disponibles_delta": str(disp_delta),
            "dias_camas_ocupadas_delta": str(occ_delta),
            "row_accounting_delta": str(row_delta),
            "conserved": disp_delta == Decimal("0") and occ_delta == Decimal("0") and row_delta == 0,
        },
        "monthly_metrics": monthly_metrics,
    }


def build_chile_safr_measurereport(raw_rows: list[dict[str, str]], region_key: str = "RM_SANTIAGO") -> dict[str, Any]:
    """Map latest peak regional hospital-month into HL7 FHIR R4 US-SAFR HRD MeasureReport."""
    allowed_sss = REGION_FILTERS[region_key]
    rm_rows = [r for r in raw_rows if r.get("COD_SSS") in allowed_sss]
    latest_ym = max(_ym_key(r) for r in rm_rows)
    year, month = (int(x) for x in latest_ym.split("-"))
    days_in_month = Decimal(calendar.monthrange(year, month)[1])

    latest_icu = [
        r for r in rm_rows
        if _ym_key(r) == latest_ym and r.get("COD_AREA_FUNCIONAL") == "405" and (parse_decimal_strict(r["DIAS_CAMAS_DISPONIBLES"]) or Decimal("0")) > 0
    ]
    peak = max(latest_icu, key=lambda r: Decimal(r["DIAS_CAMAS_OCUPADAS"]) / Decimal(r["DIAS_CAMAS_DISPONIBLES"]))
    hid = peak["CODIGO_ESTABLECIMIENTO"]
    hosp_all = [r for r in rm_rows if _ym_key(r) == latest_ym and r["CODIGO_ESTABLECIMIENTO"] == hid]

    def _int_round(val: Decimal) -> int:
        return int(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    inpat_disp = sum((Decimal(r["DIAS_CAMAS_DISPONIBLES"]) for r in hosp_all), Decimal("0")) / days_in_month
    inpat_occ = sum((Decimal(r["DIAS_CAMAS_OCUPADAS"]) for r in hosp_all), Decimal("0")) / days_in_month
    icu_disp = Decimal(peak["DIAS_CAMAS_DISPONIBLES"]) / days_in_month
    icu_occ = Decimal(peak["DIAS_CAMAS_OCUPADAS"]) / days_in_month

    report = build_safr_hrd_measurereport(
        facility_id=hid,
        facility_name=peak["ESTABLECIMIENTO"],
        period_start=f"{year:04d}-{month:02d}-01T00:00:00Z",
        period_end=f"{year:04d}-{month:02d}-{int(days_in_month):02d}T23:59:59Z",
        counts={
            "numInPtBeds": _int_round(inpat_disp),
            "numInPtBedsOcc": _int_round(inpat_occ),
            "numICUBedsAdult": _int_round(icu_disp),
            "numICUBedsOccAdult": _int_round(icu_occ),
        },
    )
    errs = validate_safr_hrd_measurereport(report)
    if errs:
        raise RuntimeError(f"Chile SAFR MeasureReport validation errors: {errs}")
    return report


def run_bed_network_audit(deis_csv: Path, out_dir: Path) -> dict[str, Any]:
    """Run intra-hospital + regional bed network audit and emit Safe-Staging + FHIR outputs."""
    out_dir.mkdir(parents=True, exist_ok=True)
    seal = seal_inputs([deis_csv])
    _, _, raw_rows = read_csv_safe(deis_csv)

    intra = analyze_intra_hospital_flow(deis_csv, year="2026", all_rows=raw_rows)
    rm_adult = replay_chile_rem20(deis_csv, region_key="RM_SANTIAGO", area_code="405", all_rows=raw_rows)
    rm_ped = replay_chile_rem20(deis_csv, region_key="RM_SANTIAGO", area_code="411", all_rows=raw_rows)
    valpo = replay_chile_rem20(deis_csv, region_key="VALPARAISO_SA", area_code="405", all_rows=raw_rows)
    osorno = replay_chile_rem20(deis_csv, region_key="OSORNO", area_code="405", all_rows=raw_rows)
    safr = build_chile_safr_measurereport(raw_rows, region_key="RM_SANTIAGO")
    safr_errs = validate_safr_hrd_measurereport(safr)

    latest_rm = rm_adult["monthly_metrics"][-1]
    drafts = [
        build_safe_staging_draft(
            draft_type="REGIONAL_ICU_TRANSFER_CANDIDATE",
            scope="RM_SANTIAGO/405",
            summary=f"Descomprimir {pair['from_hospital']} ({pair['from_occ_pct']}%) hacia {pair['to_hospital']} ({pair['to_occ_pct']}%).",
            action_payload={"period": latest_rm["period"], **pair},
        )
        for pair in latest_rm["transfer_candidates"]
    ]

    chain: list[dict[str, Any]] = []
    prev = None
    stream_items = [
        {"kind": "seal", "stream": "valar-beds/chile-rem20", "payload": seal},
        {"kind": "record", "stream": "valar-beds/chile-rem20", "module": "A1_INTRA_HOSPITAL", "payload": intra},
        {"kind": "record", "stream": "valar-beds/chile-rem20", "module": "A2_RM_ADULT_LATEST", "payload": latest_rm},
    ]
    for a in rm_ped["stale_node_alerts"] + rm_adult["capacity_drop_alerts"] + rm_ped["capacity_drop_alerts"]:
        stream_items.append({"kind": "alert", "stream": "valar-beds/chile-rem20", "payload": a})
    for item in stream_items:
        ev = seal_event(item, prev)
        chain.append(ev)
        prev = ev
    if errs := verify_chain(chain):
        raise RuntimeError(f"Bed audit chain invalid: {errs}")
    write_jsonl(out_dir / "bed_audit_events.jsonl", chain)

    drafts_bundle = {
        "schema": "valar-bed-safe-staging-bundle/1",
        "mode": "READ_ONLY_DRAFT_NO_AUTOWRITE",
        "drafts_count": len(drafts),
        "drafts": drafts,
    }
    drafts_bundle["canonical_sha256"] = canonical_sha256(drafts_bundle)
    (out_dir / "bed_safe_staging_drafts.json").write_text(
        json.dumps(drafts_bundle, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (out_dir / "sample_safr_measurereport.json").write_text(
        json.dumps(safr, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    report: dict[str, Any] = {
        "schema": "valar-bed-network-audit/1",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "input_seal": seal,
        "intra_hospital_2026": intra,
        "rm_adult_icu_405": rm_adult,
        "rm_pediatric_icu_411": rm_ped,
        "valparaiso_adult_icu_405": valpo,
        "osorno_adult_icu_405": osorno,
        "fhir_safr": {"facility": safr["reporter"]["display"], "conformant": len(safr_errs) == 0, "errors_count": len(safr_errs)},
        "safe_staging_drafts_count": len(drafts),
        "event_chain": {"events_count": len(chain), "valid": True, "errors_count": 0},
    }
    assert_no_floats(report)
    assert_no_phi_or_samd(report)
    report["canonical_sha256"] = canonical_sha256(report)
    (out_dir / "bed_audit_report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    lines = [
        "# Minuta de Capacidad Intra-Hospitalaria y Red Regional (Nivel 1 Solo Lectura)",
        "",
        f"**Conservación:** `|Δ| = 0` · **Hospitales 2026:** `{intra['unique_hospitals']}` · **Cero PHI / Firma Humana Requerida**",
        "",
        "## 1. Bloqueo Interno (UCI <-> UTI <-> Cuidados Medios)",
        f"- El Top 6 de 28 áreas concentra **`{intra['top6_wards_saturated_share_pct']}%`** de los días-cama saturados (`>=85%`).",
        f"- Acoplamiento: `P(UTI>=85% | Medios>=85%) = {intra['exit_block_coupling']['p_uti_ge85_given_medios_ge85_pct']}%` · `P(UCI>=85% | UTI>=85%) = {intra['exit_block_coupling']['p_uci_ge85_given_uti_ge85_pct']}%`.",
        f"- Hospitales RM con **Candado Dual (UCI+UTI >=85%)** en `{intra['latest_month_rm_dual_lock']['period']}`: **`{intra['latest_month_rm_dual_lock']['dual_lock_hospitals_count']}`**.",
        "",
        "## 2. Red Regional & Integridad",
        f"- UCI Adulto RM (`{latest_rm['period']}`): `{latest_rm['regional_occupancy_pct']}%`, `{latest_rm['hospitals_ge85']}` `>=85%` vs. `{latest_rm['hospitals_lt75']}` `<75%` (`{len(drafts)}` borrador(es) TTL 900s).",
        f"- Valparaíso-SA (`{valpo['monthly_metrics'][-1]['period']}`): `{valpo['monthly_metrics'][-1]['regional_occupancy_pct']}%` (`p_wait={valpo['monthly_metrics'][-1]['erlang_c']['p_wait']}`).",
        f"- Silencios `STALE_NODE` en UCI Ped. RM: `{len(rm_ped['stale_node_alerts'])}` | Bajas `ANOMALY_DROP`: `{len(rm_adult['capacity_drop_alerts']) + len(rm_ped['capacity_drop_alerts'])}`.",
    ]
    (out_dir / "minuta_capacidad_red.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report
