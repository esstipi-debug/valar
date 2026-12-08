"""Shared sanitized quarantine recorder and row-classification helpers for Wedge #1.

Enforces strict deterministic reason precedence, 1-based logical data row indices,
exact row conservation (sum(reasons_dict().values()) == total), and zero raw cell
values in any emitted detail or error payload.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from valar.core import parse_decimal_strict

QUARANTINE_REASON_PRECEDENCE: tuple[str, ...] = (
    "MISSING_CASE_ID",
    "MISSING_SKU",
    "INVALID_QTY",
    "INVALID_PRICE",
    "INVALID_CONTRACT_PRICE",
    "INVALID_AMOUNT",
)
_QUARANTINE_REASON_SET: frozenset[str] = frozenset(QUARANTINE_REASON_PRECEDENCE)
DEFAULT_MAX_QUARANTINE_DETAILS: int = 200


class QuarantineRecorder:
    """Accumulates sanitized per-row quarantine counts and bounded detail entries."""

    def __init__(self, table: str, max_details: int = DEFAULT_MAX_QUARANTINE_DETAILS) -> None:
        if not isinstance(table, str) or not table.strip():
            raise ValueError("table must be a non-empty string")
        if isinstance(max_details, bool) or not isinstance(max_details, int) or max_details < 0:
            raise ValueError("max_details must be a non-negative integer")
        self.table: str = table.strip()
        self.max_details: int = max_details
        self._counts: dict[str, int] = {reason: 0 for reason in QUARANTINE_REASON_PRECEDENCE}
        self._details: list[dict[str, Any]] = []
        self._total: int = 0
        self._truncated: bool = False

    def record(self, row_index: int, reason: str, field: str) -> None:
        """Record a single quarantined row using 1-based row_index and canonical field name."""
        if isinstance(row_index, bool) or not isinstance(row_index, int) or row_index < 1:
            raise ValueError("row_index must be an integer >= 1")
        if reason not in _QUARANTINE_REASON_SET:
            raise ValueError("Unsupported quarantine reason")
        if not isinstance(field, str) or not field.strip():
            raise ValueError("field must be a non-empty canonical column name")

        self._counts[reason] += 1
        self._total += 1
        if len(self._details) < self.max_details:
            self._details.append(
                {
                    "row_index": row_index,
                    "table": self.table,
                    "reason": reason,
                    "field": field.strip(),
                }
            )
        else:
            self._truncated = True

    @property
    def total(self) -> int:
        return self._total

    @property
    def truncated(self) -> bool:
        return self._truncated

    def reasons_dict(self) -> dict[str, int]:
        """Return only non-zero reason counts in canonical precedence order."""
        return {
            reason: self._counts[reason]
            for reason in QUARANTINE_REASON_PRECEDENCE
            if self._counts[reason] > 0
        }

    def details_list(self) -> list[dict[str, Any]]:
        """Return defensive copies of bounded, sanitized detail entries."""
        return [dict(item) for item in self._details]


def merge_quarantine_reasons(*reason_maps: Mapping[str, int]) -> dict[str, int]:
    """Sum multiple reason count maps in canonical precedence order (only counts > 0)."""
    totals: dict[str, int] = {reason: 0 for reason in QUARANTINE_REASON_PRECEDENCE}
    for mapping in reason_maps:
        for reason, count in mapping.items():
            if reason not in _QUARANTINE_REASON_SET:
                raise ValueError("Unsupported quarantine reason in merge")
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError("Quarantine reason count must be a non-negative integer")
            totals[reason] += count
    return {
        reason: totals[reason]
        for reason in QUARANTINE_REASON_PRECEDENCE
        if totals[reason] > 0
    }


def merge_quarantine_details(
    *recorders: QuarantineRecorder,
    max_details: int = DEFAULT_MAX_QUARANTINE_DETAILS,
) -> tuple[list[dict[str, Any]], bool]:
    """Concatenate sanitized detail lists across recorders up to max_details."""
    if isinstance(max_details, bool) or not isinstance(max_details, int) or max_details < 0:
        raise ValueError("max_details must be a non-negative integer")
    combined: list[dict[str, Any]] = []
    truncated = False
    for recorder in recorders:
        if recorder.truncated:
            truncated = True
        for entry in recorder.details_list():
            if len(combined) < max_details:
                combined.append(entry)
            else:
                truncated = True
    return combined, truncated


def _pick_field(row: Mapping[str, str], primary: str, secondary: str) -> str:
    if primary in row and (row.get(primary) or "").strip():
        return primary
    if secondary in row and (row.get(secondary) or "").strip():
        return secondary
    if primary in row:
        return primary
    if secondary in row:
        return secondary
    return primary


def _is_valid_optional_contract_price(raw: str | None) -> bool:
    """Validate optional contract price: blank or 0 is valid; negative or non-numeric fails."""
    text = (raw or "").strip()
    if not text:
        return True
    parsed = parse_decimal_strict(text)
    return parsed is not None and parsed >= Decimal("0")


def classify_po_pareto_row(row: Mapping[str, str]) -> tuple[str, str] | None:
    """Classify a procurement Pareto row; return (reason, field) if quarantined else None."""
    amt_raw = row.get("total_linea_neto") or row.get("monto_neto")
    amt = parse_decimal_strict(amt_raw)
    if amt is not None and amt > Decimal("0"):
        return None

    price_raw = row.get("precio_neto") or row.get("precio_unitario")
    qty_raw = row.get("cantidad")
    price = parse_decimal_strict(price_raw)
    qty = parse_decimal_strict(qty_raw)
    if price is not None and qty is not None and price > Decimal("0") and qty > Decimal("0"):
        return None

    has_amount_col = "total_linea_neto" in row or "monto_neto" in row
    has_price_qty_cols = ("precio_neto" in row or "precio_unitario" in row) and "cantidad" in row

    if has_amount_col and ((amt_raw or "").strip() or not has_price_qty_cols):
        return ("INVALID_AMOUNT", _pick_field(row, "total_linea_neto", "monto_neto"))

    if qty is None or qty <= Decimal("0"):
        return ("INVALID_QTY", "cantidad")

    return ("INVALID_PRICE", _pick_field(row, "precio_neto", "precio_unitario"))


def classify_po_dispersion_row(row: Mapping[str, str]) -> tuple[str, str] | None:
    """Classify a PO price dispersion row; return (reason, field) if quarantined else None."""
    sku = (row.get("sku") or row.get("codigo_onu") or "").strip()
    if not sku:
        sku_field = "sku" if ("sku" in row or "codigo_onu" not in row) else "codigo_onu"
        return ("MISSING_SKU", sku_field)

    qty = parse_decimal_strict(row.get("cantidad"))
    if qty is None or qty <= Decimal("0"):
        return ("INVALID_QTY", "cantidad")

    unit_p_raw = row.get("precio_unitario") or row.get("precio_neto")
    unit_p = parse_decimal_strict(unit_p_raw)
    line_amt_raw = row.get("monto_neto") or row.get("total_linea_neto")
    line_amt = parse_decimal_strict(line_amt_raw)

    if (unit_p is not None and unit_p > Decimal("0")) or (
        line_amt is not None and line_amt > Decimal("0")
    ):
        return None

    has_price_col = "precio_unitario" in row or "precio_neto" in row
    has_amount_col = "monto_neto" in row or "total_linea_neto" in row

    if has_price_col and ((unit_p_raw or "").strip() or not (line_amt_raw or "").strip()):
        return ("INVALID_PRICE", _pick_field(row, "precio_unitario", "precio_neto"))

    if has_amount_col:
        return ("INVALID_AMOUNT", _pick_field(row, "monto_neto", "total_linea_neto"))

    return ("INVALID_PRICE", _pick_field(row, "precio_unitario", "precio_neto"))


def classify_agreed_price_row(row: Mapping[str, str]) -> tuple[str, str] | None:
    """Classify an agreed-prices catalog row; return (reason, field) if quarantined else None."""
    sku = (row.get("sku") or "").strip()
    if not sku:
        return ("MISSING_SKU", "sku")

    price = parse_decimal_strict(row.get("precio_pactado"))
    if price is None or price <= Decimal("0"):
        return ("INVALID_CONTRACT_PRICE", "precio_pactado")

    return None


def classify_consignment_1way_row(row: Mapping[str, str]) -> tuple[str, str] | None:
    """Classify a consolidated 1-way OR consignment row by strict precedence."""
    case_id = (row.get("case_id_anon") or "").strip()
    if not case_id:
        return ("MISSING_CASE_ID", "case_id_anon")

    sku = (row.get("sku") or "").strip()
    if not sku:
        return ("MISSING_SKU", "sku")

    for qty_field in ("qty_used_or", "qty_billed_patient_account", "qty_invoiced_vendor"):
        qty = parse_decimal_strict(row.get(qty_field))
        if qty is None or qty < Decimal("0"):
            return ("INVALID_QTY", qty_field)

    p_inv = parse_decimal_strict(row.get("invoiced_unit_price_clp"))
    if p_inv is None or p_inv < Decimal("0"):
        return ("INVALID_PRICE", "invoiced_unit_price_clp")

    if not _is_valid_optional_contract_price(row.get("contract_unit_price_clp")):
        return ("INVALID_CONTRACT_PRICE", "contract_unit_price_clp")

    return None


def classify_or_usage_row(row: Mapping[str, str]) -> tuple[str, str] | None:
    """Classify a 3-way OR usage row by strict precedence."""
    case_id = (row.get("case_id_anon") or "").strip()
    if not case_id:
        return ("MISSING_CASE_ID", "case_id_anon")

    sku = (row.get("sku") or "").strip()
    if not sku:
        return ("MISSING_SKU", "sku")

    q_used = parse_decimal_strict(row.get("qty_used_or"))
    if q_used is None or q_used < Decimal("0"):
        return ("INVALID_QTY", "qty_used_or")

    if not _is_valid_optional_contract_price(row.get("contract_unit_price_clp")):
        return ("INVALID_CONTRACT_PRICE", "contract_unit_price_clp")

    return None


def classify_account_charges_row(row: Mapping[str, str]) -> tuple[str, str] | None:
    """Classify a 3-way patient-account charges row by strict precedence."""
    case_id = (row.get("case_id_anon") or "").strip()
    if not case_id:
        return ("MISSING_CASE_ID", "case_id_anon")

    sku = (row.get("sku") or "").strip()
    if not sku:
        return ("MISSING_SKU", "sku")

    q_acct = parse_decimal_strict(row.get("qty_billed_patient_account"))
    if q_acct is None or q_acct < Decimal("0"):
        return ("INVALID_QTY", "qty_billed_patient_account")

    return None


def classify_vendor_invoice_row(row: Mapping[str, str]) -> tuple[str, str] | None:
    """Classify a 3-way vendor consignment invoice row by strict precedence."""
    case_id = (row.get("case_id_anon") or "").strip()
    if not case_id:
        return ("MISSING_CASE_ID", "case_id_anon")

    sku = (row.get("sku") or "").strip()
    if not sku:
        return ("MISSING_SKU", "sku")

    q_inv = parse_decimal_strict(row.get("qty_invoiced_vendor"))
    if q_inv is None or q_inv < Decimal("0"):
        return ("INVALID_QTY", "qty_invoiced_vendor")

    p_inv = parse_decimal_strict(row.get("invoiced_unit_price_clp"))
    if p_inv is None or p_inv < Decimal("0"):
        return ("INVALID_PRICE", "invoiced_unit_price_clp")

    if not _is_valid_optional_contract_price(row.get("contract_unit_price_clp")):
        return ("INVALID_CONTRACT_PRICE", "contract_unit_price_clp")

    return None


__all__ = [
    "DEFAULT_MAX_QUARANTINE_DETAILS",
    "QUARANTINE_REASON_PRECEDENCE",
    "QuarantineRecorder",
    "classify_account_charges_row",
    "classify_agreed_price_row",
    "classify_consignment_1way_row",
    "classify_or_usage_row",
    "classify_po_dispersion_row",
    "classify_po_pareto_row",
    "classify_vendor_invoice_row",
    "merge_quarantine_details",
    "merge_quarantine_reasons",
]
