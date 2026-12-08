"""Read-Only Fail-Closed Pre-Flight File Inspector for Wedge #1 Supply Clinic Tables.

Validates file format, XLSX worksheet names (PHI scan), ERP profile resolution,
canonical column coverage, alias collisions, currency/FX needs, dry-run quarantine
counts via shared ``quarantine.py`` classifiers, and fail-closed ``kardex`` /
``movements`` validation errors without leaking any raw cell values.
"""

from __future__ import annotations

import unicodedata
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from valar.core import (
    assert_no_floats,
    assert_no_phi_or_samd,
    canonical_sha256,
    list_xlsx_sheets,
    parse_decimal_strict,
    read_table_safe,
    resolve_columns,
)

from .erp_profiles import (
    SUPPORTED_ERP_PROFILES,
    ProfileSpec,
    get_profile_spec,
    normalize_column_key,
    resolve_file_profile,
)
from .quarantine import (
    DEFAULT_MAX_QUARANTINE_DETAILS,
    QuarantineRecorder,
    classify_account_charges_row,
    classify_agreed_price_row,
    classify_consignment_1way_row,
    classify_or_usage_row,
    classify_po_dispersion_row,
    classify_po_pareto_row,
    classify_vendor_invoice_row,
)

INSPECTABLE_TABLE_KINDS: tuple[str, ...] = (
    "po",
    "agreed_prices",
    "kardex",
    "movements",
    "consignment",
    "or_usage",
    "account_charges",
    "vendor_invoices",
)
_INSPECTABLE_TABLE_KIND_SET: frozenset[str] = frozenset(INSPECTABLE_TABLE_KINDS)
_SUPPORTED_ERP_PROFILE_SET: frozenset[str] = frozenset(SUPPORTED_ERP_PROFILES)

_INSPECT_TO_INTERNAL_KIND: dict[str, str] = {
    "agreed_prices": "agreed_prices",
    "kardex": "kardex",
    "movements": "movements",
    "consignment": "consignment_1way",
    "or_usage": "or_usage",
    "account_charges": "account_charges",
    "vendor_invoices": "vendor_invoices",
}

_CURRENCY_TABLE_KINDS: frozenset[str] = frozenset(
    {"po", "agreed_prices", "consignment", "or_usage", "vendor_invoices"}
)
# Closed allowlist of active ISO-4217 3-letter currency codes plus Chilean UF/UTM
# ("CLF" is normalized to "UF" before membership check; blank defaults to "CLP").
_RECOGNIZED_CURRENCY_CODES: frozenset[str] = frozenset(
    {
        "AED", "AFN", "ALL", "AMD", "ANG", "AOA", "ARS", "AUD", "AWG", "AZN",
        "BAM", "BBD", "BDT", "BGN", "BHD", "BIF", "BMD", "BND", "BOB", "BOV",
        "BRL", "BSD", "BTN", "BWP", "BYN", "BZD",
        "CAD", "CDF", "CHE", "CHF", "CHW", "CLP", "CNY", "COP", "COU", "CRC",
        "CUP", "CVE", "CZK",
        "DJF", "DKK", "DOP", "DZD",
        "EGP", "ERN", "ETB", "EUR",
        "FJD", "FKP",
        "GBP", "GEL", "GHS", "GIP", "GMD", "GNF", "GTQ", "GYD",
        "HKD", "HNL", "HTG", "HUF",
        "IDR", "ILS", "INR", "IQD", "IRR", "ISK",
        "JMD", "JOD", "JPY",
        "KES", "KGS", "KHR", "KMF", "KPW", "KRW", "KWD", "KYD", "KZT",
        "LAK", "LBP", "LKR", "LRD", "LSL", "LYD",
        "MAD", "MDL", "MGA", "MKD", "MMK", "MNT", "MOP", "MRU", "MUR", "MVR",
        "MWK", "MXN", "MXV", "MYR", "MZN",
        "NAD", "NGN", "NIO", "NOK", "NPR", "NZD",
        "OMR",
        "PAB", "PEN", "PGK", "PHP", "PKR", "PLN", "PYG",
        "QAR",
        "RON", "RSD", "RUB", "RWF",
        "SAR", "SBD", "SCR", "SDG", "SEK", "SGD", "SHP", "SLE", "SOS", "SRD",
        "SSP", "STN", "SVC", "SYP", "SZL",
        "THB", "TJS", "TMT", "TND", "TOP", "TRY", "TTD", "TWD", "TZS",
        "UAH", "UGX", "USD", "USN", "UYI", "UYU", "UYW", "UZS",
        "VED", "VES", "VND", "VUV",
        "WST",
        "XAF", "XCD", "XCG", "XDR", "XOF", "XPF",
        "YER",
        "ZAR", "ZMW", "ZWG",
        "UF", "UTM",
    }
)
_MAX_VALIDATION_ERRORS: int = 200

