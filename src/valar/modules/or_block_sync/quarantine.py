"""Sanitized Quarantine Recorder for Module A3 (OR Block Sync).

Enforces the exact 14-reason deterministic precedence order with DUPLICATE_CASE_ID last,
1-based logical data row indices, exact row conservation, bounded detail entries (200),
and zero raw cell values in emitted payloads.
"""

from __future__ import annotations

from typing import Any

OR_QUARANTINE_REASON_PRECEDENCE: tuple[str, ...] = (
    "MISSING_DATE",
    "INVALID_DATE",
    "MISSING_ROOM",
    "MISSING_BLOCK_ID",
    "MISSING_CASE_ID",
    "INVALID_BLOCK_WINDOW",
    "INVALID_CASE_STATUS",
    "MISSING_ACTUAL_TIMESTAMPS",
    "MISSING_SCHEDULED_WINDOW",
    "INVALID_TIMESTAMP",
    "INVERTED_TIMESTAMP",
    "ZERO_DURATION_CASE",
    "TIMESTAMP_OUT_OF_BLOCK_RANGE",
    "DUPLICATE_CASE_ID",
)
_OR_QUARANTINE_REASON_SET: frozenset[str] = frozenset(OR_QUARANTINE_REASON_PRECEDENCE)
DEFAULT_MAX_QUARANTINE_DETAILS: int = 200


class OrQuarantineRecorder:
    """Accumulates sanitized per-row quarantine counts and bounded detail entries."""

    def __init__(self, table: str, max_details: int = DEFAULT_MAX_QUARANTINE_DETAILS) -> None:
        if not isinstance(table, str) or not table.strip():
            raise ValueError("table must be a non-empty string")
        if isinstance(max_details, bool) or not isinstance(max_details, int) or max_details < 0:
            raise ValueError("max_details must be a non-negative integer")
        self.table: str = table.strip()
        self.max_details: int = max_details
        self._counts: dict[str, int] = {reason: 0 for reason in OR_QUARANTINE_REASON_PRECEDENCE}
        self._details: list[dict[str, Any]] = []
        self._total: int = 0
        self._truncated: bool = False

    def record(self, row_index: int, reason: str, field: str) -> None:
        """Record a single quarantined row with 1-based row_index and canonical field name."""
        if isinstance(row_index, bool) or not isinstance(row_index, int) or row_index < 1:
            raise ValueError("row_index must be an integer >= 1")
        if reason not in _OR_QUARANTINE_REASON_SET:
            raise ValueError("Unsupported OR quarantine reason")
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
        """Return non-zero reason counts in exact canonical precedence order."""
        return {
            reason: self._counts[reason]
            for reason in OR_QUARANTINE_REASON_PRECEDENCE
            if self._counts[reason] > 0
        }

    def details_list(self) -> list[dict[str, Any]]:
        """Return defensive copies of bounded, sanitized detail entries."""
        return [dict(item) for item in self._details]


__all__ = [
    "DEFAULT_MAX_QUARANTINE_DETAILS",
    "OR_QUARANTINE_REASON_PRECEDENCE",
    "OrQuarantineRecorder",
]
