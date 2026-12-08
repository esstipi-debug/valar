"""Module B1: Clinical Procurement Segment & SKU/Supplier Pareto Audit."""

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

from .erp_profiles import resolve_file_profile
from .quarantine import QuarantineRecorder, classify_po_pareto_row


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


def _clp_int(val: Decimal) -> str:
    return str(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _fmt_native(val: Decimal) -> str:
    q2 = val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if q2 == val:
        return str(q2)
    return quantize_4(val)


def analyze_procurement_pareto(
    csv_path: Path,
    *,
    fx_rates: Mapping[str, Decimal] | None = None,
    erp_profile: str = "auto",
) -> dict[str, Any]:
    """Compute segment breakdown, SKU Pareto, supplier Pareto, and IT share with |Delta|=0."""
    fx_map = _validate_fx_rates(fx_rates)
    source_path = Path(csv_path)
    _, _, spec = resolve_file_profile(source_path, "po_pareto", erp_profile)
    _, headers, raw_table_rows = read_table_safe(
        source_path,
        structural_cols=spec.structural_cols,
        allow_corporate_rut_in_cols=spec.corporate_rut_cols,
    )
    rows = resolve_columns(headers, raw_table_rows, spec.alias_map, required=spec.required_cols)
    present_cols = (
        set(rows[0].keys())
        if rows
        else set(
            resolve_columns(headers, [{}], spec.alias_map, required=spec.required_cols)[0].keys()
        )
    )
    has_spend_cols = (
        "total_linea_neto" in present_cols
        or "monto_neto" in present_cols
        or (
            ("precio_neto" in present_cols or "precio_unitario" in present_cols)
            and "cantidad" in present_cols
        )
    )
    if not has_spend_cols:
        raise ValueError(
            "Missing required procurement amount columns: expected 'monto_neto' (or 'totalLineaNeto') "
            "or both 'precio_unitario' and 'cantidad'"
        )

    seg_spend: dict[str, Decimal] = defaultdict(Decimal)
    seg_lines: dict[str, int] = defaultdict(int)
    seg_names: dict[str, str] = {}
    sku_spend: dict[str, Decimal] = defaultdict(Decimal)
    supp_spend: dict[str, Decimal] = defaultdict(Decimal)

    currency_rows: dict[str, int] = defaultdict(int)
    currency_native_spend: dict[str, Decimal] = defaultdict(Decimal)
    currency_clp_spend: dict[str, Decimal] = defaultdict(Decimal)

    raw_rows = len(rows)
    clp_valid_rows = 0
    unconverted_foreign_currency_rows = 0
    quarantined_rows = 0
    recorder = QuarantineRecorder("po_pareto")
    it_software_spend = Decimal("0")
    it_software_lines = 0

    for row_index, row in enumerate(rows, start=1):
        amt_native = parse_decimal_strict(row.get("total_linea_neto") or row.get("monto_neto"))
        if amt_native is None or amt_native <= Decimal("0"):
            p = parse_decimal_strict(row.get("precio_neto") or row.get("precio_unitario"))
            q = parse_decimal_strict(row.get("cantidad"))
            amt_native = (
                (p * q)
                if (p is not None and q is not None and p > Decimal("0") and q > Decimal("0"))
                else None
            )
        if amt_native is None or amt_native <= Decimal("0"):
            quarantined_rows += 1
            reason, field = classify_po_pareto_row(row) or ("INVALID_AMOUNT", "monto_neto")
            recorder.record(row_index, reason, field)
            continue

        mon = _normalize_currency(row.get("moneda_item") or row.get("tipo_moneda") or row.get("moneda"))
        if mon == "CLP":
            amt_clp = amt_native
        elif mon in fx_map:
            amt_clp = amt_native * fx_map[mon]
        else:
            unconverted_foreign_currency_rows += 1
            currency_rows[mon] += 1
            currency_native_spend[mon] += amt_native
            continue

        clp_valid_rows += 1
        currency_rows[mon] += 1
        currency_native_spend[mon] += amt_native
        currency_clp_spend[mon] += amt_clp

        sku_key = row.get("codigo_onu") or row.get("sku") or "SIN_ONU"
        seg_raw = (row.get("segmento_onu") or "").strip()
        if len(seg_raw) >= 2 and seg_raw[:2].isdigit():
            seg = seg_raw[:2]
        elif len(sku_key) >= 2 and sku_key[:2].isdigit():
            seg = sku_key[:2]
        else:
            seg = "NA"

        seg_spend[seg] += amt_clp
        seg_lines[seg] += 1
        if seg not in seg_names:
            seg_names[seg] = row.get("rubro_n1") or ("NA" if seg == "NA" else f"Segment_{seg}")

        sku_spend[sku_key] += amt_clp
        raw_supp = row.get("nombre_proveedor") or row.get("proveedor") or "UNKNOWN"
        supp_key = hashlib.sha256(raw_supp.encode("utf-8")).hexdigest()[:16]
        supp_spend[supp_key] += amt_clp

        r2_low = (row.get("rubro_n2") or "").lower()
        r3_low = (row.get("rubro_n3") or "").lower()
        if seg == "43" or "software" in r2_low or "software" in r3_low:
            it_software_spend += amt_clp
            it_software_lines += 1

    total_clp = sum(seg_spend.values(), Decimal("0"))
    seg_delta = abs(sum(seg_spend.values(), Decimal("0")) - total_clp)
    sku_delta = abs(sum(sku_spend.values(), Decimal("0")) - total_clp)
    supp_delta = abs(sum(supp_spend.values(), Decimal("0")) - total_clp)
    currency_clp_delta = abs(sum(currency_clp_spend.values(), Decimal("0")) - total_clp)
    row_delta = abs((clp_valid_rows + unconverted_foreign_currency_rows + quarantined_rows) - raw_rows)

    def _pareto_curve(values_map: dict[str, Decimal], pcts: tuple[int, ...]) -> dict[str, str]:
        ordered = sorted(values_map.values(), reverse=True)
        n = len(ordered)
        out: dict[str, str] = {}
        for p in pcts:
            k = max(1, (n * p) // 100) if n > 0 else 0
            share = (
                (sum(ordered[:k], Decimal("0")) / total_clp * Decimal("100"))
                if total_clp > Decimal("0")
                else Decimal("0")
            )
            out[f"top_{p}pct"] = quantize_2(share)
            out[f"top_{p}pct_count"] = f"{k}/{n}"
        return out

    by_currency: dict[str, dict[str, str]] = {}
    for mon in sorted(currency_rows.keys()):
        is_converted = mon == "CLP" or mon in fx_map
        curr_entry: dict[str, str] = {
            "rows": str(currency_rows[mon]),
            "native_spend": _fmt_native(currency_native_spend[mon]),
            "status": "CONVERTED_TO_CLP" if is_converted else "UNCONVERTED_FOREIGN",
        }
        if is_converted:
            curr_entry["clp_spend"] = _clp_int(currency_clp_spend[mon])
            curr_entry["fx_rate"] = "1" if mon == "CLP" else str(fx_map[mon])
        by_currency[mon] = curr_entry

    top_segments: list[dict[str, Any]] = []
    for seg, amt in sorted(seg_spend.items(), key=lambda x: (-x[1], x[0]))[:8]:
        share = (amt / total_clp * Decimal("100")) if total_clp > Decimal("0") else Decimal("0")
        top_segments.append(
            {
                "segment": seg,
                "label": seg_names.get(seg, seg),
                "spend_clp": _clp_int(amt),
                "share_pct": quantize_2(share),
                "lines": seg_lines[seg],
            }
        )

    it_share = (it_software_spend / total_clp * Decimal("100")) if total_clp > Decimal("0") else Decimal("0")
    result: dict[str, Any] = {
        "schema": "valar-module-b1-procurement-pareto/1",
        "source_csv": source_path.name,
        "erp_profile_resolved": spec.profile,
        "raw_rows": raw_rows,
        "clp_valid_rows": clp_valid_rows,
        "unconverted_foreign_currency_rows": unconverted_foreign_currency_rows,
        "quarantined_rows": quarantined_rows,
        "quarantine_reasons": recorder.reasons_dict(),
        "quarantined_details": recorder.details_list(),
        "quarantined_details_truncated": recorder.truncated,
        "total_clp_spend": _clp_int(total_clp),
        "unique_skus": len(sku_spend),
        "unique_suppliers": len(supp_spend),
        "by_currency": by_currency,
        "top_segments": top_segments,
        "sku_pareto": _pareto_curve(sku_spend, (1, 5, 10, 20)),
        "supplier_pareto": _pareto_curve(supp_spend, (5, 10, 20)),
        "it_software_spend_clp": _clp_int(it_software_spend),
        "it_software_share_pct": quantize_2(it_share),
        "it_software_lines": it_software_lines,
        "conservation": {
            "segment_spend_delta": quantize_2(seg_delta),
            "sku_spend_delta": quantize_2(sku_delta),
            "row_accounting_delta": str(row_delta),
            "conserved": (
                seg_delta == Decimal("0")
                and sku_delta == Decimal("0")
                and supp_delta == Decimal("0")
                and currency_clp_delta == Decimal("0")
                and row_delta == 0
            ),
        },
    }
    assert_no_floats(result)
    assert_no_phi_or_samd(result)
    result["canonical_sha256"] = canonical_sha256(result)
    return result
