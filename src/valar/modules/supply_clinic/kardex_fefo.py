"""Module B2: Hospital & Clinic Pharmacy VEN/FEFO Conservation & Lateral Transfer Audit."""

from __future__ import annotations

import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from valar.core import (
    assert_no_floats,
    assert_no_phi_or_samd,
    canonical_sha256,
    parse_decimal_strict,
    quantize_2,
    read_table_safe,
    resolve_columns,
)

from .erp_profiles import resolve_file_profile


@dataclass(frozen=True)
class _ParsedLot:
    lot_id: str
    ven_class: str
    qty: Decimal
    dte: int
    unit_cost: Decimal
    raw_daily_demand: str


def _norm_token_upper(raw: str) -> str:
    decomposed = unicodedata.normalize("NFKD", raw.strip())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).upper()


def _parse_int_strict(raw: str | None) -> int | None:
    dec = parse_decimal_strict(raw)
    if dec is None:
        return None
    if dec != dec.to_integral_value():
        return None
    return int(dec)


def _normalize_unit_decimal(val: Decimal) -> Decimal:
    """Bound repeating-division fractional digits to preserve exact Decimal conservation."""
    if val == Decimal("0"):
        return Decimal("0")
    exp = val.as_tuple().exponent
    if isinstance(exp, int) and exp < -6:
        val = val.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        if val == Decimal("0"):
            return Decimal("0")
        norm = val.normalize()
        norm_exp = norm.as_tuple().exponent
        if isinstance(norm_exp, int) and norm_exp > 0:
            return norm.quantize(Decimal("1"))
        return norm
    return val


def _load_movements_outflows(
    movements_file: Path,
    *,
    erp_profile: str = "auto",
) -> tuple[dict[tuple[str, str, str], Decimal], int, str]:
    """Read movements table (.csv/.xlsx), compute global observed days, and sum strict outflows."""
    mov_path = Path(movements_file)
    _, _, mov_spec = resolve_file_profile(mov_path, "movements", erp_profile)
    _, mov_headers, mov_raw_rows = read_table_safe(
        mov_path,
        structural_cols=None,
        allow_corporate_rut_in_cols=(),
    )
    mov_rows = resolve_columns(
        mov_headers,
        mov_raw_rows,
        mov_spec.alias_map,
        required=mov_spec.required_cols,
    )
    if not mov_rows:
        raise ValueError("Movements file contains no data rows")

    outflows: dict[tuple[str, str, str], Decimal] = defaultdict(lambda: Decimal("0"))
    min_fecha: date | None = None
    max_fecha: date | None = None

    for row in mov_rows:
        hosp = row["hospital_id"]
        bodega = row["bodega"]
        sku = row["sku"]
        fecha_raw = row["fecha"]
        tipo_raw = row["tipo_movimiento"]
        if not hosp or not bodega or not sku or not fecha_raw or not tipo_raw:
            raise ValueError("Missing required field value in movements_file")

        try:
            mov_date = datetime.fromisoformat(fecha_raw).date()
        except ValueError as exc:
            raise ValueError("Invalid ISO date in movements_file") from exc

        qty = parse_decimal_strict(row["cantidad"])
        if qty is None or qty < Decimal("0"):
            raise ValueError("Invalid or negative quantity in movements_file")

        if min_fecha is None or mov_date < min_fecha:
            min_fecha = mov_date
        if max_fecha is None or mov_date > max_fecha:
            max_fecha = mov_date

        if _norm_token_upper(tipo_raw) in mov_spec.outflow_movement_types:
            outflows[(hosp, bodega, sku)] += qty

    if min_fecha is None or max_fecha is None:
        raise ValueError("Movements file contains no valid dated rows")

    dias_observados = max(1, (max_fecha - min_fecha).days + 1)
    return dict(outflows), dias_observados, mov_spec.profile


