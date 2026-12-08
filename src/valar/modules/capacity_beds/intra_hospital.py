"""Module A1: Intra-Hospital 28-Ward Exit-Block, Prolonged-LOS & Saturation Pareto."""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

from valar.core import (
    assert_no_floats,
    assert_no_phi_or_samd,
    canonical_sha256,
    parse_decimal_strict,
    quantize_2,
    read_csv_safe,
)

CLIFF_RATIO = Decimal("0.85")
PROLONGED_LOS_DAYS = Decimal("90")


def analyze_intra_hospital_flow(
    csv_path: Path, *, year: str = "2026", all_rows: list[dict[str, str]] | None = None
) -> dict[str, Any]:
    """Compute 28-ward saturation Pareto, UCI->UTI->Med-Surg exit block, and prolonged LOS alerts."""
    raw_all = all_rows if all_rows is not None else read_csv_safe(csv_path)[2]
    rows = [r for r in raw_all if r.get("PERIODO") == year]

    ward_bed_days: dict[str, Decimal] = defaultdict(Decimal)
    ward_sat_bed_days: dict[str, Decimal] = defaultdict(Decimal)
    ward_occ_days: dict[str, Decimal] = defaultdict(Decimal)
    ward_egresos: dict[str, Decimal] = defaultdict(Decimal)
    ward_traslados: dict[str, Decimal] = defaultdict(Decimal)
    ward_names: dict[str, str] = {}
    hosp_sat_days: dict[str, Decimal] = defaultdict(Decimal)
    hosp_names: dict[str, str] = {}
    hosp_ward_ym: dict[tuple[str, str], dict[str, Decimal]] = defaultdict(dict)
    hosp_sss_ym: dict[tuple[str, str], str] = {}

    valid_rows = 0
    quarantined_rows = 0

    for r in rows:
        disp = parse_decimal_strict(r.get("DIAS_CAMAS_DISPONIBLES"))
        occ = parse_decimal_strict(r.get("DIAS_CAMAS_OCUPADAS"))
        if disp is None or occ is None or disp <= Decimal("0") or occ < Decimal("0"):
            quarantined_rows += 1
            continue
        valid_rows += 1
        code = r["COD_AREA_FUNCIONAL"]
        hid = r["CODIGO_ESTABLECIMIENTO"]
        ym = f"{r['PERIODO']}-{int(r['MES']):02d}"
        ward_names[code] = r["AREA_FUNCIONAL"]
        hosp_names[hid] = r["ESTABLECIMIENTO"]
        ward_bed_days[code] += disp
        ward_occ_days[code] += occ
        ward_egresos[code] += parse_decimal_strict(r.get("NUMERO_EGRESOS")) or Decimal("0")
        ward_traslados[code] += parse_decimal_strict(r.get("TRASLADOS")) or Decimal("0")

        ratio = occ / disp
        if ratio >= CLIFF_RATIO:
            ward_sat_bed_days[code] += disp
            hosp_sat_days[hid] += disp
        hosp_ward_ym[(hid, ym)][code] = ratio
        hosp_sss_ym[(hid, ym)] = r.get("COD_SSS", "")

    total_bed_days = sum(ward_bed_days.values(), Decimal("0"))
    total_sat_bed_days = sum(ward_sat_bed_days.values(), Decimal("0"))
    bed_days_delta = abs(sum(ward_bed_days.values(), Decimal("0")) - total_bed_days)
    sat_days_delta = abs(sum(ward_sat_bed_days.values(), Decimal("0")) - total_sat_bed_days)

    top_wards = []
    cum_sat = Decimal("0")
    for rank, (code, sdays) in enumerate(sorted(ward_sat_bed_days.items(), key=lambda x: (-x[1], x[0]))[:8], 1):
        cum_sat += sdays
        occ_pct = (ward_occ_days[code] / ward_bed_days[code] * Decimal("100")) if ward_bed_days[code] > 0 else Decimal("0")
        share_pct = (sdays / total_sat_bed_days * Decimal("100")) if total_sat_bed_days > 0 else Decimal("0")
        cum_pct = (cum_sat / total_sat_bed_days * Decimal("100")) if total_sat_bed_days > 0 else Decimal("0")
        top_wards.append(
            {
                "rank": rank,
                "ward_code": code,
                "ward_name": ward_names[code],
                "saturated_bed_days": str(sdays),
                "total_bed_days": str(ward_bed_days[code]),
                "occupancy_pct": quantize_2(occ_pct),
                "share_of_saturated_pct": quantize_2(share_pct),
                "cumulative_saturated_pct": quantize_2(cum_pct),
            }
        )

    prolonged_los_wards = []
    for code in sorted(ward_bed_days):
        flow = ward_egresos[code] + ward_traslados[code]
        if flow > Decimal("0"):
            eff_los = ward_occ_days[code] / flow
            if eff_los >= PROLONGED_LOS_DAYS:
                prolonged_los_wards.append(
                    {
                        "ward_code": code,
                        "ward_name": ward_names[code],
                        "effective_los_days": quantize_2(eff_los),
                        "bed_days_occupied": str(ward_occ_days[code]),
                    }
                )

    top6_pct = top_wards[5]["cumulative_saturated_pct"] if len(top_wards) >= 6 else (top_wards[-1]["cumulative_saturated_pct"] if top_wards else "0.00")
    sorted_h = sorted(hosp_sat_days.items(), key=lambda x: (-x[1], x[0]))
    top10_hosp_sat = sum((v for _, v in sorted_h[:10]), Decimal("0"))
    top10_hosp_pct = (top10_hosp_sat / total_sat_bed_days * Decimal("100")) if total_sat_bed_days > 0 else Decimal("0")

    uti_sat_uci_sat = uti_sat_tot = uti_ok_uci_sat = uti_ok_tot = 0
    med_sat_uti_sat = med_sat_tot = med_ok_uti_sat = med_ok_tot = 0
    latest_ym = max((ym for _, ym in hosp_ward_ym), default="")
    rm_sss = {"09", "10", "11", "12", "13", "14"}
    rm_dual_lock: list[dict[str, str]] = []

    for (hid, ym), wmap in sorted(hosp_ward_ym.items()):
        if "405" in wmap and "406" in wmap:
            if wmap["406"] >= CLIFF_RATIO:
                uti_sat_tot += 1
                if wmap["405"] >= CLIFF_RATIO:
                    uti_sat_uci_sat += 1
            else:
                uti_ok_tot += 1
                if wmap["405"] >= CLIFF_RATIO:
                    uti_ok_uci_sat += 1
            if ym == latest_ym and hosp_sss_ym[(hid, ym)] in rm_sss and wmap["405"] >= CLIFF_RATIO and wmap["406"] >= CLIFF_RATIO:
                rm_dual_lock.append(
                    {
                        "hospital_id": hid,
                        "hospital_name": hosp_names[hid],
                        "uci_405_pct": quantize_2(wmap["405"] * Decimal("100")),
                        "uti_406_pct": quantize_2(wmap["406"] * Decimal("100")),
                    }
                )
        if "406" in wmap and ("404" in wmap or "402" in wmap):
            med_r = max(wmap.get("404", Decimal("0")), wmap.get("402", Decimal("0")))
            if med_r >= CLIFF_RATIO:
                med_sat_tot += 1
                if wmap["406"] >= CLIFF_RATIO:
                    med_sat_uti_sat += 1
            else:
                med_ok_tot += 1
                if wmap["406"] >= CLIFF_RATIO:
                    med_ok_uti_sat += 1

    def _pct(num: int, den: int) -> str:
        return quantize_2(Decimal(num) / Decimal(den) * Decimal("100")) if den > 0 else "0.00"

    result: dict[str, Any] = {
        "schema": "valar-module-a1-intra-hospital/1",
        "source_csv": csv_path.name,
        "year": year,
        "raw_rows": len(rows),
        "valid_rows": valid_rows,
        "quarantined_rows": quarantined_rows,
        "unique_hospitals": len(hosp_names),
        "unique_wards": len(ward_bed_days),
        "total_bed_days": str(total_bed_days),
        "total_saturated_bed_days": str(total_sat_bed_days),
        "top6_wards_saturated_share_pct": top6_pct,
        "top10_hospitals_saturated_share_pct": quantize_2(top10_hosp_pct),
        "top_saturated_wards": top_wards,
        "prolonged_los_wards_ge90d": prolonged_los_wards,
        "exit_block_coupling": {
            "p_uci_ge85_given_uti_ge85_pct": _pct(uti_sat_uci_sat, uti_sat_tot),
            "p_uci_ge85_given_uti_ge85_counts": f"{uti_sat_uci_sat}/{uti_sat_tot}",
            "p_uci_ge85_given_uti_lt85_pct": _pct(uti_ok_uci_sat, uti_ok_tot),
            "p_uci_ge85_given_uti_lt85_counts": f"{uti_ok_uci_sat}/{uti_ok_tot}",
            "p_uti_ge85_given_medios_ge85_pct": _pct(med_sat_uti_sat, med_sat_tot),
            "p_uti_ge85_given_medios_ge85_counts": f"{med_sat_uti_sat}/{med_sat_tot}",
            "p_uti_ge85_given_medios_lt85_pct": _pct(med_ok_uti_sat, med_ok_tot),
            "p_uti_ge85_given_medios_lt85_counts": f"{med_ok_uti_sat}/{med_ok_tot}",
        },
        "latest_month_rm_dual_lock": {
            "period": latest_ym,
            "dual_lock_hospitals_count": len(rm_dual_lock),
            "hospitals": rm_dual_lock,
        },
        "conservation": {
            "bed_days_delta": str(bed_days_delta),
            "saturated_days_delta": str(sat_days_delta),
            "row_accounting_delta": str(abs((valid_rows + quarantined_rows) - len(rows))),
            "conserved": bed_days_delta == Decimal("0") and sat_days_delta == Decimal("0") and valid_rows + quarantined_rows == len(rows),
        },
    }
    assert_no_floats(result)
    assert_no_phi_or_samd(result)
    result["canonical_sha256"] = canonical_sha256(result)
    return result
