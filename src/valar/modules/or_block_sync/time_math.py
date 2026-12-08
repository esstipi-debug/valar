"""Exact Integer-Seconds Temporal Pipeline for Module A3 (OR Block Sync).

Zero Python floats anywhere (no float literals, no float(), no int/int division,
no timedelta.total_seconds()). Handles HH:MM[:SS], 24:00[:00], ISO-8601 naive and
tz-aware datetimes, Excel serial dates/times decoded by valar.core.intake (including
1900-01-01 / 1904-01-02 for 24:00:00), and custom Excel hh:mm fractional serials.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone, tzinfo
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

_ISO_DATE_ONLY_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_ISO_DATETIME_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,6}))?)?"
    r"(Z|z|[+-]\d{2}:\d{2})?$"
)
_TOD_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")
_EXCEL_DAY0_RE = re.compile(
    r"^(?:1899-12-31|1904-01-01)(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?$"
)
_EXCEL_DAY1_MIDNIGHT_RE = re.compile(
    r"^(?:1900-01-01|1904-01-02)(?:[T ]00:00(?::00)?)?$"
)
_FRAC_SERIAL_RE = re.compile(r"^(?:0\.\d+|1\.0+)$")

_SEC_PER_DAY = 86400
_SEC_PER_HOUR = 3600
_SEC_12H = 43200
_SEC_18H = 64800
_SEC_20H = 72000
_SEC_6H = 21600
_PRE_BLOCK_TOLERANCE_MIN = 360
_POST_BLOCK_TOLERANCE_MIN = 720


@dataclass(frozen=True)
class ParsedTimeCell:
    """Normalized temporal representation of a single raw cell."""

    kind: str  # "TOD" | "ISO_NAIVE" | "ISO_AWARE"
    tod_sec: int | None
    dt: datetime | None
    tz: tzinfo | None
    has_subsecond: bool = False

    @property
    def time_class(self) -> str:
        """Return 'ISO_AWARE' or 'LOCAL' (shared by TOD and ISO_NAIVE)."""
        return "ISO_AWARE" if self.kind == "ISO_AWARE" else "LOCAL"


@dataclass(frozen=True)
class ResolvedBlockWindow:
    """Validated OR block window in exact integer seconds and rounded integer minutes."""

    fecha_iso: str
    time_class: str  # "LOCAL" | "ISO_AWARE"
    b_start_sec: int
    b_end_sec: int
    b_start_min: int
    b_end_min: int
    anchor_dt: datetime
    anchor_utc_iso: str
    subminute_count: int

    @property
    def window_signature(self) -> tuple[str, int, int, str]:
        return (self.time_class, self.b_start_sec, self.b_end_sec, self.anchor_utc_iso)


@dataclass(frozen=True)
class ResolvedCaseInterval:
    """Validated case interval anchored to its block window."""

    s_sec: int
    e_sec: int
    s_min: int
    e_min: int
    subminute_count: int


def _delta_seconds_exact(dt_a: datetime, dt_b: datetime) -> tuple[int, bool]:
    """Compute exact integer seconds (dt_a - dt_b) using ROUND_HALF_UP without floats."""
    delta = dt_a - dt_b
    whole_sec = delta.days * _SEC_PER_DAY + delta.seconds
    if delta.microseconds == 0:
        return whole_sec, False
    total_us = whole_sec * 1_000_000 + delta.microseconds
    rounded = int(
        (Decimal(total_us) / Decimal("1000000")).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    )
    return rounded, True


def round_sec_to_min(sec: int) -> int:
    """Monotonic ROUND_HALF_UP integer-seconds to integer-minutes conversion."""
    return (sec + 30) // 60


def round_signed_diff_to_min(diff_sec: int) -> Decimal:
    """Symmetric ROUND_HALF_UP conversion of signed second difference to Decimal minutes."""
    if diff_sec >= 0:
        return Decimal((diff_sec + 30) // 60)
    return -Decimal(((-diff_sec) + 30) // 60)


def parse_iso_date_strict(raw: str | None) -> date | None:
    """Parse strict ISO-8601 date YYYY-MM-DD (or date prefix of ISO-8601 datetime)."""
    text = (raw or "").strip()
    if not text:
        return None

    m_date = _ISO_DATE_ONLY_RE.fullmatch(text)
    if m_date is not None:
        try:
            parsed = date(int(m_date.group(1)), int(m_date.group(2)), int(m_date.group(3)))
        except ValueError:
            return None
        if parsed.year < 1970:
            return None
        return parsed

    m_dt = _ISO_DATETIME_RE.fullmatch(text)
    if m_dt is not None:
        iso_text = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
        try:
            dt = datetime.fromisoformat(iso_text)
        except ValueError:
            return None
        if dt.year < 1970:
            return None
        return dt.date()

    return None


def parse_time_cell(raw: str | None, *, source_format: str = "csv") -> ParsedTimeCell | None:
    """Parse a raw time cell into TOD, ISO_NAIVE, or ISO_AWARE with zero floats."""
    text = (raw or "").strip()
    if not text:
        return None

    # 1. Pure clock time HH:MM[:SS] and 24:00[:00]
    m_tod = _TOD_TIME_RE.fullmatch(text)
    if m_tod is not None:
        hour = int(m_tod.group(1))
        minute = int(m_tod.group(2))
        second = int(m_tod.group(3)) if m_tod.group(3) is not None else 0
        if hour == 24 and minute == 0 and second == 0:
            return ParsedTimeCell(kind="TOD", tod_sec=_SEC_PER_DAY, dt=None, tz=None)
        if 0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59:
            return ParsedTimeCell(
                kind="TOD",
                tod_sec=hour * _SEC_PER_HOUR + minute * 60 + second,
                dt=None,
                tz=None,
            )
        return None

    # 2. Excel time-only serials decoded by valar.core.intake (1899-12-31 / 1904-01-01)
    m_day0 = _EXCEL_DAY0_RE.fullmatch(text)
    if m_day0 is not None:
        if m_day0.group(1) is None:
            return ParsedTimeCell(kind="TOD", tod_sec=0, dt=None, tz=None)
        hour = int(m_day0.group(1))
        minute = int(m_day0.group(2))
        second = int(m_day0.group(3)) if m_day0.group(3) is not None else 0
        if 0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59:
            return ParsedTimeCell(
                kind="TOD",
                tod_sec=hour * _SEC_PER_HOUR + minute * 60 + second,
                dt=None,
                tz=None,
            )
        return None

    # 3. Excel 24:00:00 serial (1.0 or 0.999999 -> 1900-01-01 / 1904-01-02)
    if _EXCEL_DAY1_MIDNIGHT_RE.fullmatch(text) is not None:
        return ParsedTimeCell(kind="TOD", tod_sec=_SEC_PER_DAY, dt=None, tz=None)

    # 4. Fractional Excel time serials (custom hh:mm style or explicit fractional decimal)
    fmt = source_format.strip().casefold()
    is_valid_frac = _FRAC_SERIAL_RE.fullmatch(text) is not None or (
        fmt == "xlsx" and text in {"0", "1"}
    )
    if is_valid_frac:
        try:
            frac = Decimal(text)
        except InvalidOperation:
            return None
        if not frac.is_finite() or frac < Decimal("0") or frac > Decimal("1"):
            return None
        sec = int(
            (frac * Decimal(_SEC_PER_DAY)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )
        if 0 <= sec <= _SEC_PER_DAY:
            return ParsedTimeCell(kind="TOD", tod_sec=sec, dt=None, tz=None)
        return None

    # 5. Full ISO-8601 datetime (year >= 1970)
    m_iso = _ISO_DATETIME_RE.fullmatch(text)
    if m_iso is not None:
        iso_text = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
        try:
            dt = datetime.fromisoformat(iso_text)
        except ValueError:
            return None
        if dt.year < 1970:
            return None
        has_subsec = dt.microsecond != 0
        if dt.tzinfo is None or dt.utcoffset() is None:
            return ParsedTimeCell(
                kind="ISO_NAIVE",
                tod_sec=None,
                dt=dt,
                tz=None,
                has_subsecond=has_subsec,
            )
        return ParsedTimeCell(
            kind="ISO_AWARE",
            tod_sec=None,
            dt=dt.astimezone(timezone.utc),
            tz=dt.tzinfo,
            has_subsecond=has_subsec,
        )

    return None


def _cell_to_anchored_seconds(
    cell: ParsedTimeCell,
    anchor_dt: datetime,
) -> tuple[int, bool]:
    """Anchor a compatible ParsedTimeCell to integer seconds relative to anchor_dt."""
    if cell.kind == "TOD":
        assert cell.tod_sec is not None
        return cell.tod_sec, cell.has_subsecond
    assert cell.dt is not None
    sec, had_sub = _delta_seconds_exact(cell.dt, anchor_dt)
    return sec, (cell.has_subsecond or had_sub)


def resolve_block_window(
    fecha: date,
    raw_start: str | None,
    raw_end: str | None,
    *,
    source_format: str = "csv",
) -> tuple[ResolvedBlockWindow | None, str | None]:
    """Parse and validate a block window; returns (window, None) or (None, bad_field)."""
    start_cell = parse_time_cell(raw_start, source_format=source_format)
    if start_cell is None:
        return None, "hora_inicio_bloque"
    end_cell = parse_time_cell(raw_end, source_format=source_format)
    if end_cell is None:
        return None, "hora_fin_bloque"

    # Prohibit mixing ISO_AWARE with TOD or ISO_NAIVE
    if start_cell.time_class != end_cell.time_class:
        return None, "hora_fin_bloque"

    time_class = start_cell.time_class
    if time_class == "ISO_AWARE":
        assert start_cell.tz is not None
        anchor_dt = datetime(
            fecha.year, fecha.month, fecha.day, 0, 0, 0, tzinfo=start_cell.tz
        ).astimezone(timezone.utc)
        anchor_iso = anchor_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        anchor_dt = datetime(fecha.year, fecha.month, fecha.day, 0, 0, 0)
        anchor_iso = f"{fecha.isoformat()}T00:00:00"

    b_start_sec, start_sub = _cell_to_anchored_seconds(start_cell, anchor_dt)
    b_end_sec, end_sub = _cell_to_anchored_seconds(end_cell, anchor_dt)

    if start_cell.kind == "TOD" and end_cell.kind == "TOD":
        if b_end_sec < b_start_sec:
            if b_end_sec == 0 or (
                b_start_sec >= _SEC_18H and (b_end_sec + _SEC_PER_DAY - b_start_sec) <= _SEC_12H
            ):
                b_end_sec += _SEC_PER_DAY
            else:
                return None, "hora_fin_bloque"
    elif start_cell.kind == "ISO_NAIVE" and end_cell.kind == "TOD":
        if b_end_sec < b_start_sec:
            if b_end_sec == 0 or (
                _SEC_18H <= b_start_sec < _SEC_PER_DAY
                and (b_end_sec + _SEC_PER_DAY - b_start_sec) <= _SEC_12H
            ):
                b_end_sec += _SEC_PER_DAY
            else:
                return None, "hora_fin_bloque"

    if b_end_sec <= b_start_sec or (b_end_sec - b_start_sec) > _SEC_PER_DAY:
        return None, "hora_fin_bloque"

    b_start_min = round_sec_to_min(b_start_sec)
    b_end_min = round_sec_to_min(b_end_sec)
    if b_end_min <= b_start_min:
        return None, "hora_fin_bloque"

    sub_count = int(b_start_sec % 60 != 0 or start_sub) + int(b_end_sec % 60 != 0 or end_sub)
    return (
        ResolvedBlockWindow(
            fecha_iso=fecha.isoformat(),
            time_class=time_class,
            b_start_sec=b_start_sec,
            b_end_sec=b_end_sec,
            b_start_min=b_start_min,
            b_end_min=b_end_min,
            anchor_dt=anchor_dt,
            anchor_utc_iso=anchor_iso,
            subminute_count=sub_count,
        ),
        None,
    )


def resolve_case_interval(
    block_window: ResolvedBlockWindow,
    raw_start: str | None,
    raw_end: str | None,
    *,
    start_field: str,
    end_field: str,
    source_format: str = "csv",
) -> tuple[ResolvedCaseInterval | None, tuple[str, str] | None]:
    """Validate and anchor a case interval to its block window in strict pipeline order.

    Returns ``(ResolvedCaseInterval, None)`` or ``(None, (quarantine_reason, field))``.
    """
    start_cell = parse_time_cell(raw_start, source_format=source_format)
    if start_cell is None or start_cell.time_class != block_window.time_class:
        return None, ("INVALID_TIMESTAMP", start_field)

    end_cell = parse_time_cell(raw_end, source_format=source_format)
    if end_cell is None or end_cell.time_class != block_window.time_class:
        return None, ("INVALID_TIMESTAMP", end_field)

    s_sec, s_sub = _cell_to_anchored_seconds(start_cell, block_window.anchor_dt)
    e_sec, e_sub = _cell_to_anchored_seconds(end_cell, block_window.anchor_dt)

    if start_cell.kind == "TOD":
        # 1. Post-midnight anchoring first for TOD start
        shifted_start = False
        if (
            (
                block_window.b_end_sec >= _SEC_PER_DAY
                or (block_window.b_end_sec >= _SEC_20H and s_sec < _SEC_6H)
            )
            and s_sec < _SEC_12H
            and s_sec < block_window.b_start_sec
            and (s_sec + _SEC_PER_DAY) <= (block_window.b_end_sec + _SEC_6H)
        ):
            s_sec += _SEC_PER_DAY
            shifted_start = True
            if end_cell.kind == "TOD" and e_sec < block_window.b_start_sec and e_sec < _SEC_12H:
                e_sec += _SEC_PER_DAY

        # 2. Midnight crossing second (before inversion check, only for TOD end and non-shifted start)
        if end_cell.kind == "TOD" and not shifted_start and e_sec < s_sec:
            if (
                _SEC_18H <= s_sec <= _SEC_PER_DAY
                and (e_sec + _SEC_PER_DAY - s_sec) <= _SEC_12H
            ):
                e_sec += _SEC_PER_DAY
    elif start_cell.kind == "ISO_NAIVE" and end_cell.kind == "TOD":
        if e_sec < s_sec and _SEC_18H <= s_sec <= _SEC_PER_DAY:
            if (e_sec + _SEC_PER_DAY - s_sec) <= _SEC_12H:
                e_sec += _SEC_PER_DAY

    # 3. Ordering check in exact integer seconds
    if e_sec < s_sec:
        return None, ("INVERTED_TIMESTAMP", end_field)
    if e_sec == s_sec:
        return None, ("ZERO_DURATION_CASE", end_field)

    # 4. Monotonic ROUND_HALF_UP rounding + post-rounding zero-duration check
    s_min = round_sec_to_min(s_sec)
    e_min = round_sec_to_min(e_sec)
    if e_min <= s_min:
        return None, ("ZERO_DURATION_CASE", end_field)

    # 5. Range guard
    if (e_sec - s_sec) > _SEC_PER_DAY:
        return None, ("TIMESTAMP_OUT_OF_BLOCK_RANGE", end_field)
    if s_min < block_window.b_start_min - _PRE_BLOCK_TOLERANCE_MIN:
        return None, ("TIMESTAMP_OUT_OF_BLOCK_RANGE", start_field)
    if e_min > block_window.b_end_min + _POST_BLOCK_TOLERANCE_MIN:
        return None, ("TIMESTAMP_OUT_OF_BLOCK_RANGE", end_field)

    sub_count = int(s_sec % 60 != 0 or s_sub) + int(e_sec % 60 != 0 or e_sub)
    return (
        ResolvedCaseInterval(
            s_sec=s_sec,
            e_sec=e_sec,
            s_min=s_min,
            e_min=e_min,
            subminute_count=sub_count,
        ),
        None,
    )


def resolve_single_case_timestamp(
    block_window: ResolvedBlockWindow,
    raw_val: str | None,
    *,
    field: str,
    source_format: str = "csv",
) -> tuple[int | None, int, tuple[str, str] | None]:
    """Validate and anchor a single optional case timestamp relative to block_window."""
    cell = parse_time_cell(raw_val, source_format=source_format)
    if cell is None or cell.time_class != block_window.time_class:
        return None, 0, ("INVALID_TIMESTAMP", field)

    t_sec, t_sub = _cell_to_anchored_seconds(cell, block_window.anchor_dt)
    if cell.kind == "TOD":
        if (
            (
                block_window.b_end_sec >= _SEC_PER_DAY
                or (block_window.b_end_sec >= _SEC_20H and t_sec < _SEC_6H)
            )
            and t_sec < _SEC_12H
            and t_sec < block_window.b_start_sec
            and (t_sec + _SEC_PER_DAY) <= (block_window.b_end_sec + _SEC_6H)
        ):
            t_sec += _SEC_PER_DAY

    t_min = round_sec_to_min(t_sec)
    if (
        t_min < block_window.b_start_min - _PRE_BLOCK_TOLERANCE_MIN
        or t_min > block_window.b_end_min + _POST_BLOCK_TOLERANCE_MIN
    ):
        return None, 0, ("TIMESTAMP_OUT_OF_BLOCK_RANGE", field)

    sub_count = int(t_sec % 60 != 0 or t_sub)
    return t_sec, sub_count, None


def resolve_buffer_lead_minutes(
    block_window: ResolvedBlockWindow,
    anchor_t_sec: int,
    raw_buffer: str | None,
    *,
    source_format: str = "csv",
) -> tuple[Decimal | None, bool, int]:
    """Compute DBR buffer lead time in Decimal minutes relative to case anchor_t_sec.

    Returns ``(lead_minutes, is_valid, subminute_count)``:
    - Blank cell -> ``(None, True, 0)``
    - Valid buffer -> ``(Decimal lead_min, True, 0|1)``
    - Invalid / incompatible buffer -> ``(None, False, 0)``
    """
    text = (raw_buffer or "").strip()
    if not text:
        return None, True, 0

    cell = parse_time_cell(text, source_format=source_format)
    if cell is None or cell.time_class != block_window.time_class:
        return None, False, 0

    buf_sec, buf_sub = _cell_to_anchored_seconds(cell, block_window.anchor_dt)

    if cell.kind == "TOD":
        low_bound = anchor_t_sec - _SEC_PER_DAY
        high_bound = anchor_t_sec + _SEC_12H
        candidates = [
            cand
            for cand in (buf_sec - _SEC_PER_DAY, buf_sec, buf_sec + _SEC_PER_DAY)
            if low_bound <= cand <= high_bound
        ]
        if not candidates:
            return None, False, 0
        best_cand = min(
            candidates,
            key=lambda c: (abs(anchor_t_sec - c), 0 if c <= anchor_t_sec else 1),
        )
        lead_sec = anchor_t_sec - best_cand
        sub_count = int(best_cand % 60 != 0 or buf_sub)
        return round_signed_diff_to_min(lead_sec), True, sub_count

    lead_sec = anchor_t_sec - buf_sec
    sub_count = int(buf_sec % 60 != 0 or buf_sub)
    return round_signed_diff_to_min(lead_sec), True, sub_count


__all__ = [
    "ParsedTimeCell",
    "ResolvedBlockWindow",
    "ResolvedCaseInterval",
    "parse_iso_date_strict",
    "parse_time_cell",
    "resolve_block_window",
    "resolve_buffer_lead_minutes",
    "resolve_case_interval",
    "resolve_single_case_timestamp",
    "round_sec_to_min",
    "round_signed_diff_to_min",
]