_ROW_CLASSIFIER_BY_KIND: dict[str, Callable[[Mapping[str, str]], tuple[str, str] | None]] = {
    "agreed_prices": classify_agreed_price_row,
    "consignment": classify_consignment_1way_row,
    "or_usage": classify_or_usage_row,
    "account_charges": classify_account_charges_row,
    "vendor_invoices": classify_vendor_invoice_row,
}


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


def _sanitize_currency_code(raw: str | None) -> str | None:
    code = (raw or "").strip().upper()
    if not code:
        return "CLP"
    if code == "CLF":
        return "UF"
    if code not in _RECOGNIZED_CURRENCY_CODES:
        return None
    return code


def _analyze_headers(
    headers: Sequence[str],
    spec: ProfileSpec,
) -> tuple[dict[str, str], set[str], str | None]:
    """Analyze headers against a ProfileSpec without raising on collision or missing cols."""
    norm_to_canonical: dict[str, str] = {}
    for canonical, aliases in spec.alias_map.items():
        canon_key = canonical.strip()
        if not canon_key:
            continue
        for alias in (canon_key, *aliases):
            norm_alias = normalize_column_key(alias)
            if norm_alias:
                norm_to_canonical[norm_alias] = canon_key
    for req in spec.required_cols:
        norm_req = normalize_column_key(req)
        if norm_req and norm_req not in norm_to_canonical:
            norm_to_canonical[norm_req] = req

    canonical_to_header: dict[str, str] = {}
    matched_norm_headers: set[str] = set()
    collision_error: str | None = None

    for raw_h in headers:
        h_norm = normalize_column_key(raw_h)
        if not h_norm:
            continue
        mapped = norm_to_canonical.get(h_norm)
        if mapped is None:
            continue
        matched_norm_headers.add(h_norm)
        if mapped in canonical_to_header:
            if collision_error is None:
                collision_error = f"Column alias collision for canonical field '{mapped}'"
        else:
            canonical_to_header[mapped] = raw_h

    return canonical_to_header, matched_norm_headers, collision_error


def _extract_sanitized_currencies(
    rows: Sequence[Mapping[str, str]],
    canonical_to_header: Mapping[str, str],
    *,
    is_po: bool,
) -> tuple[list[str], int]:
    if not rows:
        return [], 0
    currency_fields = ("moneda_item", "tipo_moneda", "moneda") if is_po else ("moneda", "tipo_moneda")
    present_currency_headers = [
        canonical_to_header[f] for f in currency_fields if f in canonical_to_header
    ]
    if not present_currency_headers:
        return ["CLP"], 0

    found: set[str] = set()
    unrecognized_rows = 0
    for row in rows:
        raw_val = ""
        for hdr in present_currency_headers:
            cell = (row.get(hdr) or "").strip()
            if cell:
                raw_val = cell
                break
        sanitized = _sanitize_currency_code(raw_val)
        if sanitized is not None:
            found.add(sanitized)
        else:
            unrecognized_rows += 1
    return sorted(found), unrecognized_rows


