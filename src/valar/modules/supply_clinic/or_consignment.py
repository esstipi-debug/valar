"""Module B3: OR Consignment & High-Cost Surgical Supply 3-Way Match (Zero PHI)."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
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

from .erp_profiles import ProfileSpec, resolve_file_profile
from .quarantine import (
    QuarantineRecorder,
    classify_account_charges_row,
    classify_agreed_price_row,
    classify_consignment_1way_row,
    classify_or_usage_row,
    classify_vendor_invoice_row,
    merge_quarantine_details,
    merge_quarantine_reasons,
)


@dataclass
class _CurrencyAccumulator:
    rows: int = 0
    unconverted_rows: int = 0
    vendor_invoiced_native: Decimal = Decimal("0")
    vendor_invoiced_clp: Decimal = Decimal("0")


@dataclass
class _OrUsageAggregate:
    qty_used: Decimal = Decimal("0")
    pabellon: str = ""
    supplier_hash: str = ""
    contract_price_clp: Decimal | None = None


@dataclass
class _AccountChargesAggregate:
    qty_billed: Decimal = Decimal("0")
    pabellon: str = ""


@dataclass(frozen=True)
class _InvoiceLine:
    idx: int
    invoice_id: str
    invoice_date: str
    pabellon: str
    supplier_hash: str
    qty: Decimal
    unit_price_clp: Decimal
    contract_price_clp: Decimal | None


def _clp_int(val: Decimal) -> str:
    return str(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _supp_hash(raw: str) -> str:
    return hashlib.sha256((raw or "UNKNOWN").strip().encode("utf-8")).hexdigest()[:12]


def _norm_currency(raw: str | None) -> str:
    cur = (raw or "").strip().upper()
    if not cur:
        return "CLP"
    if cur == "CLF":
        return "UF"
    return cur


def _norm_pabellon(raw: str | None) -> str:
    pab = (raw or "").strip()
    return pab if pab else "SIN_PABELLON"


def _validate_fx_rates(fx_rates: Mapping[str, Decimal] | None) -> dict[str, Decimal]:
    normalized: dict[str, Decimal] = {}
    if fx_rates is None:
        return normalized
    if not isinstance(fx_rates, Mapping):
        raise ValueError("fx_rates must be a mapping of currency codes to finite positive Decimals")
    for raw_key, rate in fx_rates.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise ValueError("Invalid currency key in fx_rates")
        key = _norm_currency(raw_key)
        if (
            isinstance(rate, bool)
            or not isinstance(rate, Decimal)
            or not rate.is_finite()
            or rate <= Decimal("0")
        ):
            raise ValueError(f"Invalid fx_rate for currency '{key}': must be a finite Decimal > 0")
        if key == "CLP" and rate != Decimal("1"):
            raise ValueError("Invalid fx_rate for currency 'CLP': must equal Decimal('1')")
        prev = normalized.get(key)
        if prev is not None and prev != rate:
            raise ValueError(f"Conflicting fx_rates entries for currency '{key}'")
        normalized[key] = rate
    return normalized


def _validate_tolerance_pct(tolerance_pct: Decimal) -> Decimal:
    if (
        isinstance(tolerance_pct, bool)
        or not isinstance(tolerance_pct, Decimal)
        or not tolerance_pct.is_finite()
        or tolerance_pct < Decimal("0")
    ):
        raise ValueError("tolerance_pct must be a finite Decimal >= 0")
    return tolerance_pct


def _convert_to_clp(amount: Decimal, currency: str, rates: Mapping[str, Decimal]) -> Decimal | None:
    if currency == "CLP":
        return amount
    rate = rates.get(currency)
    if rate is None:
        return None
    return amount * rate


def _parse_optional_contract_price(raw: str | None) -> tuple[bool, Decimal | None]:
    """Parse optional contract unit price.

    Returns (is_valid, price_or_none):
    - blank or ``0`` -> ``(True, None)`` (triggers MISSING_CONTRACT_PRICE / no_contract_ref bucket)
    - positive finite Decimal -> ``(True, Decimal)``
    - negative or non-numeric non-blank string -> ``(False, None)`` (quarantine row)
    """
    s = (raw or "").strip()
    if not s:
        return True, None
    parsed = parse_decimal_strict(s)
    if parsed is None or parsed < Decimal("0"):
        return False, None
    if parsed == Decimal("0"):
        return True, None
    return True, parsed


def _format_by_currency(acc: Mapping[str, _CurrencyAccumulator]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for cur in sorted(acc):
        stats = acc[cur]
        out[cur] = {
            "rows": str(stats.rows),
            "unconverted_rows": str(stats.unconverted_rows),
            "converted_to_clp": "true" if stats.unconverted_rows == 0 else "false",
            "vendor_invoiced_native": quantize_2(stats.vendor_invoiced_native),
            "vendor_invoiced_clp": _clp_int(stats.vendor_invoiced_clp),
        }
    return out


def _lookup_agreed_clp(
    sku: str,
    supplier_hashes: tuple[str, ...],
    agreed_map: Mapping[tuple[str, str, str], Decimal],
    agreed_sku_fallback: Mapping[tuple[str, str], Decimal],
) -> Decimal | None:
    for shash in supplier_hashes:
        if shash:
            found = agreed_map.get((sku, shash, "CLP"))
            if found is not None:
                return found
    return agreed_sku_fallback.get((sku, "CLP"))


def audit_or_consignment(
    consignment_file: Path,
    *,
    fx_rates: Mapping[str, Decimal] | None = None,
    tolerance_pct: Decimal = Decimal("0.02"),
    erp_profile: str = "auto",
) -> dict[str, Any]:
    """Perform 3-way match on consolidated OR consignment table with |Delta|=0 and 100% PHI scan."""
    rates = _validate_fx_rates(fx_rates)
    tol = _validate_tolerance_pct(tolerance_pct)

    source_path = Path(consignment_file)
    _, _, spec = resolve_file_profile(
        source_path,
        "consignment_1way",
        erp_profile,
    )
    _, headers, raw_table_rows = read_table_safe(
        source_path,
        structural_cols=None,
        allow_corporate_rut_in_cols=(),
    )
    rows = resolve_columns(
        headers,
        raw_table_rows,
        spec.alias_map,
        required=spec.required_cols,
    )

    raw_rows = len(rows)
    valid_rows = 0
    quarantine_rec = QuarantineRecorder("consignment_1way")
    unconverted_foreign_currency_rows = 0

    total_vendor_invoiced = Decimal("0")
    authorized_contract_val = Decimal("0")
    total_overcharge = Decimal("0")
    total_minor_or_discount = Decimal("0")
    total_phantom_vendor = Decimal("0")
    total_no_contract_ref_invoiced = Decimal("0")
    total_unbilled_capture_leak = Decimal("0")

    by_currency_acc: dict[str, _CurrencyAccumulator] = defaultdict(_CurrencyAccumulator)
    alerts: list[dict[str, str]] = []
    unlogged_bill_or_gap_alerts: list[dict[str, str]] = []

    for row_index, r in enumerate(rows, start=1):
        quarantine_hit = classify_consignment_1way_row(r)
        if quarantine_hit is not None:
            quarantine_rec.record(row_index, quarantine_hit[0], quarantine_hit[1])
            continue

        case_id = (r.get("case_id_anon") or "").strip()
        sku = (r.get("sku") or "").strip()
        pabellon = _norm_pabellon(r.get("pabellon"))
        mon = _norm_currency(r.get("moneda") or r.get("tipo_moneda"))

        q_used = parse_decimal_strict(r.get("qty_used_or"))
        q_acct = parse_decimal_strict(r.get("qty_billed_patient_account"))
        q_inv = parse_decimal_strict(r.get("qty_invoiced_vendor"))
        p_inv_raw = parse_decimal_strict(r.get("invoiced_unit_price_clp"))
        p_contract_ok, p_contract_raw = _parse_optional_contract_price(r.get("contract_unit_price_clp"))

        if (
            q_used is None
            or q_acct is None
            or q_inv is None
            or p_inv_raw is None
            or not p_contract_ok
        ):  # pragma: no cover - guaranteed valid by classify_consignment_1way_row
            quarantine_rec.record(row_index, "INVALID_QTY", "qty_used_or")
            continue

        p_inv = _convert_to_clp(p_inv_raw, mon, rates)
        cur_stats = by_currency_acc[mon]
        if p_inv is None:
            unconverted_foreign_currency_rows += 1
            cur_stats.rows += 1
            cur_stats.unconverted_rows += 1
            cur_stats.vendor_invoiced_native += q_inv * p_inv_raw
            continue

        p_contract: Decimal | None = None
        if p_contract_raw is not None:
            p_contract = _convert_to_clp(p_contract_raw, mon, rates)

        valid_rows += 1
        line_invoiced = q_inv * p_inv
        total_vendor_invoiced += line_invoiced

        cur_stats.rows += 1
        cur_stats.vendor_invoiced_native += q_inv * p_inv_raw
        cur_stats.vendor_invoiced_clp += line_invoiced

        missing_contract_needed = False
        no_ref_line_clp = Decimal("0")

        # 1. Patient-account capture checks: leakage vs isolated unlogged OR gap
        if q_used > q_acct:
            if p_contract is not None:
                leak = (q_used - q_acct) * p_contract
            else:
                leak = Decimal("0")
                missing_contract_needed = True
            total_unbilled_capture_leak += leak
            alerts.append(
                {
                    "case_id_anon": case_id,
                    "pabellon": pabellon,
                    "sku": sku,
                    "qty_used_or": str(q_used),
                    "qty_billed_account": str(q_acct),
                    "unbilled_leakage_clp": _clp_int(leak),
                    "alert": "UNBILLED_OR_CONSUMPTION",
                }
            )
        elif q_acct > q_used:
            unlogged_bill_or_gap_alerts.append(
                {
                    "case_id_anon": case_id,
                    "pabellon": pabellon,
                    "sku": sku,
                    "qty_used_or": str(q_used),
                    "qty_billed_account": str(q_acct),
                    "unlogged_or_gap_qty": str(q_acct - q_used),
                    "alert": "UNLOGGED_BILL_OR_GAP",
                }
            )

        # 2. Exact algebraic decomposition of vendor invoice (|Delta|=0)
        used_billed_qty = min(q_inv, q_used)
        phantom_qty = q_inv - used_billed_qty
        phantom_clp = phantom_qty * p_inv
        total_phantom_vendor += phantom_clp

        if phantom_qty > Decimal("0"):
            alerts.append(
                {
                    "case_id_anon": case_id,
                    "pabellon": pabellon,
                    "sku": sku,
                    "qty_used_or": str(q_used),
                    "qty_invoiced_vendor": str(q_inv),
                    "phantom_billed_clp": _clp_int(phantom_clp),
                    "alert": "PHANTOM_VENDOR_INVOICE",
                }
            )

        if used_billed_qty > Decimal("0"):
            if p_contract is None:
                no_ref_line_clp = used_billed_qty * p_inv
                total_no_contract_ref_invoiced += no_ref_line_clp
                missing_contract_needed = True
            else:
                auth_clp = used_billed_qty * p_contract
                price_var_clp = used_billed_qty * (p_inv - p_contract)
                authorized_contract_val += auth_clp
                if p_inv > p_contract * (Decimal("1") + tol):
                    total_overcharge += price_var_clp
                    alerts.append(
                        {
                            "case_id_anon": case_id,
                            "pabellon": pabellon,
                            "sku": sku,
                            "contract_unit_price_clp": quantize_2(p_contract),
                            "invoiced_unit_price_clp": quantize_2(p_inv),
                            "overcharge_clp": _clp_int(price_var_clp),
                            "alert": "CONSIGNMENT_INVOICE_OVERCHARGE",
                        }
                    )
                else:
                    total_minor_or_discount += price_var_clp

        if missing_contract_needed:
            alerts.append(
                {
                    "case_id_anon": case_id,
                    "pabellon": pabellon,
                    "sku": sku,
                    "no_contract_ref_invoiced_clp": _clp_int(no_ref_line_clp),
                    "alert": "MISSING_CONTRACT_PRICE",
                }
            )

    quarantined_rows = quarantine_rec.total
    reconstructed_invoiced = (
        authorized_contract_val
        + total_overcharge
        + total_minor_or_discount
        + total_phantom_vendor
        + total_no_contract_ref_invoiced
    )
    invoice_delta = abs(total_vendor_invoiced - reconstructed_invoiced)
    row_delta = abs((valid_rows + unconverted_foreign_currency_rows + quarantined_rows) - raw_rows)
    recoverable_total = total_unbilled_capture_leak + total_overcharge + total_phantom_vendor

    result: dict[str, Any] = {
        "schema": "valar-module-b3-or-consignment/1",
        "mode": "consolidated_1way",
        "source_csv": source_path.name,
        "source_file": source_path.name,
        "erp_profile_resolved": spec.profile,
        "raw_rows": raw_rows,
        "valid_rows": valid_rows,
        "quarantined_rows": quarantined_rows,
        "quarantine_reasons": quarantine_rec.reasons_dict(),
        "quarantined_details": quarantine_rec.details_list(),
        "quarantined_details_truncated": quarantine_rec.truncated,
        "unconverted_foreign_currency_rows": unconverted_foreign_currency_rows,
        "by_currency": _format_by_currency(by_currency_acc),
        "total_vendor_invoiced_clp": _clp_int(total_vendor_invoiced),
        "authorized_contract_value_clp": _clp_int(authorized_contract_val),
        "vendor_overcharge_clp": _clp_int(total_overcharge),
        "phantom_vendor_billed_clp": _clp_int(total_phantom_vendor),
        "minor_or_discount_variance_clp": _clp_int(total_minor_or_discount),
        "no_contract_ref_invoiced_clp": _clp_int(total_no_contract_ref_invoiced),
        "unbilled_or_capture_leakage_clp": _clp_int(total_unbilled_capture_leak),
        "total_recoverable_or_exposure_clp": _clp_int(recoverable_total),
        "alerts": alerts,
        "unlogged_bill_or_gap_count": len(unlogged_bill_or_gap_alerts),
        "unlogged_bill_or_gap_alerts": unlogged_bill_or_gap_alerts,
        "conservation": {
            "vendor_invoice_delta": quantize_2(invoice_delta),
            "row_accounting_delta": str(row_delta),
            "conserved": invoice_delta == Decimal("0") and row_delta == 0,
        },
    }
    assert_no_floats(result)
    assert_no_phi_or_samd(result)
    result["canonical_sha256"] = canonical_sha256(result)
    return result


def audit_or_consignment_3way(
    or_usage_file: Path,
    account_charges_file: Path,
    vendor_invoices_file: Path,
    agreed_prices_file: Path | None = None,
    *,
    fx_rates: Mapping[str, Decimal] | None = None,
    tolerance_pct: Decimal = Decimal("0.02"),
    erp_profile: str = "auto",
) -> dict[str, Any]:
    """Perform deterministic 3-way OR consignment reconciliation across 3 separate ERP exports (|Delta|=0)."""
    rates = _validate_fx_rates(fx_rates)
    tol = _validate_tolerance_pct(tolerance_pct)

    or_path = Path(or_usage_file)
    acct_path = Path(account_charges_file)
    inv_path = Path(vendor_invoices_file)
    agreed_path = Path(agreed_prices_file) if agreed_prices_file is not None else None

    # 0. Optional agreed prices catalog (corporate RUT allowed in profile vendor cols only, hashed immediately)
    agreed_map: dict[tuple[str, str, str], Decimal] = {}
    agreed_sku_fallback: dict[tuple[str, str], Decimal] = {}
    agreed_accounting: dict[str, Any] | None = None
    agreed_spec: ProfileSpec | None = None
    agreed_row_delta = 0

    if agreed_path is not None:
        _, _, agreed_spec = resolve_file_profile(
            agreed_path,
            "agreed_prices",
            erp_profile,
        )
        _, a_headers, a_raw_table = read_table_safe(
            agreed_path,
            structural_cols=None,
            allow_corporate_rut_in_cols=agreed_spec.corporate_rut_cols,
        )
        a_rows = resolve_columns(
            a_headers,
            a_raw_table,
            agreed_spec.alias_map,
            required=agreed_spec.required_cols,
        )
        a_raw = len(a_rows)
        a_valid = 0
        agreed_rec = QuarantineRecorder("agreed_prices")
        a_unconverted = 0
        for row_index, r in enumerate(a_rows, start=1):
            quarantine_hit = classify_agreed_price_row(r)
            if quarantine_hit is not None:
                agreed_rec.record(row_index, quarantine_hit[0], quarantine_hit[1])
                continue
            sku = (r.get("sku") or "").strip()
            p_raw = parse_decimal_strict(r.get("precio_pactado"))
            if p_raw is None:  # pragma: no cover - guaranteed valid by classify_agreed_price_row
                agreed_rec.record(row_index, "INVALID_CONTRACT_PRICE", "precio_pactado")
                continue
            mon = _norm_currency(r.get("moneda") or r.get("tipo_moneda"))
            p_clp = _convert_to_clp(p_raw, mon, rates)
            prov_raw = (r.get("nombre_proveedor") or r.get("proveedor") or "").strip()
            if p_clp is not None:
                a_valid += 1
                if prov_raw and prov_raw != "*":
                    agreed_map[(sku, _supp_hash(prov_raw), "CLP")] = p_clp
                else:
                    agreed_sku_fallback[(sku, "CLP")] = p_clp
            else:
                a_unconverted += 1
                if prov_raw and prov_raw != "*":
                    agreed_map[(sku, _supp_hash(prov_raw), mon)] = p_raw
                else:
                    agreed_sku_fallback[(sku, mon)] = p_raw
        a_quarantined = agreed_rec.total
        agreed_row_delta = abs((a_valid + a_unconverted + a_quarantined) - a_raw)
        agreed_accounting = {
            "erp_profile_resolved": agreed_spec.profile,
            "raw_rows": a_raw,
            "valid_rows": a_valid,
            "quarantined_rows": a_quarantined,
            "quarantine_reasons": agreed_rec.reasons_dict(),
            "quarantined_details": agreed_rec.details_list(),
            "quarantined_details_truncated": agreed_rec.truncated,
            "unconverted_foreign_currency_rows": a_unconverted,
            "row_accounting_delta": str(agreed_row_delta),
        }

    # 1. Read OR usage table (100% PHI scan, zero RUT exception)
    _, _, or_spec = resolve_file_profile(
        or_path,
        "or_usage",
        erp_profile,
    )
    _, or_headers, or_raw_table = read_table_safe(
        or_path,
        structural_cols=None,
        allow_corporate_rut_in_cols=(),
    )
    or_rows = resolve_columns(
        or_headers,
        or_raw_table,
        or_spec.alias_map,
        required=or_spec.required_cols,
    )
    or_raw = len(or_rows)
    or_valid = 0
    or_rec = QuarantineRecorder("or_usage")
    or_unconverted = 0
    or_usage_by_key: dict[tuple[str, str], _OrUsageAggregate] = {}

    for row_index, r in enumerate(or_rows, start=1):
        quarantine_hit = classify_or_usage_row(r)
        if quarantine_hit is not None:
            or_rec.record(row_index, quarantine_hit[0], quarantine_hit[1])
            continue
        case_id = (r.get("case_id_anon") or "").strip()
        sku = (r.get("sku") or "").strip()
        q_used = parse_decimal_strict(r.get("qty_used_or"))
        p_c_ok, p_c_raw = _parse_optional_contract_price(r.get("contract_unit_price_clp"))
        if q_used is None or not p_c_ok:  # pragma: no cover - guaranteed valid by classify_or_usage_row
            or_rec.record(row_index, "INVALID_QTY", "qty_used_or")
            continue
        mon = _norm_currency(r.get("moneda") or r.get("tipo_moneda"))
        p_c_clp: Decimal | None = None
        if p_c_raw is not None:
            p_c_clp = _convert_to_clp(p_c_raw, mon, rates)

        or_valid += 1
        key = (case_id, sku)
        agg = or_usage_by_key.get(key)
        if agg is None:
            agg = _OrUsageAggregate()
            or_usage_by_key[key] = agg
        agg.qty_used += q_used
        pab_raw = r.get("pabellon", "")
        if not agg.pabellon and pab_raw:
            agg.pabellon = pab_raw
        prov_raw = (r.get("nombre_proveedor") or r.get("proveedor") or "").strip()
        if not agg.supplier_hash and prov_raw:
            agg.supplier_hash = _supp_hash(prov_raw)
        if agg.contract_price_clp is None and p_c_clp is not None:
            agg.contract_price_clp = p_c_clp

    # 2. Read patient account charges table (100% PHI scan, zero RUT exception)
    _, _, acct_spec = resolve_file_profile(
        acct_path,
        "account_charges",
        erp_profile,
    )
    _, acct_headers, acct_raw_table = read_table_safe(
        acct_path,
        structural_cols=None,
        allow_corporate_rut_in_cols=(),
    )
    acct_rows = resolve_columns(
        acct_headers,
        acct_raw_table,
        acct_spec.alias_map,
        required=acct_spec.required_cols,
    )
    acct_raw = len(acct_rows)
    acct_valid = 0
    acct_rec = QuarantineRecorder("account_charges")
    acct_unconverted = 0
    acct_by_key: dict[tuple[str, str], _AccountChargesAggregate] = {}

    for row_index, r in enumerate(acct_rows, start=1):
        quarantine_hit = classify_account_charges_row(r)
        if quarantine_hit is not None:
            acct_rec.record(row_index, quarantine_hit[0], quarantine_hit[1])
            continue
        case_id = (r.get("case_id_anon") or "").strip()
        sku = (r.get("sku") or "").strip()
        q_acct = parse_decimal_strict(r.get("qty_billed_patient_account"))
        if q_acct is None:  # pragma: no cover - guaranteed valid by classify_account_charges_row
            acct_rec.record(row_index, "INVALID_QTY", "qty_billed_patient_account")
            continue
        acct_valid += 1
        key = (case_id, sku)
        acct_agg = acct_by_key.get(key)
        if acct_agg is None:
            acct_agg = _AccountChargesAggregate()
            acct_by_key[key] = acct_agg
        acct_agg.qty_billed += q_acct
        pab_raw = r.get("pabellon", "")
        if not acct_agg.pabellon and pab_raw:
            acct_agg.pabellon = pab_raw

    # 3. Read vendor consignment invoices table (100% PHI scan, zero RUT exception)
    _, _, inv_spec = resolve_file_profile(
        inv_path,
        "vendor_invoices",
        erp_profile,
    )
    _, inv_headers, inv_raw_table = read_table_safe(
        inv_path,
        structural_cols=None,
        allow_corporate_rut_in_cols=(),
    )
    inv_rows = resolve_columns(
        inv_headers,
        inv_raw_table,
        inv_spec.alias_map,
        required=inv_spec.required_cols,
    )
    inv_raw = len(inv_rows)
    inv_valid = 0
    inv_rec = QuarantineRecorder("vendor_invoices")
    inv_unconverted = 0
    by_currency_acc: dict[str, _CurrencyAccumulator] = defaultdict(_CurrencyAccumulator)
    inv_lines_by_key: dict[tuple[str, str], list[_InvoiceLine]] = defaultdict(list)

    for row_index, r in enumerate(inv_rows, start=1):
        quarantine_hit = classify_vendor_invoice_row(r)
        if quarantine_hit is not None:
            inv_rec.record(row_index, quarantine_hit[0], quarantine_hit[1])
            continue
        case_id = (r.get("case_id_anon") or "").strip()
        sku = (r.get("sku") or "").strip()
        q_inv = parse_decimal_strict(r.get("qty_invoiced_vendor"))
        p_inv_raw = parse_decimal_strict(r.get("invoiced_unit_price_clp"))
        p_c_ok, p_c_raw = _parse_optional_contract_price(r.get("contract_unit_price_clp"))

        if (
            q_inv is None
            or p_inv_raw is None
            or not p_c_ok
        ):  # pragma: no cover - guaranteed valid by classify_vendor_invoice_row
            inv_rec.record(row_index, "INVALID_QTY", "qty_invoiced_vendor")
            continue

        mon = _norm_currency(r.get("moneda") or r.get("tipo_moneda"))
        p_inv_clp = _convert_to_clp(p_inv_raw, mon, rates)
        cur_stats = by_currency_acc[mon]
        if p_inv_clp is None:
            inv_unconverted += 1
            cur_stats.rows += 1
            cur_stats.unconverted_rows += 1
            cur_stats.vendor_invoiced_native += q_inv * p_inv_raw
            continue

        p_c_clp = _convert_to_clp(p_c_raw, mon, rates) if p_c_raw is not None else None
        inv_valid += 1
        cur_stats.rows += 1
        cur_stats.vendor_invoiced_native += q_inv * p_inv_raw
        cur_stats.vendor_invoiced_clp += q_inv * p_inv_clp

        prov_raw = (r.get("nombre_proveedor") or r.get("proveedor") or "").strip()
        inv_lines_by_key[(case_id, sku)].append(
            _InvoiceLine(
                idx=row_index,
                invoice_id=r.get("invoice_id", ""),
                invoice_date=r.get("invoice_date", ""),
                pabellon=r.get("pabellon", ""),
                supplier_hash=_supp_hash(prov_raw) if prov_raw else "",
                qty=q_inv,
                unit_price_clp=p_inv_clp,
                contract_price_clp=p_c_clp,
            )
        )

    # 4. Join by (case_id_anon, sku) tolerating presence in only 1 or 2 tables
    all_keys = sorted(set(or_usage_by_key) | set(acct_by_key) | set(inv_lines_by_key))

    total_vendor_invoiced = Decimal("0")
    authorized_contract_val = Decimal("0")
    total_overcharge = Decimal("0")
    total_minor_or_discount = Decimal("0")
    total_phantom_vendor = Decimal("0")
    total_no_contract_ref_invoiced = Decimal("0")
    total_unbilled_capture_leak = Decimal("0")

    alerts: list[dict[str, str]] = []
    unlogged_bill_or_gap_alerts: list[dict[str, str]] = []

    for case_id, sku in all_keys:
        or_agg = or_usage_by_key.get((case_id, sku))
        acct_agg = acct_by_key.get((case_id, sku))
        raw_inv_lines = inv_lines_by_key.get((case_id, sku), [])

        sorted_lines = sorted(
            raw_inv_lines,
            key=lambda ln: (ln.invoice_date, ln.invoice_id, ln.idx),
        )

        q_used = or_agg.qty_used if or_agg is not None else Decimal("0")
        q_acct = acct_agg.qty_billed if acct_agg is not None else Decimal("0")

        pab_candidates = [
            or_agg.pabellon if or_agg is not None else "",
            acct_agg.pabellon if acct_agg is not None else "",
            *(ln.pabellon for ln in sorted_lines),
        ]
        pabellon = _norm_pabellon(next((p for p in pab_candidates if p), ""))

        or_shash = or_agg.supplier_hash if or_agg is not None else ""
        first_inv_shash = next((ln.supplier_hash for ln in sorted_lines if ln.supplier_hash), "")
        first_inv_contract = next((ln.contract_price_clp for ln in sorted_lines if ln.contract_price_clp is not None), None)
        or_contract = or_agg.contract_price_clp if or_agg is not None else None

        # Deterministic case-level p_contract precedence (AUD-012):
        # (1) agreed_prices_file > (2) vendor_invoices_file > (3) or_usage_file > (4) None
        case_p_contract = _lookup_agreed_clp(
            sku,
            (or_shash, first_inv_shash),
            agreed_map,
            agreed_sku_fallback,
        )
        if case_p_contract is None:
            case_p_contract = first_inv_contract
        if case_p_contract is None:
            case_p_contract = or_contract

        missing_contract_needed = False
        no_ref_for_key = Decimal("0")

        # 4a. Patient-account capture checks: leakage vs isolated unlogged OR gap
        if q_used > q_acct:
            if case_p_contract is not None:
                leak = (q_used - q_acct) * case_p_contract
            else:
                leak = Decimal("0")
                missing_contract_needed = True
            total_unbilled_capture_leak += leak
            alerts.append(
                {
                    "case_id_anon": case_id,
                    "pabellon": pabellon,
                    "sku": sku,
                    "qty_used_or": str(q_used),
                    "qty_billed_account": str(q_acct),
                    "unbilled_leakage_clp": _clp_int(leak),
                    "alert": "UNBILLED_OR_CONSUMPTION",
                }
            )
        elif q_acct > q_used:
            unlogged_bill_or_gap_alerts.append(
                {
                    "case_id_anon": case_id,
                    "pabellon": pabellon,
                    "sku": sku,
                    "qty_used_or": str(q_used),
                    "qty_billed_account": str(q_acct),
                    "unlogged_or_gap_qty": str(q_acct - q_used),
                    "alert": "UNLOGGED_BILL_OR_GAP",
                }
            )

        # 4b. Safe FIFO allocation of vendor invoice lines (ZERO division, direct multiplication)
        remaining_used = q_used
        for ln in sorted_lines:
            line_qty = ln.qty
            p_inv_line = ln.unit_price_clp
            line_invoiced = line_qty * p_inv_line
            total_vendor_invoiced += line_invoiced

            used_slice = min(line_qty, remaining_used)
            phantom_slice = line_qty - used_slice
            remaining_used -= used_slice

            phantom_clp = phantom_slice * p_inv_line
            total_phantom_vendor += phantom_clp

            if phantom_slice > Decimal("0"):
                phantom_alert: dict[str, str] = {
                    "case_id_anon": case_id,
                    "pabellon": pabellon,
                    "sku": sku,
                    "qty_used_or": str(q_used),
                    "qty_invoiced_vendor": str(line_qty),
                    "phantom_qty": str(phantom_slice),
                    "phantom_billed_clp": _clp_int(phantom_clp),
                    "alert": "PHANTOM_VENDOR_INVOICE",
                }
                if ln.invoice_id:
                    phantom_alert["invoice_id"] = ln.invoice_id
                alerts.append(phantom_alert)

            if used_slice > Decimal("0"):
                # Line-level deterministic precedence (AUD-012):
                # (1) agreed_prices_file > (2) vendor_invoices_file > (3) or_usage_file > (4) None
                line_p_contract = _lookup_agreed_clp(
                    sku,
                    (ln.supplier_hash, or_shash),
                    agreed_map,
                    agreed_sku_fallback,
                )
                if line_p_contract is None:
                    line_p_contract = (
                        ln.contract_price_clp if ln.contract_price_clp is not None else first_inv_contract
                    )
                if line_p_contract is None:
                    line_p_contract = or_contract

                if line_p_contract is None:
                    no_ref_clp = used_slice * p_inv_line
                    total_no_contract_ref_invoiced += no_ref_clp
                    no_ref_for_key += no_ref_clp
                    missing_contract_needed = True
                else:
                    auth_clp = used_slice * line_p_contract
                    price_var_clp = used_slice * (p_inv_line - line_p_contract)
                    authorized_contract_val += auth_clp
                    if p_inv_line > line_p_contract * (Decimal("1") + tol):
                        total_overcharge += price_var_clp
                        over_alert: dict[str, str] = {
                            "case_id_anon": case_id,
                            "pabellon": pabellon,
                            "sku": sku,
                            "qty_allocated_used": str(used_slice),
                            "contract_unit_price_clp": quantize_2(line_p_contract),
                            "invoiced_unit_price_clp": quantize_2(p_inv_line),
                            "overcharge_clp": _clp_int(price_var_clp),
                            "alert": "CONSIGNMENT_INVOICE_OVERCHARGE",
                        }
                        if ln.invoice_id:
                            over_alert["invoice_id"] = ln.invoice_id
                        alerts.append(over_alert)
                    else:
                        total_minor_or_discount += price_var_clp

        if missing_contract_needed:
            alerts.append(
                {
                    "case_id_anon": case_id,
                    "pabellon": pabellon,
                    "sku": sku,
                    "no_contract_ref_invoiced_clp": _clp_int(no_ref_for_key),
                    "alert": "MISSING_CONTRACT_PRICE",
                }
            )

    or_quarantined = or_rec.total
    acct_quarantined = acct_rec.total
    inv_quarantined = inv_rec.total

    or_row_delta = abs((or_valid + or_unconverted + or_quarantined) - or_raw)
    acct_row_delta = abs((acct_valid + acct_unconverted + acct_quarantined) - acct_raw)
    inv_row_delta = abs((inv_valid + inv_unconverted + inv_quarantined) - inv_raw)

    raw_rows = or_raw + acct_raw + inv_raw
    valid_rows = or_valid + acct_valid + inv_valid
    quarantined_rows = or_quarantined + acct_quarantined + inv_quarantined
    unconverted_foreign_currency_rows = or_unconverted + acct_unconverted + inv_unconverted

    merged_quarantine_reasons = merge_quarantine_reasons(
        or_rec.reasons_dict(),
        acct_rec.reasons_dict(),
        inv_rec.reasons_dict(),
    )
    merged_quarantine_details, merged_quarantine_truncated = merge_quarantine_details(
        or_rec,
        acct_rec,
        inv_rec,
    )

    erp_profiles_resolved: dict[str, str] = {
        "or_usage": or_spec.profile,
        "account_charges": acct_spec.profile,
        "vendor_invoices": inv_spec.profile,
    }
    if agreed_spec is not None:
        erp_profiles_resolved["agreed_prices"] = agreed_spec.profile

    sum_row_delta = abs((valid_rows + unconverted_foreign_currency_rows + quarantined_rows) - raw_rows)
    row_delta = or_row_delta + acct_row_delta + inv_row_delta + sum_row_delta + agreed_row_delta

    reconstructed_invoiced = (
        authorized_contract_val
        + total_overcharge
        + total_minor_or_discount
        + total_phantom_vendor
        + total_no_contract_ref_invoiced
    )
    invoice_delta = abs(total_vendor_invoiced - reconstructed_invoiced)
    recoverable_total = total_unbilled_capture_leak + total_overcharge + total_phantom_vendor

    result: dict[str, Any] = {
        "schema": "valar-module-b3-or-consignment-3way/1",
        "mode": "separate_3way",
        "source_files": {
            "or_usage": or_path.name,
            "account_charges": acct_path.name,
            "vendor_invoices": inv_path.name,
            "agreed_prices": agreed_path.name if agreed_path is not None else None,
        },
        "erp_profiles_resolved": erp_profiles_resolved,
        "table_accounting": {
            "or_usage": {
                "erp_profile_resolved": or_spec.profile,
                "raw_rows": or_raw,
                "valid_rows": or_valid,
                "quarantined_rows": or_quarantined,
                "quarantine_reasons": or_rec.reasons_dict(),
                "unconverted_foreign_currency_rows": or_unconverted,
                "row_accounting_delta": str(or_row_delta),
            },
            "account_charges": {
                "erp_profile_resolved": acct_spec.profile,
                "raw_rows": acct_raw,
                "valid_rows": acct_valid,
                "quarantined_rows": acct_quarantined,
                "quarantine_reasons": acct_rec.reasons_dict(),
                "unconverted_foreign_currency_rows": acct_unconverted,
                "row_accounting_delta": str(acct_row_delta),
            },
            "vendor_invoices": {
                "erp_profile_resolved": inv_spec.profile,
                "raw_rows": inv_raw,
                "valid_rows": inv_valid,
                "quarantined_rows": inv_quarantined,
                "quarantine_reasons": inv_rec.reasons_dict(),
                "unconverted_foreign_currency_rows": inv_unconverted,
                "row_accounting_delta": str(inv_row_delta),
            },
        },
        "agreed_prices_accounting": agreed_accounting,
        "matched_case_sku_keys": len(all_keys),
        "raw_rows": raw_rows,
        "valid_rows": valid_rows,
        "quarantined_rows": quarantined_rows,
        "quarantine_reasons": merged_quarantine_reasons,
        "quarantined_details": merged_quarantine_details,
        "quarantined_details_truncated": merged_quarantine_truncated,
        "unconverted_foreign_currency_rows": unconverted_foreign_currency_rows,
        "by_currency": _format_by_currency(by_currency_acc),
        "total_vendor_invoiced_clp": _clp_int(total_vendor_invoiced),
        "authorized_contract_value_clp": _clp_int(authorized_contract_val),
        "vendor_overcharge_clp": _clp_int(total_overcharge),
        "phantom_vendor_billed_clp": _clp_int(total_phantom_vendor),
        "minor_or_discount_variance_clp": _clp_int(total_minor_or_discount),
        "no_contract_ref_invoiced_clp": _clp_int(total_no_contract_ref_invoiced),
        "unbilled_or_capture_leakage_clp": _clp_int(total_unbilled_capture_leak),
        "total_recoverable_or_exposure_clp": _clp_int(recoverable_total),
        "alerts": alerts,
        "unlogged_bill_or_gap_count": len(unlogged_bill_or_gap_alerts),
        "unlogged_bill_or_gap_alerts": unlogged_bill_or_gap_alerts,
        "conservation": {
            "vendor_invoice_delta": quantize_2(invoice_delta),
            "row_accounting_delta": str(row_delta),
            "conserved": invoice_delta == Decimal("0") and row_delta == 0,
        },
    }
    assert_no_floats(result)
    assert_no_phi_or_samd(result)
    result["canonical_sha256"] = canonical_sha256(result)
    return result