def audit_kardex_fefo(
    kardex_file: Path,
    *,
    movements_file: Path | None = None,
    erp_profile: str = "auto",
) -> dict[str, Any]:
    """Compute Decimal FEFO conservation, expired quarantine, VEN stockouts, and lateral transfers."""
    kardex_path = Path(kardex_file)
    _, _, kardex_spec = resolve_file_profile(kardex_path, "kardex", erp_profile)
    _, headers, raw_rows = read_table_safe(
        kardex_path,
        structural_cols=None,
        allow_corporate_rut_in_cols=(),
    )
    rows = resolve_columns(
        headers,
        raw_rows,
        kardex_spec.alias_map,
        required=kardex_spec.required_cols,
    )

    mov_outflows: dict[tuple[str, str, str], Decimal] | None = None
    mov_window_days: int | None = None
    mov_profile: str | None = None
    if movements_file is not None:
        mov_outflows, mov_window_days, mov_profile = _load_movements_outflows(
            Path(movements_file),
            erp_profile=erp_profile,
        )

    by_group: dict[tuple[str, str, str], list[_ParsedLot]] = defaultdict(list)
    for row in rows:
        hosp = row["hospital_id"]
        bodega = row["bodega"]
        sku = row["sku"]
        lot_id = row["lot_id"]
        ven_raw = row["ven_class"]
        if not hosp or not bodega or not sku or not lot_id or not ven_raw:
            raise ValueError("Missing required identifier or VEN class in kardex_file")

        qty = parse_decimal_strict(row["quantity"])
        if qty is None or qty < Decimal("0"):
            raise ValueError(f"Invalid lot quantity in {lot_id}")

        dte = _parse_int_strict(row["days_to_expiry"])
        if dte is None:
            raise ValueError(f"Invalid days_to_expiry in {lot_id}")

        raw_cost = row.get("unit_cost_clp", "").strip()
        if raw_cost:
            unit_cost = parse_decimal_strict(raw_cost)
            if unit_cost is None or unit_cost < Decimal("0"):
                raise ValueError(f"Invalid unit_cost_clp in {lot_id}")
        else:
            unit_cost = Decimal("0")

        by_group[(hosp, bodega, sku)].append(
            _ParsedLot(
                lot_id=lot_id,
                ven_class=_norm_token_upper(ven_raw),
                qty=qty,
                dte=dte,
                unit_cost=unit_cost,
                raw_daily_demand=row.get("daily_demand", "").strip(),
            )
        )

    total_initial = Decimal("0")
    total_consumable = Decimal("0")
    total_at_risk = Decimal("0")
    total_at_risk_clp = Decimal("0")
    total_expired = Decimal("0")
    total_expired_clp = Decimal("0")
    alerts: list[dict[str, str]] = []
    sku_summaries: list[dict[str, str]] = []
    sku_dos_by_bodega: dict[str, list[tuple[str, str, Decimal]]] = defaultdict(list)
    movements_applied_skus = 0
    kardex_explicit_demand_skus = 0

    for (hosp, bodega, sku), lots in sorted(by_group.items()):
        lots_sorted = sorted(lots, key=lambda x: (x.dte, x.lot_id))
        ven = lots_sorted[0].ven_class
        if any(lot.ven_class != ven for lot in lots_sorted[1:]):
            raise ValueError(f"Inconsistent ven_class across lots for {sku}")

        non_blank_demands: list[Decimal] = []
        for lot in lots_sorted:
            if lot.raw_daily_demand:
                parsed_dd = parse_decimal_strict(lot.raw_daily_demand)
                if parsed_dd is None or parsed_dd < Decimal("0"):
                    raise ValueError(f"Invalid daily_demand for {sku}")
                non_blank_demands.append(parsed_dd)

        demand_from_movements = False
        group_outflow = Decimal("0")
        if non_blank_demands:
            first_dd = non_blank_demands[0]
            if any(dd != first_dd for dd in non_blank_demands[1:]):
                raise ValueError(f"Inconsistent daily_demand across lots for {sku}")
            daily_demand = first_dd
            kardex_explicit_demand_skus += 1
        else:
            if mov_outflows is None or mov_window_days is None:
                raise ValueError(
                    f"Missing daily_demand for {sku} and no movements_file provided"
                )
            group_outflow = mov_outflows.get((hosp, bodega, sku), Decimal("0"))
            daily_demand = (
                Decimal("0")
                if group_outflow == Decimal("0")
                else group_outflow / Decimal(mov_window_days)
            )
            demand_from_movements = True
            movements_applied_skus += 1

        sku_qty = sum((lot.qty for lot in lots_sorted), Decimal("0"))
        usable_qty = sum((lot.qty for lot in lots_sorted if lot.dte > 0), Decimal("0"))
        total_initial += sku_qty
        consumed_window = Decimal("0")
        sku_consumable = Decimal("0")
        sku_at_risk = Decimal("0")
        sku_expired = Decimal("0")

        for lot in lots_sorted:
            if lot.dte <= 0:
                consumable = Decimal("0")
                at_risk = Decimal("0")
                expired = lot.qty
                sku_expired += expired

                if expired > Decimal("0"):
                    exp_clp = (expired * lot.unit_cost).quantize(
                        Decimal("1"), rounding=ROUND_HALF_UP
                    )
                    total_expired_clp += exp_clp
                    alerts.append(
                        {
                            "hospital_id": hosp,
                            "bodega": bodega,
                            "sku": sku,
                            "ven_class": ven,
                            "lot_id": lot.lot_id,
                            "expired_units": str(expired),
                            "days_to_expiry": str(lot.dte),
                            "exposure_clp": str(exp_clp),
                            "alert": "EXPIRED_LOT_QUARANTINE",
                        }
                    )
                continue

            if daily_demand == Decimal("0"):
                consumable = Decimal("0")
            else:
                if demand_from_movements and mov_window_days is not None:
                    capacity = _normalize_unit_decimal(
                        (group_outflow * Decimal(lot.dte)) / Decimal(mov_window_days)
                    )
                else:
                    capacity = _normalize_unit_decimal(daily_demand * Decimal(lot.dte))
                consumable = min(lot.qty, max(Decimal("0"), capacity - consumed_window))
                consumed_window += consumable

            at_risk = lot.qty - consumable
            sku_consumable += consumable
            sku_at_risk += at_risk

            if at_risk > Decimal("0"):
                exp_clp = (at_risk * lot.unit_cost).quantize(
                    Decimal("1"), rounding=ROUND_HALF_UP
                )
                total_at_risk_clp += exp_clp
                alerts.append(
                    {
                        "hospital_id": hosp,
                        "bodega": bodega,
                        "sku": sku,
                        "ven_class": ven,
                        "lot_id": lot.lot_id,
                        "at_risk_units": str(at_risk),
                        "days_to_expiry": str(lot.dte),
                        "exposure_clp": str(exp_clp),
                        "alert": "EXPIRY_LATERAL_TRANSFER_CANDIDATE",
                    }
                )

        total_consumable += sku_consumable
        total_at_risk += sku_at_risk
        total_expired += sku_expired

        if usable_qty == Decimal("0"):
            dos = Decimal("0")
        elif daily_demand == Decimal("0"):
            dos = Decimal("999.00")
        elif demand_from_movements and mov_window_days is not None:
            dos = (usable_qty * Decimal(mov_window_days)) / group_outflow
        else:
            dos = usable_qty / daily_demand

        sku_dos_by_bodega[sku].append((hosp, bodega, dos))

        if ven == "VITAL" and dos < Decimal("7"):
            alerts.append(
                {
                    "hospital_id": hosp,
                    "bodega": bodega,
                    "sku": sku,
                    "ven_class": ven,
                    "days_of_supply": quantize_2(dos),
                    "alert": "STOCKOUT_IMMINENT_VITAL",
                }
            )
        sku_summaries.append(
            {
                "hospital_id": hosp,
                "bodega": bodega,
                "sku": sku,
                "ven_class": ven,
                "total_units": str(sku_qty),
                "consumable_before_expiry_units": str(sku_consumable),
                "at_risk_expiry_units": str(sku_at_risk),
                "expired_units": str(sku_expired),
                "days_of_supply": quantize_2(dos),
            }
        )

    lateral_matches: list[dict[str, str]] = []
    for a in alerts:
        if a["alert"] != "EXPIRY_LATERAL_TRANSFER_CANDIDATE":
            continue
        peers = [
            p
            for p in sku_dos_by_bodega[a["sku"]]
            if (p[0], p[1]) != (a["hospital_id"], a["bodega"]) and p[2] < Decimal("30")
        ]
        if peers:
            best_peer = min(peers, key=lambda x: (x[2], x[0], x[1]))
            lateral_matches.append(
                {
                    "sku": a["sku"],
                    "from_site": f"{a['hospital_id']}/{a['bodega']}",
                    "to_site": f"{best_peer[0]}/{best_peer[1]}",
                    "to_days_of_supply": quantize_2(best_peer[2]),
                    "at_risk_units": a["at_risk_units"],
                    "exposure_clp": a["exposure_clp"],
                }
            )

    delta = abs(total_initial - (total_consumable + total_at_risk + total_expired))
    conserved = delta == Decimal("0")
    if conserved:
        delta = Decimal("0")

    result: dict[str, Any] = {
        "schema": "valar-module-b2-kardex-fefo/1",
        "source_csv": kardex_path.name,
        "erp_profile_resolved": kardex_spec.profile,
        "lots_evaluated": len(rows),
        "kardex_explicit_demand_skus": kardex_explicit_demand_skus,
        "movements_applied_skus": movements_applied_skus,
        "total_initial_units": str(total_initial),
        "total_consumable_before_expiry_units": str(total_consumable),
        "total_at_risk_expiry_units": str(total_at_risk),
        "total_at_risk_exposure_clp": str(total_at_risk_clp),
        "total_expired_units": str(total_expired),
        "total_expired_exposure_clp": str(total_expired_clp),
        "conservation_delta": str(delta),
        "conserved": conserved,
        "alerts": alerts,
        "lateral_transfer_matches": lateral_matches,
        "sku_summaries": sku_summaries,
    }
    if movements_file is not None and mov_window_days is not None and mov_profile is not None:
        result["movements_source"] = Path(movements_file).name
        result["movements_erp_profile_resolved"] = mov_profile
        result["movements_window_days"] = mov_window_days

    assert_no_floats(result)
    assert_no_phi_or_samd(result)
    result["canonical_sha256"] = canonical_sha256(result)
    return result