def _append_validation_error(
    errors: list[dict[str, Any]],
    total_counter: list[int],
    truncated_flag: list[bool],
    *,
    row_index: int | None,
    code: str,
    field: str,
) -> None:
    total_counter[0] += 1
    if len(errors) < _MAX_VALIDATION_ERRORS:
        errors.append(
            {
                "row_index": row_index,
                "code": code,
                "field": field,
            }
        )
    else:
        truncated_flag[0] = True


def _validate_movements_rows(
    rows: Sequence[Mapping[str, str]],
    errors: list[dict[str, Any]],
    total_counter: list[int],
    truncated_flag: list[bool],
) -> None:
    if not rows:
        _append_validation_error(
            errors,
            total_counter,
            truncated_flag,
            row_index=None,
            code="EMPTY_TABLE",
            field="rows",
        )
        return

    for row_index, row in enumerate(rows, start=1):
        missing_field: str | None = None
        for req_field in ("hospital_id", "bodega", "sku", "fecha", "tipo_movimiento"):
            if not (row.get(req_field) or "").strip():
                missing_field = req_field
                break
        if missing_field is not None:
            _append_validation_error(
                errors,
                total_counter,
                truncated_flag,
                row_index=row_index,
                code="MISSING_REQUIRED_FIELD",
                field=missing_field,
            )
            continue

        fecha_raw = row["fecha"].strip()
        try:
            datetime.fromisoformat(fecha_raw).date()
        except ValueError:
            _append_validation_error(
                errors,
                total_counter,
                truncated_flag,
                row_index=row_index,
                code="INVALID_DATE",
                field="fecha",
            )

        qty = parse_decimal_strict(row.get("cantidad"))
        if qty is None or qty < Decimal("0"):
            _append_validation_error(
                errors,
                total_counter,
                truncated_flag,
                row_index=row_index,
                code="INVALID_QTY",
                field="cantidad",
            )


def _validate_kardex_rows(
    rows: Sequence[Mapping[str, str]],
    mapped_cols: set[str],
    errors: list[dict[str, Any]],
    total_counter: list[int],
    truncated_flag: list[bool],
) -> bool:
    """Validate kardex fail-closed rules; return needs_movements_file (AUD-013)."""
    if not rows:
        _append_validation_error(
            errors,
            total_counter,
            truncated_flag,
            row_index=None,
            code="EMPTY_TABLE",
            field="rows",
        )
        return "daily_demand" not in mapped_cols

    group_lots: dict[tuple[str, str, str], list[tuple[int, str, str]]] = defaultdict(list)

    for row_index, row in enumerate(rows, start=1):
        hosp = (row.get("hospital_id") or "").strip()
        bodega = (row.get("bodega") or "").strip()
        sku = (row.get("sku") or "").strip()
        lot_id = (row.get("lot_id") or "").strip()
        ven_raw = (row.get("ven_class") or "").strip()

        missing_field: str | None = None
        for fname, fval in (
            ("hospital_id", hosp),
            ("bodega", bodega),
            ("sku", sku),
            ("lot_id", lot_id),
            ("ven_class", ven_raw),
        ):
            if not fval:
                missing_field = fname
                break

        if missing_field is not None:
            _append_validation_error(
                errors,
                total_counter,
                truncated_flag,
                row_index=row_index,
                code="MISSING_REQUIRED_FIELD",
                field=missing_field,
            )
        else:
            group_lots[(hosp, bodega, sku)].append(
                (row_index, _norm_token_upper(ven_raw), (row.get("daily_demand") or "").strip())
            )

        qty = parse_decimal_strict(row.get("quantity"))
        if qty is None or qty < Decimal("0"):
            _append_validation_error(
                errors,
                total_counter,
                truncated_flag,
                row_index=row_index,
                code="INVALID_QTY",
                field="quantity",
            )

        dte = _parse_int_strict(row.get("days_to_expiry"))
        if dte is None:
            _append_validation_error(
                errors,
                total_counter,
                truncated_flag,
                row_index=row_index,
                code="INVALID_DAYS_TO_EXPIRY",
                field="days_to_expiry",
            )

        raw_cost = (row.get("unit_cost_clp") or "").strip()
        if raw_cost:
            unit_cost = parse_decimal_strict(raw_cost)
            if unit_cost is None or unit_cost < Decimal("0"):
                _append_validation_error(
                    errors,
                    total_counter,
                    truncated_flag,
                    row_index=row_index,
                    code="INVALID_COST",
                    field="unit_cost_clp",
                )

    needs_movements_file = False
    for _, lots in sorted(group_lots.items()):
        first_ven = lots[0][1]
        for lot_row_idx, lot_ven, _ in lots[1:]:
            if lot_ven != first_ven:
                _append_validation_error(
                    errors,
                    total_counter,
                    truncated_flag,
                    row_index=lot_row_idx,
                    code="INCONSISTENT_GROUP_VALUE",
                    field="ven_class",
                )

        valid_demands: list[tuple[int, Decimal]] = []
        had_invalid_demand = False
        for lot_row_idx, _, raw_dd in lots:
            if not raw_dd:
                continue
            parsed_dd = parse_decimal_strict(raw_dd)
            if parsed_dd is None or parsed_dd < Decimal("0"):
                had_invalid_demand = True
                _append_validation_error(
                    errors,
                    total_counter,
                    truncated_flag,
                    row_index=lot_row_idx,
                    code="INVALID_DEMAND",
                    field="daily_demand",
                )
            else:
                valid_demands.append((lot_row_idx, parsed_dd))

        if valid_demands:
            first_dd = valid_demands[0][1]
            for lot_row_idx, dd in valid_demands[1:]:
                if dd != first_dd:
                    _append_validation_error(
                        errors,
                        total_counter,
                        truncated_flag,
                        row_index=lot_row_idx,
                        code="INCONSISTENT_GROUP_VALUE",
                        field="daily_demand",
                    )
        elif not had_invalid_demand:
            # AUD-013: missing/blank daily_demand is NOT a validation error;
            # it signals that a companion movements file is required for audit.
            needs_movements_file = True

    return needs_movements_file


