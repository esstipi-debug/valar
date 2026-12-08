"""Deterministic Offline Operating Room Block Productivity & Conservation Audit (Module A3).

Implements exact Decimal minute conservation (identities I1..I5, |delta| == Decimal("0")),
zero Python floats, strict No-PHI / No-RUT boundary enforcement (both personal and corporate
RUTs rejected fail-closed), closed NFKD suspension cause taxonomy without raw text echoing,
DBR pre-operative buffer tracking (CEYE T-180, Consignment T-120), and core integrity checks.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from valar.core import (
    DeterministicFloatError,
    IntakeAccounting,
    assert_no_floats,
    assert_no_phi_or_samd,
    canonical_sha256,
    detect_capacity_drop_anomalies,
    detect_stale_nodes,
    quantize_2,
    read_table_safe,
    resolve_columns,
)

from .erp_profiles import SUPPORTED_ERP_PROFILES, resolve_file_profile
from .quarantine import DEFAULT_MAX_QUARANTINE_DETAILS, OrQuarantineRecorder
from .time_math import (
    ResolvedBlockWindow,
    parse_iso_date_strict,
    resolve_block_window,
    resolve_buffer_lead_minutes,
    resolve_case_interval,
    resolve_single_case_timestamp,
)

_SEP_RE = re.compile(r"[\s/\-]+")
_SUPPORTED_ERP_PROFILE_SET: frozenset[str] = frozenset(SUPPORTED_ERP_PROFILES)

_REALIZADA_STATUSES: frozenset[str] = frozenset(
    {
        "REALIZADA",
        "COMPLETADA",
        "EJECUTADA",
        "COMPLETED",
        "PERFORMED",
        "DONE",
        "OPERADA",
        "FINALIZADA",
    }
)
_SUSPENDIDA_STATUSES: frozenset[str] = frozenset(
    {
        "SUSPENDIDA",
        "CANCELADA",
        "CANCELLED",
        "CANCELED",
        "SUSPENDED",
        "ANULADA",
        "POSTERGADA",
    }
)
_BLOQUE_VACIO_STATUSES: frozenset[str] = frozenset(
    {
        "BLOQUE_VACIO",
        "SIN_CASOS",
        "EMPTY_BLOCK",
        "NO_CASES",
    }
)

SUSPENSION_CAUSE_PRECEDENCE: tuple[str, ...] = (
    "CEYE_ESTERILIZACION",
    "INSUMO_CAJA_CONSIGNACION",
    "OTRA_OPERATIVA",
)

_CEYE_CAUSE_TOKENS: tuple[str, ...] = (
    "CEYE",
    "CSSD",
    "RUMED",
    "ESTERILIZ",
    "STERILIZ",
    "AUTOCLAVE",
    "NO_ESTERIL",
    "BIOLOGICO_POSITIVO",
    "PAQUETE_HUMEDO",
    "CAJA_NO_ESTERIL",
    "SIN_ESTERIL",
)
_INSUMO_CAUSE_TOKENS: tuple[str, ...] = (
    "INSUMO",
    "CONSIGNACION",
    "CONSIGNMENT",
    "PROTESIS",
    "PROSTHESIS",
    "IMPLANTE",
    "IMPLANT",
    "CAJA_QUIRURGICA",
    "CAJA_FALTANTE",
    "SIN_CAJA",
    "FALTA_CAJA",
    "TRAY",
    "KIT_INCOMPLETO",
    "MATERIAL_FALTANTE",
    "STOCKOUT",
    "QUIEBRE_STOCK",
    "SIN_STOCK",
    "FALTA_INSUMO",
    "OSTEOSINTESIS",
    "PROVEEDOR_NO_ENTREG",
)

DBR_CEYE_TARGET_MIN = Decimal("180")
DBR_CONSIGNMENT_TARGET_MIN = Decimal("120")
CAPACITY_DROP_THRESHOLD = Decimal("0.15")
CAPACITY_DROP_MIN_BASELINE_MIN = Decimal("60")


@dataclass(frozen=True)
class _ValidatedCaseRecord:
    row_index: int
    fecha_iso: str
    pabellon: str
    bloque_id: str
    case_id_anon: str
    status: str  # "REALIZADA" | "SUSPENDIDA"
    especialidad: str
    equipo_anon: str
    s_min: int
    e_min: int
    anchor_t_sec: int
    cause_category: str | None
    raw_ceye: str
    raw_consignment: str
    subminute_count: int


def _normalize_token_upper(raw: str | None) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).upper()
    return _SEP_RE.sub("_", stripped)


def normalize_case_status(raw: str | None) -> str | None:
    """Normalize estado_caso via NFKD to REALIZADA, SUSPENDIDA, BLOQUE_VACIO, or None."""
    norm = _normalize_token_upper(raw)
    if norm in _REALIZADA_STATUSES:
        return "REALIZADA"
    if norm in _SUSPENDIDA_STATUSES:
        return "SUSPENDIDA"
    if norm in _BLOQUE_VACIO_STATUSES:
        return "BLOQUE_VACIO"
    return None


def classify_suspension_cause(raw: str | None) -> str:
    """Classify causa_suspension via closed NFKD token map (never echoes raw text)."""
    norm = _normalize_token_upper(raw)
    if not norm:
        return "OTRA_OPERATIVA"
    for tok in _CEYE_CAUSE_TOKENS:
        if tok in norm:
            return "CEYE_ESTERILIZACION"
    for tok in _INSUMO_CAUSE_TOKENS:
        if tok in norm:
            return "INSUMO_CAJA_CONSIGNACION"
    return "OTRA_OPERATIVA"


def _validate_decimal_param(
    val: Decimal,
    name: str,
    *,
    strictly_positive: bool = False,
) -> Decimal:
    if isinstance(val, float):
        raise DeterministicFloatError(f"Python float forbidden for parameter '{name}'")
    if isinstance(val, bool) or not isinstance(val, Decimal):
        raise ValueError(f"{name} must be a finite Decimal")
    if not val.is_finite():
        raise ValueError(f"{name} must be finite")
    if strictly_positive and val <= Decimal("0"):
        raise ValueError(f"{name} must be > 0")
    if not strictly_positive and val < Decimal("0"):
        raise ValueError(f"{name} must be >= 0")
    return val


def validate_audit_parameters(
    *,
    erp_profile: str,
    fcots_tolerance_min: Decimal,
    turnover_target_min: Decimal,
    turnover_alert_min: Decimal,
    idle_cost_clp_hr: Decimal | None,
    overtime_cost_clp_hr: Decimal | None,
) -> None:
    """Fail-closed validation of operational thresholds and optional cost rates (AUD-312)."""
    if not isinstance(erp_profile, str) or erp_profile not in _SUPPORTED_ERP_PROFILE_SET:
        raise ValueError("Unsupported erp_profile")
    fcots = _validate_decimal_param(fcots_tolerance_min, "fcots_tolerance_min")
    t_target = _validate_decimal_param(turnover_target_min, "turnover_target_min")
    t_alert = _validate_decimal_param(turnover_alert_min, "turnover_alert_min")
    if t_alert < t_target:
        raise ValueError("turnover_alert_min must be >= turnover_target_min")
    _ = fcots
    if idle_cost_clp_hr is not None:
        _validate_decimal_param(idle_cost_clp_hr, "idle_cost_clp_hr", strictly_positive=True)
    if overtime_cost_clp_hr is not None:
        _validate_decimal_param(
            overtime_cost_clp_hr, "overtime_cost_clp_hr", strictly_positive=True
        )


def _merge_intervals(intervals: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping or adjacent [start, end) integer minute intervals."""
    valid = sorted((a, b) for a, b in intervals if b > a)
    if not valid:
        return []
    merged: list[tuple[int, int]] = [valid[0]]
    for start, end in valid[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e:
            if end > prev_e:
                merged[-1] = (prev_s, end)
        else:
            merged.append((start, end))
    return merged


def _clip_intervals(
    intervals: Sequence[tuple[int, int]],
    lo: int,
    hi: int,
) -> list[tuple[int, int]]:
    if hi <= lo:
        return []
    clipped: list[tuple[int, int]] = []
    for start, end in intervals:
        a = max(start, lo)
        b = min(end, hi)
        if b > a:
            clipped.append((a, b))
    return clipped


def _sum_intervals(intervals: Sequence[tuple[int, int]]) -> int:
    return sum(end - start for start, end in intervals)


def _is_segment_covered(
    seg_start: int,
    seg_end: int,
    merged_intervals: Sequence[tuple[int, int]],
) -> bool:
    for start, end in merged_intervals:
        if start <= seg_start and seg_end <= end:
            return True
        if start > seg_start:
            break
    return False


def _load_block_calendar(
    calendar_file: Path,
    *,
    erp_profile: str,
    sheet_name: str | None,
) -> tuple[
    dict[tuple[str, str, str], tuple[ResolvedBlockWindow, str]],
    dict[str, set[str]],
    dict[str, Any],
]:
    """Load and validate companion or_block_calendar strictly fail-closed."""
    cal_path = Path(calendar_file)
    cal_fmt, cal_headers, cal_spec = resolve_file_profile(
        cal_path,
        "or_block_calendar",
        erp_profile,
        sheet_name=sheet_name,
    )
    _, _, cal_raw_rows = read_table_safe(
        cal_path,
        structural_cols=None,
        allow_corporate_rut_in_cols=(),
        sheet_name=sheet_name,
    )
    cal_rows = resolve_columns(
        cal_headers,
        cal_raw_rows,
        cal_spec.alias_map,
        required=cal_spec.required_cols,
    )
    if not cal_rows:
        raise ValueError("or_block_calendar contains no rows")

    calendar_blocks: dict[tuple[str, str, str], tuple[ResolvedBlockWindow, str]] = {}
    rooms_by_date: dict[str, set[str]] = defaultdict(set)

    for row in cal_rows:
        fecha_raw = (row.get("fecha") or "").strip()
        if not fecha_raw:
            raise ValueError("Missing fecha in or_block_calendar")
        fecha_val = parse_iso_date_strict(fecha_raw)
        if fecha_val is None:
            raise ValueError("Invalid ISO fecha in or_block_calendar")
        fecha_iso = fecha_val.isoformat()

        pabellon = (row.get("pabellon") or "").strip()
        bloque_id = (row.get("bloque_id") or "").strip()
        if not pabellon or not bloque_id:
            raise ValueError("Missing pabellon or bloque_id in or_block_calendar")

        win, bad_field = resolve_block_window(
            fecha_val,
            row.get("hora_inicio_bloque"),
            row.get("hora_fin_bloque"),
            source_format=cal_fmt,
        )
        if win is None or bad_field is not None:
            raise ValueError("Invalid block window in or_block_calendar")

        key = (fecha_iso, pabellon, bloque_id)
        if key in calendar_blocks:
            raise ValueError("Duplicate block key in or_block_calendar")

        esp = (row.get("especialidad") or "").strip()
        calendar_blocks[key] = (win, esp)
        rooms_by_date[fecha_iso].add(pabellon)

    cal_acc = IntakeAccounting(
        raw_rows=len(cal_rows),
        valid_rows=len(cal_rows),
        quarantined_rows=0,
    )
    if cal_acc.row_delta != 0:
        raise RuntimeError("Calendar row conservation violation")

    calendar_accounting: dict[str, Any] = {
        "source_file": cal_path.name,
        "file_format": cal_fmt,
        "erp_profile_resolved": cal_spec.profile,
        "raw_rows": cal_acc.raw_rows,
        "valid_rows": cal_acc.valid_rows,
        "quarantined_rows": cal_acc.quarantined_rows,
        "row_delta": cal_acc.row_delta,
        "conserved": cal_acc.row_delta == 0,
    }
    return calendar_blocks, rooms_by_date, calendar_accounting


def _select_highest_precedence_error(
    errors: Sequence[tuple[str, str]],
) -> tuple[str, str]:
    rank = {
        "INVALID_TIMESTAMP": 1,
        "INVERTED_TIMESTAMP": 2,
        "ZERO_DURATION_CASE": 3,
        "TIMESTAMP_OUT_OF_BLOCK_RANGE": 4,
    }
    return min(errors, key=lambda item: rank.get(item[0], 99))


def _format_minute_clock(minute_val: int) -> str:
    """Format integer minutes since 00:00 (supports overnight >= 1440 as +Nd HH:MM)."""
    days, rem = divmod(minute_val, 1440)
    hours, mins = divmod(rem, 60)
    if days == 0:
        return f"{hours:02d}:{mins:02d}"
    if days > 0:
        return f"+{days}d {hours:02d}:{mins:02d}"
    return f"{days}d {hours:02d}:{mins:02d}"


def audit_or_blocks(
    or_blocks_file: Path,
    *,
    block_calendar_file: Path | None = None,
    erp_profile: str = "auto",
    sheet_name: str | None = None,
    calendar_sheet_name: str | None = None,
    fcots_tolerance_min: Decimal = Decimal("10"),
    turnover_target_min: Decimal = Decimal("20"),
    turnover_alert_min: Decimal = Decimal("45"),
    idle_cost_clp_hr: Decimal | None = None,
    overtime_cost_clp_hr: Decimal | None = None,
) -> dict[str, Any]:
    """Run deterministic Module A3 OR block productivity & exact minute conservation audit."""
    validate_audit_parameters(
        erp_profile=erp_profile,
        fcots_tolerance_min=fcots_tolerance_min,
        turnover_target_min=turnover_target_min,
        turnover_alert_min=turnover_alert_min,
        idle_cost_clp_hr=idle_cost_clp_hr,
        overtime_cost_clp_hr=overtime_cost_clp_hr,
    )
    if sheet_name is not None:
        assert_no_phi_or_samd([sheet_name], as_keys=True)
    if calendar_sheet_name is not None:
        assert_no_phi_or_samd([calendar_sheet_name], as_keys=True)
    if calendar_sheet_name is not None and block_calendar_file is None:
        raise ValueError("calendar_sheet_name requires block_calendar_file")

    calendar_blocks: dict[tuple[str, str, str], tuple[ResolvedBlockWindow, str]] = {}
    calendar_rooms_by_date: dict[str, set[str]] = {}
    calendar_accounting: dict[str, Any] | None = None
    if block_calendar_file is not None:
        calendar_blocks, calendar_rooms_by_date, calendar_accounting = _load_block_calendar(
            block_calendar_file,
            erp_profile=erp_profile,
            sheet_name=calendar_sheet_name,
        )

    blocks_path = Path(or_blocks_file)
    blk_fmt, blk_headers, blk_spec = resolve_file_profile(
        blocks_path,
        "or_blocks",
        erp_profile,
        sheet_name=sheet_name,
    )
    _, _, blk_raw_rows = read_table_safe(
        blocks_path,
        structural_cols=None,
        allow_corporate_rut_in_cols=(),
        sheet_name=sheet_name,
    )

    required_cols = (
        (*blk_spec.required_cols, "hora_inicio_bloque", "hora_fin_bloque")
        if block_calendar_file is None
        else blk_spec.required_cols
    )
    blk_rows = resolve_columns(
        blk_headers,
        blk_raw_rows,
        blk_spec.alias_map,
        required=required_cols,
    )

    recorder = OrQuarantineRecorder("or_blocks", max_details=DEFAULT_MAX_QUARANTINE_DETAILS)
    seen_case_ids: set[tuple[str, str, str, str]] = set()
    block_windows: dict[tuple[str, str, str], ResolvedBlockWindow] = {
        key: win for key, (win, _) in calendar_blocks.items()
    }
    block_specialties: dict[tuple[str, str, str], str] = {
        key: esp for key, (_, esp) in calendar_blocks.items() if esp
    }
    cases_by_block: dict[tuple[str, str, str], list[_ValidatedCaseRecord]] = defaultdict(list)
    empty_marker_blocks: set[tuple[str, str, str]] = set()
    observed_rooms_by_date: dict[str, set[str]] = defaultdict(set)
    valid_rows = 0

    for row_index, row in enumerate(blk_rows, start=1):
        # 1. MISSING_DATE
        fecha_raw = (row.get("fecha") or "").strip()
        if not fecha_raw:
            recorder.record(row_index, "MISSING_DATE", "fecha")
            continue

        # 2. INVALID_DATE
        fecha_val = parse_iso_date_strict(fecha_raw)
        if fecha_val is None:
            recorder.record(row_index, "INVALID_DATE", "fecha")
            continue
        fecha_iso = fecha_val.isoformat()

        # 3. MISSING_ROOM
        pabellon = (row.get("pabellon") or "").strip()
        if not pabellon:
            recorder.record(row_index, "MISSING_ROOM", "pabellon")
            continue

        # 4. MISSING_BLOCK_ID
        bloque_id = (row.get("bloque_id") or "").strip()
        if not bloque_id:
            recorder.record(row_index, "MISSING_BLOCK_ID", "bloque_id")
            continue

        # Peek normalized status solely to determine if Rule 5 (MISSING_CASE_ID) applies
        status_norm = normalize_case_status(row.get("estado_caso"))
        case_id_anon = (row.get("case_id_anon") or "").strip()

        # 5. MISSING_CASE_ID (does not apply to BLOQUE_VACIO)
        if status_norm != "BLOQUE_VACIO" and not case_id_anon:
            recorder.record(row_index, "MISSING_CASE_ID", "case_id_anon")
            continue

        # 6. INVALID_BLOCK_WINDOW
        block_key = (fecha_iso, pabellon, bloque_id)
        raw_b_start = (row.get("hora_inicio_bloque") or "").strip()
        raw_b_end = (row.get("hora_fin_bloque") or "").strip()

        resolved_win: ResolvedBlockWindow | None
        if block_key in calendar_blocks:
            cal_win = calendar_blocks[block_key][0]
            if raw_b_start or raw_b_end:
                if not (raw_b_start and raw_b_end):
                    raise ValueError("Inconsistent block window")
                row_win, bad_win_field = resolve_block_window(
                    fecha_val,
                    raw_b_start,
                    raw_b_end,
                    source_format=blk_fmt,
                )
                if row_win is None or bad_win_field is not None:
                    recorder.record(
                        row_index,
                        "INVALID_BLOCK_WINDOW",
                        bad_win_field or "hora_inicio_bloque",
                    )
                    continue
                if row_win.window_signature != cal_win.window_signature:
                    raise ValueError("Inconsistent block window")
            resolved_win = cal_win
        else:
            row_win, bad_win_field = resolve_block_window(
                fecha_val,
                raw_b_start,
                raw_b_end,
                source_format=blk_fmt,
            )
            if row_win is None or bad_win_field is not None:
                recorder.record(
                    row_index,
                    "INVALID_BLOCK_WINDOW",
                    bad_win_field or "hora_inicio_bloque",
                )
                continue
            resolved_win = row_win

        # 7. INVALID_CASE_STATUS
        if status_norm is None:
            recorder.record(row_index, "INVALID_CASE_STATUS", "estado_caso")
            continue

        esp_val = (row.get("especialidad") or "").strip()
        equipo_val = (row.get("equipo_anon") or "").strip()

        if status_norm == "BLOQUE_VACIO":
            existing_win = block_windows.get(block_key)
            if (
                existing_win is not None
                and existing_win.window_signature != resolved_win.window_signature
            ):
                raise ValueError("Inconsistent block window")
            block_windows[block_key] = resolved_win
            if esp_val and block_key not in block_specialties:
                block_specialties[block_key] = esp_val
            empty_marker_blocks.add(block_key)
            observed_rooms_by_date[fecha_iso].add(pabellon)
            valid_rows += 1
            continue

        if status_norm == "REALIZADA":
            # 8. MISSING_ACTUAL_TIMESTAMPS
            raw_r_start = (row.get("hora_real_inicio") or "").strip()
            raw_r_end = (row.get("hora_real_fin") or "").strip()
            if not raw_r_start:
                recorder.record(row_index, "MISSING_ACTUAL_TIMESTAMPS", "hora_real_inicio")
                continue
            if not raw_r_end:
                recorder.record(row_index, "MISSING_ACTUAL_TIMESTAMPS", "hora_real_fin")
                continue

            # 10..13 on actual interval and optional scheduled timestamps
            ts_errors: list[tuple[str, str]] = []
            real_iv, real_err = resolve_case_interval(
                resolved_win,
                raw_r_start,
                raw_r_end,
                start_field="hora_real_inicio",
                end_field="hora_real_fin",
                source_format=blk_fmt,
            )
            if real_err is not None:
                ts_errors.append(real_err)

            raw_p_start = (row.get("hora_prog_inicio") or "").strip()
            raw_p_end = (row.get("hora_prog_fin") or "").strip()
            prog_anchor_sec: int | None = None
            prog_sub_count = 0

            if raw_p_start and raw_p_end:
                prog_iv, prog_err = resolve_case_interval(
                    resolved_win,
                    raw_p_start,
                    raw_p_end,
                    start_field="hora_prog_inicio",
                    end_field="hora_prog_fin",
                    source_format=blk_fmt,
                )
                if prog_err is not None:
                    ts_errors.append(prog_err)
                elif prog_iv is not None:
                    prog_anchor_sec = prog_iv.s_sec
                    prog_sub_count = prog_iv.subminute_count
            elif raw_p_start:
                p_sec, p_sub, p_err = resolve_single_case_timestamp(
                    resolved_win,
                    raw_p_start,
                    field="hora_prog_inicio",
                    source_format=blk_fmt,
                )
                if p_err is not None:
                    ts_errors.append(p_err)
                else:
                    prog_anchor_sec = p_sec
                    prog_sub_count = p_sub
            elif raw_p_end:
                _, p_sub, p_err = resolve_single_case_timestamp(
                    resolved_win,
                    raw_p_end,
                    field="hora_prog_fin",
                    source_format=blk_fmt,
                )
                if p_err is not None:
                    ts_errors.append(p_err)
                else:
                    prog_sub_count = p_sub

            if ts_errors or real_iv is None:
                err_reason, err_field = _select_highest_precedence_error(ts_errors)
                recorder.record(row_index, err_reason, err_field)
                continue

            # 14. DUPLICATE_CASE_ID (evaluated LAST, valid rows only)
            dup_key = (fecha_iso, pabellon, bloque_id, case_id_anon)
            if dup_key in seen_case_ids:
                recorder.record(row_index, "DUPLICATE_CASE_ID", "case_id_anon")
                continue

            existing_win = block_windows.get(block_key)
            if (
                existing_win is not None
                and existing_win.window_signature != resolved_win.window_signature
            ):
                raise ValueError("Inconsistent block window")

            seen_case_ids.add(dup_key)
            block_windows[block_key] = resolved_win
            if esp_val and block_key not in block_specialties:
                block_specialties[block_key] = esp_val
            observed_rooms_by_date[fecha_iso].add(pabellon)

            cases_by_block[block_key].append(
                _ValidatedCaseRecord(
                    row_index=row_index,
                    fecha_iso=fecha_iso,
                    pabellon=pabellon,
                    bloque_id=bloque_id,
                    case_id_anon=case_id_anon,
                    status="REALIZADA",
                    especialidad=esp_val,
                    equipo_anon=equipo_val,
                    s_min=real_iv.s_min,
                    e_min=real_iv.e_min,
                    anchor_t_sec=prog_anchor_sec if prog_anchor_sec is not None else real_iv.s_sec,
                    cause_category=None,
                    raw_ceye=(row.get("hora_liberacion_ceye") or "").strip(),
                    raw_consignment=(row.get("hora_check_consignacion") or "").strip(),
                    subminute_count=real_iv.subminute_count + prog_sub_count,
                )
            )
            valid_rows += 1
            continue

        # status_norm == "SUSPENDIDA"
        # 9. MISSING_SCHEDULED_WINDOW
        raw_p_start = (row.get("hora_prog_inicio") or "").strip()
        raw_p_end = (row.get("hora_prog_fin") or "").strip()
        if not raw_p_start:
            recorder.record(row_index, "MISSING_SCHEDULED_WINDOW", "hora_prog_inicio")
            continue
        if not raw_p_end:
            recorder.record(row_index, "MISSING_SCHEDULED_WINDOW", "hora_prog_fin")
            continue

        # 10..13 on scheduled interval
        prog_iv, prog_err = resolve_case_interval(
            resolved_win,
            raw_p_start,
            raw_p_end,
            start_field="hora_prog_inicio",
            end_field="hora_prog_fin",
            source_format=blk_fmt,
        )
        if prog_err is not None or prog_iv is None:
            assert prog_err is not None
            recorder.record(row_index, prog_err[0], prog_err[1])
            continue

        # 14. DUPLICATE_CASE_ID (evaluated LAST, valid rows only)
        dup_key = (fecha_iso, pabellon, bloque_id, case_id_anon)
        if dup_key in seen_case_ids:
            recorder.record(row_index, "DUPLICATE_CASE_ID", "case_id_anon")
            continue

        existing_win = block_windows.get(block_key)
        if (
            existing_win is not None
            and existing_win.window_signature != resolved_win.window_signature
        ):
            raise ValueError("Inconsistent block window")

        seen_case_ids.add(dup_key)
        block_windows[block_key] = resolved_win
        if esp_val and block_key not in block_specialties:
            block_specialties[block_key] = esp_val
        observed_rooms_by_date[fecha_iso].add(pabellon)

        cases_by_block[block_key].append(
            _ValidatedCaseRecord(
                row_index=row_index,
                fecha_iso=fecha_iso,
                pabellon=pabellon,
                bloque_id=bloque_id,
                case_id_anon=case_id_anon,
                status="SUSPENDIDA",
                especialidad=esp_val,
                equipo_anon=equipo_val,
                s_min=prog_iv.s_min,
                e_min=prog_iv.e_min,
                anchor_t_sec=prog_iv.s_sec,
                cause_category=classify_suspension_cause(row.get("causa_suspension")),
                raw_ceye=(row.get("hora_liberacion_ceye") or "").strip(),
                raw_consignment=(row.get("hora_check_consignacion") or "").strip(),
                subminute_count=prog_iv.subminute_count,
            )
        )
        valid_rows += 1

    # Fail-closed coexistence check: BLOQUE_VACIO + any valid case in same block
    for empty_key in sorted(empty_marker_blocks):
        if cases_by_block.get(empty_key):
            raise ValueError("BLOQUE_VACIO cannot coexist with case rows in same block")

    # I5 row accounting for or_blocks
    intake_acc = IntakeAccounting(
        raw_rows=len(blk_rows),
        valid_rows=valid_rows,
        quarantined_rows=recorder.total,
    )
    if intake_acc.row_delta != 0 or sum(recorder.reasons_dict().values()) != recorder.total:
        raise RuntimeError("OR blocks row conservation violation (I5)")

    # Audited block set: all blocks with valid rows OR present in calendar
    audited_keys = sorted(block_windows.keys())

    # Global accumulators
    g_asignado = Decimal("0")
    g_ocupado_en_bloque = Decimal("0")
    g_ocupado_total = Decimal("0")
    g_ocupado_anticipado = Decimal("0")
    g_no_ocupado_anticipado = Decimal("0")
    g_anticipado_total = Decimal("0")
    g_sobretiempo_ocupado = Decimal("0")
    g_sobretiempo_no_ocupado = Decimal("0")
    g_sobretiempo_total = Decimal("0")
    g_atraso_primer_caso = Decimal("0")
    g_recambio_en_bloque = Decimal("0")
    g_tiempo_muerto = Decimal("0")
    g_susp_ceye = Decimal("0")
    g_susp_insumo = Decimal("0")
    g_susp_otra = Decimal("0")
    g_susp_recuperado = Decimal("0")
    g_susp_in_block_union = Decimal("0")
    g_raw_executed_sum = Decimal("0")
    g_solapamiento_raw = Decimal("0")

    total_executed_cases = 0
    total_suspended_cases = 0
    fcots_evaluated_blocks = 0
    fcots_on_time_blocks = 0
    subminute_normalized_timestamps = 0
    invalid_buffer_timestamps_count = 0

    bloques_dia: list[dict[str, Any]] = []
    suspensions: list[dict[str, Any]] = []
    turnover_gaps: list[dict[str, Any]] = []
    dbr_buffers: list[dict[str, Any]] = []
    alerts: list[dict[str, Any]] = []

    assigned_by_room_date: dict[tuple[str, str], Decimal] = defaultdict(lambda: Decimal("0"))

    for block_key in audited_keys:
        fecha_iso, pabellon, bloque_id = block_key
        win = block_windows[block_key]
        especialidad = block_specialties.get(block_key) or "SIN_ESPECIALIDAD"
        subminute_normalized_timestamps += win.subminute_count

        b_start = win.b_start_min
        b_end = win.b_end_min
        m_asignado = Decimal(b_end - b_start)
        if m_asignado <= Decimal("0"):
            raise RuntimeError("Non-positive block assigned minutes after window validation")

        assigned_by_room_date[(pabellon, fecha_iso)] += m_asignado

        block_cases = cases_by_block.get(block_key, [])
        exec_cases = [c for c in block_cases if c.status == "REALIZADA"]
        susp_cases = [c for c in block_cases if c.status == "SUSPENDIDA"]
        total_executed_cases += len(exec_cases)
        total_suspended_cases += len(susp_cases)

        raw_exec_intervals = [(c.s_min, c.e_min) for c in exec_cases]
        raw_exec_sum_int = sum(e - s for s, e in raw_exec_intervals)
        u_occ = _merge_intervals(raw_exec_intervals)
        m_ocupado_total_int = _sum_intervals(u_occ)
        m_solapamiento_raw_int = raw_exec_sum_int - m_ocupado_total_int

        m_raw_exec = Decimal(raw_exec_sum_int)
        m_ocupado_total = Decimal(m_ocupado_total_int)
        m_solapamiento_raw = Decimal(m_solapamiento_raw_int)

        if m_solapamiento_raw < Decimal("0"):
            raise RuntimeError("Negative raw overlap minutes")

        has_exec = len(u_occ) > 0
        if has_exec:
            t_first_any = u_occ[0][0]
            t_last_any = u_occ[-1][1]
            t_min = min(b_start, t_first_any)
            t_max = max(b_end, t_last_any)
        else:
            t_first_any = b_start
            t_last_any = b_start
            t_min = b_start
            t_max = b_end

        u_in = _clip_intervals(u_occ, b_start, b_end)
        has_u_in = len(u_in) > 0

        susp_ceye_merged = _merge_intervals(
            [(c.s_min, c.e_min) for c in susp_cases if c.cause_category == "CEYE_ESTERILIZACION"]
        )
        susp_insumo_merged = _merge_intervals(
            [
                (c.s_min, c.e_min)
                for c in susp_cases
                if c.cause_category == "INSUMO_CAJA_CONSIGNACION"
            ]
        )
        susp_all_merged = _merge_intervals([(c.s_min, c.e_min) for c in susp_cases])
        susp_in_block = _clip_intervals(susp_all_merged, b_start, b_end)
        m_susp_in_block_union = Decimal(_sum_intervals(susp_in_block))

        # Exact sweep-line grid inside W_b = [b_start, b_end)
        grid_points: set[int] = {b_start, b_end}
        for pt_s, pt_e in u_occ:
            if b_start <= pt_s <= b_end:
                grid_points.add(pt_s)
            if b_start <= pt_e <= b_end:
                grid_points.add(pt_e)
        for c in susp_cases:
            if b_start <= c.s_min <= b_end:
                grid_points.add(c.s_min)
            if b_start <= c.e_min <= b_end:
                grid_points.add(c.e_min)
        sorted_grid = sorted(grid_points)

        occ_in_blk_int = 0
        susp_ceye_int = 0
        susp_insumo_int = 0
        susp_otra_int = 0
        susp_recov_int = 0
        fcots_susp_overlap_int = 0
        fcots_delay_blk_int = 0
        turnover_blk_int = 0
        dead_time_int = 0

        for xr, xr1 in zip(sorted_grid, sorted_grid[1:]):
            seg_len = xr1 - xr
            if seg_len <= 0:
                continue
            in_occ = _is_segment_covered(xr, xr1, u_in)
            in_susp_any = _is_segment_covered(xr, xr1, susp_in_block)

            if in_occ:
                occ_in_blk_int += seg_len
                if in_susp_any:
                    susp_recov_int += seg_len
            elif in_susp_any:
                if has_u_in and xr1 <= t_first_any:
                    fcots_susp_overlap_int += seg_len
                if _is_segment_covered(xr, xr1, susp_ceye_merged):
                    susp_ceye_int += seg_len
                elif _is_segment_covered(xr, xr1, susp_insumo_merged):
                    susp_insumo_int += seg_len
                else:
                    susp_otra_int += seg_len
            elif has_u_in and xr1 <= t_first_any:
                fcots_delay_blk_int += seg_len
            elif has_u_in and t_first_any <= xr and xr1 <= t_last_any:
                turnover_blk_int += seg_len
            else:
                dead_time_int += seg_len

        m_ocupado_en_bloque = Decimal(occ_in_blk_int)
        m_susp_ceye = Decimal(susp_ceye_int)
        m_susp_insumo = Decimal(susp_insumo_int)
        m_susp_otra = Decimal(susp_otra_int)
        m_susp_total = m_susp_ceye + m_susp_insumo + m_susp_otra
        m_susp_recuperado = Decimal(susp_recov_int)
        m_fcots_susp_overlap = Decimal(fcots_susp_overlap_int)
        m_atraso_primer_caso = Decimal(fcots_delay_blk_int)
        m_recambio_en_bloque = Decimal(turnover_blk_int)
        m_tiempo_muerto = Decimal(dead_time_int)

        # Out-of-block extensions: pre-block E_b = [t_min, b_start), post-block O_b = [b_end, t_max)
        m_anticipado_total = Decimal(b_start - t_min)
        m_ocupado_anticipado = Decimal(_sum_intervals(_clip_intervals(u_occ, t_min, b_start)))
        m_no_ocupado_anticipado = m_anticipado_total - m_ocupado_anticipado

        m_sobretiempo_total = Decimal(t_max - b_end)
        m_sobretiempo_ocupado = Decimal(_sum_intervals(_clip_intervals(u_occ, b_end, t_max)))
        m_sobretiempo_no_ocupado = m_sobretiempo_total - m_sobretiempo_ocupado

        # Verify conservation identities I1..I4 fail-closed per block-day
        delta_i1 = abs(
            m_asignado
            - (
                m_ocupado_en_bloque
                + m_atraso_primer_caso
                + m_recambio_en_bloque
                + m_tiempo_muerto
                + m_susp_ceye
                + m_susp_insumo
                + m_susp_otra
            )
        )
        delta_i2 = abs(
            (m_asignado + m_anticipado_total + m_sobretiempo_total)
            - (
                m_ocupado_total
                + m_atraso_primer_caso
                + m_recambio_en_bloque
                + m_tiempo_muerto
                + m_susp_total
                + m_no_ocupado_anticipado
                + m_sobretiempo_no_ocupado
            )
        )
        delta_i3 = abs(m_raw_exec - (m_ocupado_total + m_solapamiento_raw))
        delta_i4 = abs(m_susp_in_block_union - (m_susp_total + m_susp_recuperado))

        if (
            delta_i1 != Decimal("0")
            or delta_i2 != Decimal("0")
            or delta_i3 != Decimal("0")
            or delta_i4 != Decimal("0")
        ):
            raise RuntimeError(
                f"Block conservation violation for {fecha_iso}/{pabellon}/{bloque_id}: "
                f"I1={delta_i1}, I2={delta_i2}, I3={delta_i3}, I4={delta_i4}"
            )

        # Accumulate globals
        g_asignado += m_asignado
        g_ocupado_en_bloque += m_ocupado_en_bloque
        g_ocupado_total += m_ocupado_total
        g_ocupado_anticipado += m_ocupado_anticipado
        g_no_ocupado_anticipado += m_no_ocupado_anticipado
        g_anticipado_total += m_anticipado_total
        g_sobretiempo_ocupado += m_sobretiempo_ocupado
        g_sobretiempo_no_ocupado += m_sobretiempo_no_ocupado
        g_sobretiempo_total += m_sobretiempo_total
        g_atraso_primer_caso += m_atraso_primer_caso
        g_recambio_en_bloque += m_recambio_en_bloque
        g_tiempo_muerto += m_tiempo_muerto
        g_susp_ceye += m_susp_ceye
        g_susp_insumo += m_susp_insumo
        g_susp_otra += m_susp_otra
        g_susp_recuperado += m_susp_recuperado
        g_susp_in_block_union += m_susp_in_block_union
        g_raw_executed_sum += m_raw_exec
        g_solapamiento_raw += m_solapamiento_raw

        # Operational FCOTS indicator
        fcots_raw_delay_min: Decimal | None = None
        fcots_on_time: bool | None = None
        if has_exec:
            fcots_raw_delay_min = Decimal(max(0, t_first_any - b_start))
            fcots_on_time = fcots_raw_delay_min <= fcots_tolerance_min
            fcots_evaluated_blocks += 1
            if fcots_on_time:
                fcots_on_time_blocks += 1
            if not fcots_on_time:
                alerts.append(
                    {
                        "alert": "FCOTS_LATE_START",
                        "fecha": fecha_iso,
                        "pabellon": pabellon,
                        "bloque_id": bloque_id,
                        "especialidad": especialidad,
                        "fcots_raw_delay_min": str(fcots_raw_delay_min),
                        "fcots_suspended_overlap_min": str(m_fcots_susp_overlap),
                        "atraso_primer_caso_min": str(m_atraso_primer_caso),
                        "fcots_tolerance_min": str(fcots_tolerance_min),
                        "impact_minutes": str(m_atraso_primer_caso),
                    }
                )

        # Empty assigned block alert (100% dead time)
        is_empty_block = (not has_exec) and (m_susp_total == Decimal("0"))
        if is_empty_block:
            alerts.append(
                {
                    "alert": "EMPTY_ASSIGNED_BLOCK",
                    "fecha": fecha_iso,
                    "pabellon": pabellon,
                    "bloque_id": bloque_id,
                    "especialidad": especialidad,
                    "assigned_minutes": str(m_asignado),
                    "impact_minutes": str(m_asignado),
                }
            )

        # Overtime alert
        if m_sobretiempo_total > Decimal("0"):
            alerts.append(
                {
                    "alert": "BLOCK_OVERTIME",
                    "fecha": fecha_iso,
                    "pabellon": pabellon,
                    "bloque_id": bloque_id,
                    "especialidad": especialidad,
                    "overtime_total_min": str(m_sobretiempo_total),
                    "overtime_occupied_min": str(m_sobretiempo_ocupado),
                    "impact_minutes": str(m_sobretiempo_total),
                }
            )

        # Overlapping executed cases alert
        if m_solapamiento_raw > Decimal("0"):
            alerts.append(
                {
                    "alert": "OVERLAPPING_EXECUTED_CASES",
                    "fecha": fecha_iso,
                    "pabellon": pabellon,
                    "bloque_id": bloque_id,
                    "especialidad": especialidad,
                    "overlap_minutes": str(m_solapamiento_raw),
                    "impact_minutes": str(m_solapamiento_raw),
                }
            )

        # Turnover gaps between consecutive disjoint executed intervals
        for gap_idx, (prev_iv, next_iv) in enumerate(zip(u_occ, u_occ[1:]), start=1):
            g_start, g_end = prev_iv[1], next_iv[0]
            raw_gap_int = g_end - g_start
            susp_overlap_int = _sum_intervals(_clip_intervals(susp_all_merged, g_start, g_end))
            net_turnover_int = raw_gap_int - susp_overlap_int
            raw_gap_dec = Decimal(raw_gap_int)
            susp_overlap_dec = Decimal(susp_overlap_int)
            net_turnover_dec = Decimal(net_turnover_int)
            excess_dec = max(Decimal("0"), net_turnover_dec - turnover_target_min)
            alert_triggered = net_turnover_dec > turnover_alert_min

            turnover_gaps.append(
                {
                    "fecha": fecha_iso,
                    "pabellon": pabellon,
                    "bloque_id": bloque_id,
                    "especialidad": especialidad,
                    "gap_index": gap_idx,
                    "gap_start": _format_minute_clock(g_start),
                    "gap_end": _format_minute_clock(g_end),
                    "raw_gap_min": str(raw_gap_dec),
                    "suspended_overlap_min": str(susp_overlap_dec),
                    "net_turnover_min": str(net_turnover_dec),
                    "turnover_target_min": str(turnover_target_min),
                    "turnover_alert_min": str(turnover_alert_min),
                    "excess_over_target_min": str(excess_dec),
                    "alert_triggered": alert_triggered,
                }
            )
            if alert_triggered:
                alerts.append(
                    {
                        "alert": "TURNOVER_DELAY",
                        "fecha": fecha_iso,
                        "pabellon": pabellon,
                        "bloque_id": bloque_id,
                        "especialidad": especialidad,
                        "gap_index": gap_idx,
                        "net_turnover_min": str(net_turnover_dec),
                        "turnover_alert_min": str(turnover_alert_min),
                        "excess_over_target_min": str(excess_dec),
                        "impact_minutes": str(excess_dec),
                    }
                )

        # Suspension records & alerts (strictly zero raw causa_suspension text)
        for sc in susp_cases:
            assert sc.cause_category is not None
            sched_dur = Decimal(sc.e_min - sc.s_min)
            in_blk_sched = Decimal(
                _sum_intervals(_clip_intervals([(sc.s_min, sc.e_min)], b_start, b_end))
            )
            recov = Decimal(_sum_intervals(_clip_intervals(u_in, sc.s_min, sc.e_min)))
            unrecov = in_blk_sched - recov

            suspensions.append(
                {
                    "fecha": fecha_iso,
                    "pabellon": pabellon,
                    "bloque_id": bloque_id,
                    "case_id_anon": sc.case_id_anon,
                    "especialidad": sc.especialidad or especialidad,
                    "cause_category": sc.cause_category,
                    "scheduled_start": _format_minute_clock(sc.s_min),
                    "scheduled_end": _format_minute_clock(sc.e_min),
                    "scheduled_duration_min": str(sched_dur),
                    "in_block_scheduled_min": str(in_blk_sched),
                    "recovered_min": str(recov),
                    "unrecovered_min": str(unrecov),
                }
            )
            alerts.append(
                {
                    "alert": f"SUSPENSION_{sc.cause_category}",
                    "fecha": fecha_iso,
                    "pabellon": pabellon,
                    "bloque_id": bloque_id,
                    "case_id_anon": sc.case_id_anon,
                    "especialidad": sc.especialidad or especialidad,
                    "cause_category": sc.cause_category,
                    "in_block_scheduled_min": str(in_blk_sched),
                    "recovered_min": str(recov),
                    "unrecovered_min": str(unrecov),
                    "impact_minutes": str(unrecov),
                }
            )

        # DBR pre-operative buffer evaluation across all valid cases in block
        for bc in block_cases:
            subminute_normalized_timestamps += bc.subminute_count
            for raw_buf, buf_type, target_min, alert_code in (
                (
                    bc.raw_ceye,
                    "CEYE_T_MINUS_180",
                    DBR_CEYE_TARGET_MIN,
                    "DBR_CEYE_BUFFER_BREACH",
                ),
                (
                    bc.raw_consignment,
                    "CONSIGNMENT_T_MINUS_120",
                    DBR_CONSIGNMENT_TARGET_MIN,
                    "DBR_CONSIGNMENT_BUFFER_BREACH",
                ),
            ):
                if not raw_buf:
                    continue
                lead_min, is_valid, buf_sub = resolve_buffer_lead_minutes(
                    win,
                    bc.anchor_t_sec,
                    raw_buf,
                    source_format=blk_fmt,
                )
                if not is_valid:
                    invalid_buffer_timestamps_count += 1
                    continue
                assert lead_min is not None
                subminute_normalized_timestamps += buf_sub
                is_breach = lead_min < target_min
                deficit = max(Decimal("0"), target_min - lead_min)
                dbr_buffers.append(
                    {
                        "fecha": fecha_iso,
                        "pabellon": pabellon,
                        "bloque_id": bloque_id,
                        "case_id_anon": bc.case_id_anon,
                        "estado_caso": bc.status,
                        "especialidad": bc.especialidad or especialidad,
                        "buffer_type": buf_type,
                        "target_lead_min": str(target_min),
                        "actual_lead_min": str(lead_min),
                        "deficit_min": str(deficit),
                        "status": "BREACH" if is_breach else "ON_TIME",
                    }
                )
                if is_breach:
                    alerts.append(
                        {
                            "alert": alert_code,
                            "fecha": fecha_iso,
                            "pabellon": pabellon,
                            "bloque_id": bloque_id,
                            "case_id_anon": bc.case_id_anon,
                            "especialidad": bc.especialidad or especialidad,
                            "buffer_type": buf_type,
                            "target_lead_min": str(target_min),
                            "actual_lead_min": str(lead_min),
                            "deficit_min": str(deficit),
                            "impact_minutes": str(deficit),
                        }
                    )

        # Optional per-block CLP valuation
        unproductive_in_block = m_tiempo_muerto + m_atraso_primer_caso + m_susp_total
        blk_idle_cost = (
            quantize_2(unproductive_in_block * idle_cost_clp_hr / Decimal("60"))
            if idle_cost_clp_hr is not None
            else None
        )
        blk_overtime_cost = (
            quantize_2(m_sobretiempo_total * overtime_cost_clp_hr / Decimal("60"))
            if overtime_cost_clp_hr is not None
            else None
        )

        in_block_util_pct = quantize_2(m_ocupado_en_bloque * Decimal("100") / m_asignado)
        total_util_pct = quantize_2(m_ocupado_total * Decimal("100") / m_asignado)

        bloques_dia.append(
            {
                "fecha": fecha_iso,
                "pabellon": pabellon,
                "bloque_id": bloque_id,
                "especialidad": especialidad,
                "hora_inicio_bloque": _format_minute_clock(b_start),
                "hora_fin_bloque": _format_minute_clock(b_end),
                "casos_realizados": len(exec_cases),
                "casos_suspendidos": len(susp_cases),
                "minutos_asignados": str(m_asignado),
                "tiempo_ocupado_en_bloque_min": str(m_ocupado_en_bloque),
                "tiempo_ocupado_total_min": str(m_ocupado_total),
                "tiempo_ocupado_anticipado_min": str(m_ocupado_anticipado),
                "tiempo_no_ocupado_anticipado_min": str(m_no_ocupado_anticipado),
                "minutos_anticipado_total": str(m_anticipado_total),
                "sobretiempo_ocupado_min": str(m_sobretiempo_ocupado),
                "sobretiempo_no_ocupado_min": str(m_sobretiempo_no_ocupado),
                "sobretiempo_total_min": str(m_sobretiempo_total),
                "has_in_block_execution": has_u_in,
                "atraso_primer_caso_min": str(m_atraso_primer_caso),
                "fcots_raw_delay_min": (
                    str(fcots_raw_delay_min) if fcots_raw_delay_min is not None else None
                ),
                "fcots_suspended_overlap_min": (
                    str(m_fcots_susp_overlap) if fcots_raw_delay_min is not None else None
                ),
                "fcots_on_time": fcots_on_time,
                "recambio_en_bloque_min": str(m_recambio_en_bloque),
                "tiempo_muerto_min": str(m_tiempo_muerto),
                "minutos_suspendidos_ceye_min": str(m_susp_ceye),
                "minutos_suspendidos_insumo_caja_min": str(m_susp_insumo),
                "minutos_suspendidos_otra_min": str(m_susp_otra),
                "minutos_suspendidos_total_min": str(m_susp_total),
                "minutos_suspendidos_recuperados_min": str(m_susp_recuperado),
                "solapamiento_raw_min": str(m_solapamiento_raw),
                "utilizacion_en_bloque_pct": in_block_util_pct,
                "utilizacion_total_pct": total_util_pct,
                "idle_cost_clp": blk_idle_cost,
                "overtime_cost_clp": blk_overtime_cost,
                "conserved": True,
            }
        )

    # Global conservation verification I1..I5 fail-closed
    g_susp_total = g_susp_ceye + g_susp_insumo + g_susp_otra
    g_delta_i1 = abs(
        g_asignado
        - (
            g_ocupado_en_bloque
            + g_atraso_primer_caso
            + g_recambio_en_bloque
            + g_tiempo_muerto
            + g_susp_ceye
            + g_susp_insumo
            + g_susp_otra
        )
    )
    g_delta_i2 = abs(
        (g_asignado + g_anticipado_total + g_sobretiempo_total)
        - (
            g_ocupado_total
            + g_atraso_primer_caso
            + g_recambio_en_bloque
            + g_tiempo_muerto
            + g_susp_total
            + g_no_ocupado_anticipado
            + g_sobretiempo_no_ocupado
        )
    )
    g_delta_i3 = abs(g_raw_executed_sum - (g_ocupado_total + g_solapamiento_raw))
    g_delta_i4 = abs(g_susp_in_block_union - (g_susp_total + g_susp_recuperado))
    g_delta_i5 = intake_acc.row_delta

    if (
        g_delta_i1 != Decimal("0")
        or g_delta_i2 != Decimal("0")
        or g_delta_i3 != Decimal("0")
        or g_delta_i4 != Decimal("0")
        or g_delta_i5 != 0
    ):
        raise RuntimeError(
            f"Global conservation violation: I1={g_delta_i1}, I2={g_delta_i2}, "
            f"I3={g_delta_i3}, I4={g_delta_i4}, I5={g_delta_i5}"
        )

    # Core integrity checks (AUD-308)
    stale_node_alerts: list[dict[str, Any]] = []
    if block_calendar_file is not None:
        for cal_date in sorted(calendar_rooms_by_date):
            stale_node_alerts.extend(
                detect_stale_nodes(
                    expected_ids=calendar_rooms_by_date[cal_date],
                    observed_ids_by_period={cal_date: observed_rooms_by_date.get(cal_date, set())},
                    context_meta={"source": "or_block_calendar"},
                )
            )
    elif len(observed_rooms_by_date) >= 2:
        all_observed_rooms: set[str] = set()
        for room_set in observed_rooms_by_date.values():
            all_observed_rooms |= room_set
        stale_node_alerts = detect_stale_nodes(
            expected_ids=all_observed_rooms,
            observed_ids_by_period=observed_rooms_by_date,
            context_meta={"source": "or_blocks"},
        )

    capacity_series: dict[str, list[tuple[str, Decimal]]] = defaultdict(list)
    for (room_id, f_iso), assigned_min in sorted(assigned_by_room_date.items()):
        capacity_series[room_id].append((f_iso, assigned_min))
    capacity_drop_alerts = detect_capacity_drop_anomalies(
        capacity_series,
        drop_threshold=CAPACITY_DROP_THRESHOLD,
        min_baseline=CAPACITY_DROP_MIN_BASELINE_MIN,
        context_meta={"metric": "assigned_minutes"},
    )

    # Global rates & optional financial valuation
    global_in_block_util_pct = (
        quantize_2(g_ocupado_en_bloque * Decimal("100") / g_asignado)
        if g_asignado > Decimal("0")
        else "0.00"
    )
    global_total_util_pct = (
        quantize_2(g_ocupado_total * Decimal("100") / g_asignado)
        if g_asignado > Decimal("0")
        else "0.00"
    )
    fcots_rate_pct = (
        quantize_2(Decimal(fcots_on_time_blocks) * Decimal("100") / Decimal(fcots_evaluated_blocks))
        if fcots_evaluated_blocks > 0
        else None
    )

    g_unproductive_in_block = g_tiempo_muerto + g_atraso_primer_caso + g_susp_total
    has_parametric_rates = idle_cost_clp_hr is not None or overtime_cost_clp_hr is not None
    financial_valuation: dict[str, Any] = {
        "valuation_basis": (
            "PARAMETRIC_USER_SUPPLIED_RATE" if has_parametric_rates else "MINUTES_ONLY"
        ),
        "idle_cost_clp_hr": str(idle_cost_clp_hr) if idle_cost_clp_hr is not None else None,
        "overtime_cost_clp_hr": (
            str(overtime_cost_clp_hr) if overtime_cost_clp_hr is not None else None
        ),
        "idle_opportunity_cost_clp": (
            quantize_2(g_unproductive_in_block * idle_cost_clp_hr / Decimal("60"))
            if idle_cost_clp_hr is not None
            else None
        ),
        "suspension_cost_clp": (
            quantize_2(g_susp_total * idle_cost_clp_hr / Decimal("60"))
            if idle_cost_clp_hr is not None
            else None
        ),
        "dead_time_cost_clp": (
            quantize_2(g_tiempo_muerto * idle_cost_clp_hr / Decimal("60"))
            if idle_cost_clp_hr is not None
            else None
        ),
        "fcots_delay_cost_clp": (
            quantize_2(g_atraso_primer_caso * idle_cost_clp_hr / Decimal("60"))
            if idle_cost_clp_hr is not None
            else None
        ),
        "overtime_cost_clp": (
            quantize_2(g_sobretiempo_total * overtime_cost_clp_hr / Decimal("60"))
            if overtime_cost_clp_hr is not None
            else None
        ),
        "overtime_occupied_cost_clp": (
            quantize_2(g_sobretiempo_ocupado * overtime_cost_clp_hr / Decimal("60"))
            if overtime_cost_clp_hr is not None
            else None
        ),
    }

    alerts.sort(
        key=lambda a: (
            str(a.get("fecha", "")),
            str(a.get("pabellon", "")),
            str(a.get("bloque_id", "")),
            str(a.get("alert", "")),
            str(a.get("case_id_anon", "")),
            int(a.get("gap_index", 0)),
        )
    )

    ceye_bufs = [b for b in dbr_buffers if b["buffer_type"] == "CEYE_T_MINUS_180"]
    cons_bufs = [b for b in dbr_buffers if b["buffer_type"] == "CONSIGNMENT_T_MINUS_120"]

    result: dict[str, Any] = {
        "schema": "valar-a3-or-block-audit/1",
        "source_file": blocks_path.name,
        "file_format": blk_fmt,
        "erp_profile_requested": erp_profile,
        "erp_profile_resolved": blk_spec.profile,
        "parameters": {
            "fcots_tolerance_min": str(fcots_tolerance_min),
            "turnover_target_min": str(turnover_target_min),
            "turnover_alert_min": str(turnover_alert_min),
            "idle_cost_clp_hr": str(idle_cost_clp_hr) if idle_cost_clp_hr is not None else None,
            "overtime_cost_clp_hr": (
                str(overtime_cost_clp_hr) if overtime_cost_clp_hr is not None else None
            ),
        },
        "raw_rows": intake_acc.raw_rows,
        "valid_rows": intake_acc.valid_rows,
        "quarantined_rows": intake_acc.quarantined_rows,
        "quarantine_reasons": recorder.reasons_dict(),
        "quarantined_details": recorder.details_list(),
        "quarantined_details_truncated": recorder.truncated,
        "calendar_accounting": calendar_accounting,
        "blocks_audited": len(bloques_dia),
        "total_executed_cases": total_executed_cases,
        "total_suspended_cases": total_suspended_cases,
        "subminute_normalized_timestamps": subminute_normalized_timestamps,
        "invalid_buffer_timestamps_count": invalid_buffer_timestamps_count,
        "summary_minutes": {
            "minutos_asignados": str(g_asignado),
            "tiempo_ocupado_en_bloque_min": str(g_ocupado_en_bloque),
            "tiempo_ocupado_total_min": str(g_ocupado_total),
            "tiempo_ocupado_anticipado_min": str(g_ocupado_anticipado),
            "tiempo_no_ocupado_anticipado_min": str(g_no_ocupado_anticipado),
            "minutos_anticipado_total": str(g_anticipado_total),
            "sobretiempo_ocupado_min": str(g_sobretiempo_ocupado),
            "sobretiempo_no_ocupado_min": str(g_sobretiempo_no_ocupado),
            "sobretiempo_total_min": str(g_sobretiempo_total),
            "atraso_primer_caso_min": str(g_atraso_primer_caso),
            "recambio_en_bloque_min": str(g_recambio_en_bloque),
            "tiempo_muerto_min": str(g_tiempo_muerto),
            "minutos_suspendidos_ceye_min": str(g_susp_ceye),
            "minutos_suspendidos_insumo_caja_min": str(g_susp_insumo),
            "minutos_suspendidos_otra_min": str(g_susp_otra),
            "minutos_suspendidos_total_min": str(g_susp_total),
            "minutos_suspendidos_recuperados_min": str(g_susp_recuperado),
            "solapamiento_raw_min": str(g_solapamiento_raw),
        },
        "kpis": {
            "utilizacion_en_bloque_pct": global_in_block_util_pct,
            "utilizacion_total_pct": global_total_util_pct,
            "fcots_evaluated_blocks": fcots_evaluated_blocks,
            "fcots_on_time_blocks": fcots_on_time_blocks,
            "fcots_rate_pct": fcots_rate_pct,
            "turnover_gaps_count": len(turnover_gaps),
            "turnover_delays_count": sum(1 for g in turnover_gaps if g["alert_triggered"]),
            "dbr_ceye_checked": len(ceye_bufs),
            "dbr_ceye_breaches": sum(1 for b in ceye_bufs if b["status"] == "BREACH"),
            "dbr_consignment_checked": len(cons_bufs),
            "dbr_consignment_breaches": sum(1 for b in cons_bufs if b["status"] == "BREACH"),
        },
        "financial_valuation": financial_valuation,
        "conservation": {
            "I1_delta_min": str(g_delta_i1),
            "I2_delta_min": str(g_delta_i2),
            "I3_delta_min": str(g_delta_i3),
            "I4_delta_min": str(g_delta_i4),
            "I5_row_delta": g_delta_i5,
            "conserved": True,
        },
        "bloques_dia": bloques_dia,
        "suspensions": suspensions,
        "turnover_gaps": turnover_gaps,
        "dbr_buffers": dbr_buffers,
        "alerts": alerts,
        "integrity": {
            "stale_node_alerts": stale_node_alerts,
            "capacity_drop_alerts": capacity_drop_alerts,
        },
    }
    assert_no_floats(result)
    assert_no_phi_or_samd(result)
    result["canonical_sha256"] = canonical_sha256(result)
    return result


__all__ = [
    "CAPACITY_DROP_MIN_BASELINE_MIN",
    "CAPACITY_DROP_THRESHOLD",
    "DBR_CEYE_TARGET_MIN",
    "DBR_CONSIGNMENT_TARGET_MIN",
    "SUSPENSION_CAUSE_PRECEDENCE",
    "audit_or_blocks",
    "classify_suspension_cause",
    "normalize_case_status",
    "validate_audit_parameters",
]
