"""Module B1b: Off-Contract Price Dispersion & Box-vs-Unit Pack Mismatch Veto."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Mapping
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from valar.core import (
    assert_no_floats,
    assert_no_phi_or_samd,
    canonical_sha256,
    parse_decimal_strict,
    quantize_2,
    quantize_4,
    read_table_safe,
    resolve_columns,
)

from .erp_profiles import ProfileSpec, resolve_file_profile
from .quarantine import (
    QuarantineRecorder,
    classify_agreed_price_row,
    classify_po_dispersion_row,
)

_PACK_SUSPECT_BAND = Decimal("0.05")
_PACK_SUSPECT_LOW = Decimal("1") - _PACK_SUSPECT_BAND
_PACK_SUSPECT_HIGH = Decimal("1") + _PACK_SUSPECT_BAND
_PACK_SUSPECT_MULTIPLES: tuple[int, ...] = (2, 3, 4, 5, 6)


def _normalize_currency(raw: str | None) -> str:
    code = (raw or "").strip().upper()
    if not code:
        return "CLP"
    if code == "CLF":
        return "UF"
    return code


def _validate_fx_rates(fx_rates: Mapping[str, Decimal] | None) -> dict[str, Decimal]:
    if fx_rates is None:
        return {}
    if not isinstance(fx_rates, Mapping):
        raise ValueError("fx_rates must be a mapping of currency codes to finite positive Decimals")
    validated: dict[str, Decimal] = {}
    for raw_code, rate in fx_rates.items():
        if not isinstance(raw_code, str) or not raw_code.strip():
            raise ValueError("fx_rates keys must be non-empty currency code strings")
        code = _normalize_currency(raw_code)
        if isinstance(rate, bool) or not isinstance(rate, Decimal) or not rate.is_finite() or rate <= Decimal("0"):
            raise ValueError(f"Invalid fx_rate for currency '{code}': must be a finite positive Decimal")
        if code == "CLP" and rate != Decimal("1"):
            raise ValueError("Invalid fx_rate for currency 'CLP': must equal Decimal('1')")
        if code in validated and validated[code] != rate:
            raise ValueError(f"Conflicting fx_rates provided for currency '{code}'")
        validated[code] = rate
    return validated


def _validate_decimal_param(name: str, val: Decimal, *, min_exclusive: Decimal | None = None) -> Decimal:
    if isinstance(val, bool) or not isinstance(val, Decimal) or not val.is_finite():
        raise ValueError(f"Invalid {name}: must be a finite Decimal")
    if min_exclusive is not None:
        if val <= min_exclusive:
            raise ValueError(f"Invalid {name}: must be > {min_exclusive}")
    elif val < Decimal("0"):
        raise ValueError(f"Invalid {name}: must be >= 0")
    return val


def _supp_hash(raw: str) -> str:
    return hashlib.sha256((raw or "UNKNOWN").strip().encode("utf-8")).hexdigest()[:12]


def _clp_int(val: Decimal) -> str:
    return str(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _fmt_native(val: Decimal) -> str:
    q2 = val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if q2 == val:
        return str(q2)
    return quantize_4(val)


def _detect_pack_suspect(
    unit_p: Decimal,
    agreed_p: Decimal,
    tolerance_pct: Decimal,
) -> str | None:
    tol_factor = Decimal("1") + tolerance_pct
    outside_tol = (unit_p > agreed_p * tol_factor) or (unit_p * tol_factor < agreed_p)
    if not outside_tol:
        return None
    for k in _PACK_SUSPECT_MULTIPLES:
        kd = Decimal(k)
        if _PACK_SUSPECT_LOW * kd * agreed_p <= unit_p <= _PACK_SUSPECT_HIGH * kd * agreed_p:
            return f"{k}x"
        if _PACK_SUSPECT_LOW * agreed_p <= unit_p * kd <= _PACK_SUSPECT_HIGH * agreed_p:
            return f"1/{k}x"
    return None


def audit_price_dispersion(
    po_csv: Path,
    agreed_prices_csv: Path | None = None,
    *,
    fx_rates: Mapping[str, Decimal] | None = None,
    tolerance_pct: Decimal = Decimal("0.02"),
    pack_ratio_veto: Decimal = Decimal("8.0"),
    erp_profile: str = "auto",
) -> dict[str, Any]:
    """Audit PO unit prices against contract prices and cross-bodega dispersion with |Delta|=0."""
    fx_map = _validate_fx_rates(fx_rates)
    tol_pct = _validate_decimal_param("tolerance_pct", tolerance_pct)
    veto_ratio = _validate_decimal_param("pack_ratio_veto", pack_ratio_veto, min_exclusive=Decimal("1"))

    agreed_spec: ProfileSpec | None = None
    agreed_rec = QuarantineRecorder("agreed_prices")
    agreed_map: dict[tuple[str, str, str], Decimal] = {}
    agreed_sku_fallback: dict[tuple[str, str], Decimal] = {}
    if agreed_prices_csv is not None:
        agreed_path = Path(agreed_prices_csv)
        _, _, agreed_spec = resolve_file_profile(agreed_path, "agreed_prices", erp_profile)
        _, a_headers, a_raw_rows = read_table_safe(
            agreed_path,
            structural_cols=None,
            allow_corporate_rut_in_cols=agreed_spec.corporate_rut_cols,
        )
        arows = resolve_columns(
            a_headers,
            a_raw_rows,
            agreed_spec.alias_map,
            required=agreed_spec.required_cols,
        )
        for row_index, r in enumerate(arows, start=1):
            sku = (r.get("sku") or "").strip()
            p_native = parse_decimal_strict(r.get("precio_pactado"))
            if not sku or p_native is None or p_native <= Decimal("0"):
                reason, field = classify_agreed_price_row(r) or (
                    "INVALID_CONTRACT_PRICE",
                    "precio_pactado",
                )
                agreed_rec.record(row_index, reason, field)
                continue
            mon = _normalize_currency(r.get("moneda") or r.get("tipo_moneda"))
            if mon == "CLP":
                target_curr = "CLP"
                stored_price = p_native
            elif mon in fx_map:
                target_curr = "CLP"
                stored_price = p_native * fx_map[mon]
            else:
                target_curr = mon
                stored_price = p_native

            prov_raw = (r.get("nombre_proveedor") or r.get("proveedor") or "").strip()
            if prov_raw and prov_raw != "*":
                agreed_map[(sku, _supp_hash(prov_raw), target_curr)] = stored_price
            else:
                agreed_sku_fallback[(sku, target_curr)] = stored_price

    po_path = Path(po_csv)
    _, _, po_spec = resolve_file_profile(po_path, "po_dispersion", erp_profile)
    _, po_headers, raw_po_rows = read_table_safe(
        po_path,
        structural_cols=None,
        allow_corporate_rut_in_cols=po_spec.corporate_rut_cols,
    )
    rows = resolve_columns(
        po_headers,
        raw_po_rows,
        po_spec.alias_map,
        required=po_spec.required_cols,
    )
    present_cols = (
        set(rows[0].keys())
        if rows
        else set(
            resolve_columns(
                po_headers,
                [{}],
                po_spec.alias_map,
                required=po_spec.required_cols,
            )[0].keys()
        )
    )
    if "sku" not in present_cols and "codigo_onu" not in present_cols:
        raise ValueError("Missing required column: 'sku' (or 'codigoProductoONU')")
    if not any(
        c in present_cols
        for c in ("precio_unitario", "precio_neto", "monto_neto", "total_linea_neto")
    ):
        raise ValueError("Missing required price/amount column: expected 'precio_unitario' or 'monto_neto'")

    raw_rows = len(rows)
    valid_rows = 0
    quarantined_rows = 0
    po_recorder = QuarantineRecorder("po_dispersion")

    within_tol_count = 0
    off_contract_count = 0
    pack_suspect_count = 0
    pack_vetoed_count = 0
    no_ref_count = 0
    unconverted_foreign_count = 0

    total_valid_clp = Decimal("0")
    within_tol_clp = Decimal("0")
    off_contract_clp = Decimal("0")
    pack_suspect_clp = Decimal("0")
    pack_vetoed_clp = Decimal("0")
    no_ref_clp = Decimal("0")
    total_overprice_clp = Decimal("0")
    suspect_pack_overprice_clp = Decimal("0")

    currency_lines: dict[str, int] = defaultdict(int)
    currency_native_total: dict[str, Decimal] = defaultdict(Decimal)
    currency_clp_total: dict[str, Decimal] = defaultdict(Decimal)
    native_within_tol: dict[str, int] = defaultdict(int)
    native_off_contract: dict[str, int] = defaultdict(int)
    native_pack_suspect: dict[str, int] = defaultdict(int)
    native_pack_vetoed: dict[str, int] = defaultdict(int)
    native_no_ref: dict[str, int] = defaultdict(int)
    native_overprice: dict[str, Decimal] = defaultdict(Decimal)
    native_suspect_overprice: dict[str, Decimal] = defaultdict(Decimal)

    off_contract_alerts: list[dict[str, str]] = []
    pack_suspect_alerts: list[dict[str, str]] = []
    pack_veto_alerts: list[dict[str, str]] = []
    sku_bodega_prices: dict[tuple[str, str], list[tuple[str, Decimal, Decimal]]] = defaultdict(list)

    tol_factor = Decimal("1") + tol_pct

    for row_index, r in enumerate(rows, start=1):
        mon = _normalize_currency(r.get("moneda_item") or r.get("tipo_moneda") or r.get("moneda"))
        qty = parse_decimal_strict(r.get("cantidad"))
        unit_p_native = parse_decimal_strict(r.get("precio_unitario") or r.get("precio_neto"))
        line_amt_native = parse_decimal_strict(r.get("monto_neto") or r.get("total_linea_neto"))
        sku = (r.get("sku") or r.get("codigo_onu") or "").strip()
        if not sku or qty is None or qty <= Decimal("0"):
            quarantined_rows += 1
            reason, field = classify_po_dispersion_row(r) or (
                "MISSING_SKU" if not sku else "INVALID_QTY",
                "sku" if not sku else "cantidad",
            )
            po_recorder.record(row_index, reason, field)
            continue
        if unit_p_native is None or unit_p_native <= Decimal("0"):
            if line_amt_native is not None and line_amt_native > Decimal("0"):
                unit_p_native = line_amt_native / qty
            else:
                quarantined_rows += 1
                reason, field = classify_po_dispersion_row(r) or (
                    "INVALID_PRICE",
                    "precio_unitario",
                )
                po_recorder.record(row_index, reason, field)
                continue
        if line_amt_native is None or line_amt_native <= Decimal("0"):
            line_amt_native = unit_p_native * qty

        valid_rows += 1
        currency_lines[mon] += 1
        currency_native_total[mon] += line_amt_native
        shash = _supp_hash(r.get("nombre_proveedor") or r.get("proveedor") or "")
        bodega = r.get("bodega") or "CENTRAL"

        if mon == "CLP" or mon in fx_map:
            rate = Decimal("1") if mon == "CLP" else fx_map[mon]
            unit_p = unit_p_native * rate
            line_amt = line_amt_native * rate
            total_valid_clp += line_amt
            currency_clp_total[mon] += line_amt

            agreed_p = agreed_map.get((sku, shash, "CLP"))
            if agreed_p is None:
                agreed_p = agreed_sku_fallback.get((sku, "CLP"))

            if agreed_p is None:
                no_ref_count += 1
                no_ref_clp += line_amt
                sku_bodega_prices[(sku, "CLP")].append((bodega, unit_p, line_amt))
                continue

            ratio = unit_p / agreed_p
            if unit_p >= agreed_p * veto_ratio or unit_p * veto_ratio <= agreed_p:
                pack_vetoed_count += 1
                pack_vetoed_clp += line_amt
                pack_veto_alerts.append(
                    {
                        "orden_compra": r.get("orden_compra", ""),
                        "sku": sku,
                        "bodega": bodega,
                        "unit_price_clp": quantize_2(unit_p),
                        "agreed_price_clp": quantize_2(agreed_p),
                        "ratio": quantize_2(ratio),
                        "alert": "PACK_MISMATCH_VETO",
                    }
                )
                continue

            suspect_factor = _detect_pack_suspect(unit_p, agreed_p, tol_pct)
            if suspect_factor is not None:
                pack_suspect_count += 1
                pack_suspect_clp += line_amt
                suspect_over = max(Decimal("0"), (unit_p - agreed_p) * qty)
                suspect_pack_overprice_clp += suspect_over
                pack_suspect_alerts.append(
                    {
                        "orden_compra": r.get("orden_compra", ""),
                        "sku": sku,
                        "bodega": bodega,
                        "qty": str(qty),
                        "unit_price_clp": quantize_2(unit_p),
                        "agreed_price_clp": quantize_2(agreed_p),
                        "ratio": quantize_2(ratio),
                        "suspected_pack_factor": suspect_factor,
                        "suspect_overprice_clp": _clp_int(suspect_over),
                        "alert": "PACK_MISMATCH_SUSPECT",
                    }
                )
                continue

            sku_bodega_prices[(sku, "CLP")].append((bodega, unit_p, line_amt))
            if unit_p > agreed_p * tol_factor:
                off_contract_count += 1
                off_contract_clp += line_amt
                over = (unit_p - agreed_p) * qty
                total_overprice_clp += over
                off_contract_alerts.append(
                    {
                        "orden_compra": r.get("orden_compra", ""),
                        "sku": sku,
                        "bodega": bodega,
                        "qty": str(qty),
                        "unit_price_clp": quantize_2(unit_p),
                        "agreed_price_clp": quantize_2(agreed_p),
                        "overprice_clp": _clp_int(over),
                        "alert": "OFF_CONTRACT_OVERPRICE",
                    }
                )
            else:
                within_tol_count += 1
                within_tol_clp += line_amt
        else:
            unconverted_foreign_count += 1
            agreed_native = agreed_map.get((sku, shash, mon))
            if agreed_native is None:
                agreed_native = agreed_sku_fallback.get((sku, mon))

            if agreed_native is None:
                native_no_ref[mon] += 1
                sku_bodega_prices[(sku, mon)].append((bodega, unit_p_native, line_amt_native))
                continue

            if unit_p_native >= agreed_native * veto_ratio or unit_p_native * veto_ratio <= agreed_native:
                native_pack_vetoed[mon] += 1
                continue

            suspect_factor = _detect_pack_suspect(unit_p_native, agreed_native, tol_pct)
            if suspect_factor is not None:
                native_pack_suspect[mon] += 1
                native_suspect_overprice[mon] += max(Decimal("0"), (unit_p_native - agreed_native) * qty)
                continue

            sku_bodega_prices[(sku, mon)].append((bodega, unit_p_native, line_amt_native))
            if unit_p_native > agreed_native * tol_factor:
                native_off_contract[mon] += 1
                native_overprice[mon] += (unit_p_native - agreed_native) * qty
            else:
                native_within_tol[mon] += 1

    dispersion_alerts: list[dict[str, str]] = []
    for (sku, currency), obs in sorted(sku_bodega_prices.items()):
        distinct_bodegas = {x[0] for x in obs}
        if len(distinct_bodegas) < 2:
            continue
        prices = [x[1] for x in obs]
        p_min, p_max = min(prices), max(prices)
        if p_min > Decimal("0") and ((p_max - p_min) / p_min) > tol_pct:
            alert_item: dict[str, str] = {
                "sku": sku,
                "currency": currency,
                "bodegas_count": str(len(distinct_bodegas)),
                "min_unit_price": _fmt_native(p_min),
                "max_unit_price": _fmt_native(p_max),
                "spread_pct": quantize_2((p_max - p_min) / p_min * Decimal("100")),
                "alert": "CROSS_BODEGA_PRICE_DISPERSION",
            }
            if currency == "CLP":
                alert_item["min_unit_price_clp"] = quantize_2(p_min)
                alert_item["max_unit_price_clp"] = quantize_2(p_max)
            dispersion_alerts.append(alert_item)

    by_currency: dict[str, dict[str, Any]] = {}
    for mon in sorted(currency_lines.keys()):
        if mon == "CLP" or mon in fx_map:
            by_currency[mon] = {
                "status": "CONVERTED_TO_CLP",
                "lines": currency_lines[mon],
                "native_total": _fmt_native(currency_native_total[mon]),
                "clp_total": _clp_int(currency_clp_total[mon]),
                "fx_rate": "1" if mon == "CLP" else str(fx_map[mon]),
            }
        else:
            by_currency[mon] = {
                "status": "UNCONVERTED_FOREIGN",
                "lines": currency_lines[mon],
                "native_total": _fmt_native(currency_native_total[mon]),
                "within_tolerance_lines": native_within_tol[mon],
                "off_contract_overprice_lines": native_off_contract[mon],
                "pack_suspect_lines": native_pack_suspect[mon],
                "pack_vetoed_lines": native_pack_vetoed[mon],
                "no_contract_ref_lines": native_no_ref[mon],
                "native_off_contract_overprice": _fmt_native(native_overprice[mon]),
                "native_suspect_pack_overprice": _fmt_native(native_suspect_overprice[mon]),
            }

    bucket_row_sum = (
        within_tol_count
        + off_contract_count
        + pack_suspect_count
        + pack_vetoed_count
        + no_ref_count
        + unconverted_foreign_count
    )
    bucket_clp_sum = within_tol_clp + off_contract_clp + pack_suspect_clp + pack_vetoed_clp + no_ref_clp
    row_delta = abs(bucket_row_sum - valid_rows) + abs((valid_rows + quarantined_rows) - raw_rows)
    clp_delta = abs(bucket_clp_sum - total_valid_clp)

    result: dict[str, Any] = {
        "schema": "valar-module-b1b-price-dispersion/1",
        "source_csv": po_path.name,
        "erp_profile_resolved": po_spec.profile,
    }
    if agreed_spec is not None:
        result["agreed_prices_erp_profile_resolved"] = agreed_spec.profile
    result.update(
        {
            "raw_rows": raw_rows,
            "valid_po_lines": valid_rows,
            "quarantined_rows": quarantined_rows,
            "quarantine_reasons": po_recorder.reasons_dict(),
            "quarantined_details": po_recorder.details_list(),
            "quarantined_details_truncated": po_recorder.truncated,
            "agreed_prices_quarantined_rows": agreed_rec.total,
            "agreed_prices_quarantine_reasons": agreed_rec.reasons_dict(),
            "agreed_prices_quarantined_details": agreed_rec.details_list(),
            "agreed_prices_quarantined_details_truncated": agreed_rec.truncated,
            "total_valid_clp": _clp_int(total_valid_clp),
            "buckets": {
                "within_tolerance_lines": within_tol_count,
                "off_contract_overprice_lines": off_contract_count,
                "pack_suspect_lines": pack_suspect_count,
                "pack_vetoed_lines": pack_vetoed_count,
                "no_contract_ref_lines": no_ref_count,
                "unconverted_foreign_currency_lines": unconverted_foreign_count,
            },
            "total_off_contract_overprice_clp": _clp_int(total_overprice_clp),
            "suspect_pack_overprice_clp": _clp_int(suspect_pack_overprice_clp),
            "by_currency": by_currency,
            "off_contract_alerts": off_contract_alerts,
            "pack_suspect_alerts": pack_suspect_alerts,
            "pack_veto_alerts": pack_veto_alerts,
            "cross_bodega_dispersion_alerts": dispersion_alerts,
            "conservation": {
                "row_accounting_delta": str(row_delta),
                "clp_bucket_delta": quantize_2(clp_delta),
                "conserved": row_delta == 0 and clp_delta == Decimal("0"),
            },
        }
    )
    assert_no_floats(result)
    assert_no_phi_or_samd(result)
    result["canonical_sha256"] = canonical_sha256(result)
    return result