def inspect_input_file(
    file_path: Path,
    *,
    table_kind: str,
    erp_profile: str = "auto",
    sheet_name: str | None = None,
) -> dict[str, Any]:
    """Perform read-only, fail-closed pre-flight diagnostics on a clinic CSV/XLSX input."""
    if table_kind not in _INSPECTABLE_TABLE_KIND_SET:
        raise ValueError("Unsupported table_kind for inspection")
    if erp_profile not in _SUPPORTED_ERP_PROFILE_SET:
        raise ValueError("Unsupported erp_profile")

    source_path = Path(file_path)
    is_xlsx = source_path.suffix.casefold() == ".xlsx"
    available_sheets: list[str] = list_xlsx_sheets(source_path) if is_xlsx else []

    validation_errors: list[dict[str, Any]] = []
    val_err_total = [0]
    val_err_truncated = [False]
    recorder = QuarantineRecorder(table_kind, max_details=DEFAULT_MAX_QUARANTINE_DETAILS)
    needs_movements_file = False

    if table_kind == "po":
        file_format, headers, po_disp_spec = resolve_file_profile(
            source_path,
            "po_dispersion",
            erp_profile,
            sheet_name=sheet_name,
        )
        resolved_profile = po_disp_spec.profile
        po_pareto_spec = get_profile_spec("po_pareto", resolved_profile)

        # AUD-005: Always read with structural_cols=None (100% PHI scan) + resolved profile RUT cols.
        _, _, raw_rows = read_table_safe(
            source_path,
            structural_cols=None,
            allow_corporate_rut_in_cols=po_disp_spec.corporate_rut_cols,
            sheet_name=sheet_name,
        )

        pareto_map, pareto_matched, pareto_collision = _analyze_headers(headers, po_pareto_spec)
        disp_map, disp_matched, disp_collision = _analyze_headers(headers, po_disp_spec)
        alias_collision_error = pareto_collision or disp_collision

        pareto_cols = set(pareto_map.keys())
        disp_cols = set(disp_map.keys())
        mapped_canonical_cols = sorted(pareto_cols | disp_cols)
        matched_norms = pareto_matched | disp_matched
        unmapped_headers_count = sum(
            1
            for raw_h in headers
            if (h_norm := normalize_column_key(raw_h)) and h_norm not in matched_norms
        )

        missing_set: set[str] = set()
        if "sku" not in disp_cols and "codigo_onu" not in disp_cols:
            missing_set.add("sku")
        if "cantidad" not in disp_cols:
            missing_set.add("cantidad")
        has_disp_price_or_amt = any(
            col in disp_cols
            for col in ("precio_unitario", "precio_neto", "monto_neto", "total_linea_neto")
        )
        if not has_disp_price_or_amt:
            missing_set.add("precio_unitario|monto_neto")

        has_pareto_spend = (
            "total_linea_neto" in pareto_cols
            or "monto_neto" in pareto_cols
            or (
                ("precio_neto" in pareto_cols or "precio_unitario" in pareto_cols)
                and "cantidad" in pareto_cols
            )
        )
        if not has_pareto_spend and "precio_unitario|monto_neto" not in missing_set:
            missing_set.add("monto_neto|precio_unitario+cantidad")
        missing_required_cols = sorted(missing_set)

        currencies_detected, unrecognized_currency_rows = _extract_sanitized_currencies(
            raw_rows, disp_map, is_po=True
        )

        if not raw_rows:
            _append_validation_error(
                validation_errors,
                val_err_total,
                val_err_truncated,
                row_index=None,
                code="EMPTY_TABLE",
                field="rows",
            )
        elif alias_collision_error is None and not missing_required_cols:
            pareto_rows = resolve_columns(
                headers, raw_rows, po_pareto_spec.alias_map, required=()
            )
            disp_rows = resolve_columns(
                headers, raw_rows, po_disp_spec.alias_map, required=po_disp_spec.required_cols
            )
            for row_index, (d_row, p_row) in enumerate(zip(disp_rows, pareto_rows), start=1):
                quarantine_hit = classify_po_dispersion_row(d_row) or classify_po_pareto_row(p_row)
                if quarantine_hit is not None:
                    recorder.record(row_index, quarantine_hit[0], quarantine_hit[1])

        estimated_valid_rows = (
            len(raw_rows) - recorder.total
            if (alias_collision_error is None and not missing_required_cols and raw_rows)
            else 0
        )
    else:
        internal_kind = _INSPECT_TO_INTERNAL_KIND[table_kind]
        file_format, headers, spec = resolve_file_profile(
            source_path,
            internal_kind,
            erp_profile,
            sheet_name=sheet_name,
        )
        resolved_profile = spec.profile

        _, _, raw_rows = read_table_safe(
            source_path,
            structural_cols=spec.structural_cols,
            allow_corporate_rut_in_cols=spec.corporate_rut_cols,
            sheet_name=sheet_name,
        )

        col_map, matched_norms, alias_collision_error = _analyze_headers(headers, spec)
        mapped_set = set(col_map.keys())
        mapped_canonical_cols = sorted(mapped_set)
        unmapped_headers_count = sum(
            1
            for raw_h in headers
            if (h_norm := normalize_column_key(raw_h)) and h_norm not in matched_norms
        )
        missing_required_cols = sorted(req for req in spec.required_cols if req not in mapped_set)

        if table_kind in _CURRENCY_TABLE_KINDS:
            currencies_detected, unrecognized_currency_rows = _extract_sanitized_currencies(
                raw_rows, col_map, is_po=False
            )
        else:
            currencies_detected, unrecognized_currency_rows = [], 0

        if table_kind == "kardex":
            if alias_collision_error is None and not missing_required_cols:
                projected = resolve_columns(
                    headers, raw_rows, spec.alias_map, required=spec.required_cols
                )
                needs_movements_file = _validate_kardex_rows(
                    projected,
                    mapped_set,
                    validation_errors,
                    val_err_total,
                    val_err_truncated,
                )
            else:
                needs_movements_file = "daily_demand" not in mapped_set
                if not raw_rows:
                    _append_validation_error(
                        validation_errors,
                        val_err_total,
                        val_err_truncated,
                        row_index=None,
                        code="EMPTY_TABLE",
                        field="rows",
                    )
            estimated_valid_rows = (
                len(raw_rows)
                if (
                    alias_collision_error is None
                    and not missing_required_cols
                    and not validation_errors
                )
                else 0
            )
        elif table_kind == "movements":
            if alias_collision_error is None and not missing_required_cols:
                projected = resolve_columns(
                    headers, raw_rows, spec.alias_map, required=spec.required_cols
                )
                _validate_movements_rows(
                    projected,
                    validation_errors,
                    val_err_total,
                    val_err_truncated,
                )
            elif not raw_rows:
                _append_validation_error(
                    validation_errors,
                    val_err_total,
                    val_err_truncated,
                    row_index=None,
                    code="EMPTY_TABLE",
                    field="rows",
                )
            estimated_valid_rows = (
                len(raw_rows)
                if (
                    alias_collision_error is None
                    and not missing_required_cols
                    and not validation_errors
                )
                else 0
            )
        else:
            if not raw_rows:
                _append_validation_error(
                    validation_errors,
                    val_err_total,
                    val_err_truncated,
                    row_index=None,
                    code="EMPTY_TABLE",
                    field="rows",
                )
            elif alias_collision_error is None and not missing_required_cols:
                projected = resolve_columns(
                    headers, raw_rows, spec.alias_map, required=spec.required_cols
                )
                classifier = _ROW_CLASSIFIER_BY_KIND[table_kind]
                for row_index, row in enumerate(projected, start=1):
                    quarantine_hit = classifier(row)
                    if quarantine_hit is not None:
                        recorder.record(row_index, quarantine_hit[0], quarantine_hit[1])

            estimated_valid_rows = (
                len(raw_rows) - recorder.total
                if (alias_collision_error is None and not missing_required_cols and raw_rows)
                else 0
            )

    selected_sheet: str | None = None
    if is_xlsx:
        selected_sheet = (
            sheet_name if sheet_name is not None else (available_sheets[0] if available_sheets else None)
        )

    needs_fx_rates = [c for c in currencies_detected if c != "CLP"]
    ready_for_audit = (
        alias_collision_error is None
        and not missing_required_cols
        and not validation_errors
    )

    result: dict[str, Any] = {
        "schema": "valar-supply-clinic-inspector/1",
        "source_file": source_path.name,
        "file_format": file_format,
        "table_kind": table_kind,
        "requested_erp_profile": erp_profile,
        "resolved_erp_profile": resolved_profile,
        "available_sheets": available_sheets,
        "selected_sheet": selected_sheet,
        "raw_rows": len(raw_rows),
        "estimated_valid_rows": estimated_valid_rows,
        "estimated_quarantined_rows": recorder.total,
        "quarantine_reasons": recorder.reasons_dict(),
        "quarantined_details": recorder.details_list(),
        "quarantined_details_truncated": recorder.truncated,
        "mapped_canonical_columns": mapped_canonical_cols,
        "missing_required_columns": missing_required_cols,
        "alias_collision_error": alias_collision_error,
        "unmapped_headers_count": unmapped_headers_count,
        "currencies_detected": currencies_detected,
        "unrecognized_currency_rows": unrecognized_currency_rows,
        "needs_fx_rates": needs_fx_rates,
        "needs_movements_file": needs_movements_file,
        "validation_errors": validation_errors,
        "validation_errors_count": val_err_total[0],
        "validation_errors_truncated": val_err_truncated[0],
        "ready_for_audit": ready_for_audit,
    }
    assert_no_floats(result)
    assert_no_phi_or_samd(result)
    result["canonical_sha256"] = canonical_sha256(result)
    return result


__all__ = [
    "INSPECTABLE_TABLE_KINDS",
    "inspect_input_file",
]
