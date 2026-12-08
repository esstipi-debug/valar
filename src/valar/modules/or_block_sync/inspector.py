"""Read-Only Fail-Closed Pre-Flight File Inspector for Module A3 (OR Block Sync).

Validates file format, XLSX worksheet names (PHI scan), ERP profile resolution,
canonical column coverage, alias collisions, block-calendar requirement detection
(``needs_block_calendar_file``), dry-run quarantine counts (14-reason precedence),
and fail-closed ``or_block_calendar`` validation without leaking any raw cell values.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from valar.core import (
    assert_no_floats,
    assert_no_phi_or_samd,
    canonical_sha256,
    list_xlsx_sheets,
    read_table_safe,
    resolve_columns,
)

from .block_audit import normalize_case_status
from .erp_profiles import (
    OR_BLOCK_TABLE_KINDS,
    SUPPORTED_ERP_PROFILES,
    ProfileSpec,
    normalize_column_key,
    resolve_file_profile,
)
from .quarantine import DEFAULT_MAX_QUARANTINE_DETAILS, OrQuarantineRecorder
from .time_math import (
    ResolvedBlockWindow,
    parse_iso_date_strict,
    parse_time_cell,
    resolve_block_window,
    resolve_case_interval,
    resolve_single_case_timestamp,
)

OR_BLOCK_INSPECTABLE_TABLE_KINDS: tuple[str, ...] = OR_BLOCK_TABLE_KINDS
_INSPECTABLE_SET: frozenset[str] = frozenset(OR_BLOCK_INSPECTABLE_TABLE_KINDS)
_SUPPORTED_ERP_PROFILE_SET: frozenset[str] = frozenset(SUPPORTED_ERP_PROFILES)
_MAX_VALIDATION_ERRORS: int = 200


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


def _validate_calendar_rows(
    rows: Sequence[Mapping[str, str]],
    *,
    source_format: str,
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

    seen_blocks: set[tuple[str, str, str]] = set()
    for row_index, row in enumerate(rows, start=1):
        missing_field: str | None = None
        for req in ("fecha", "pabellon", "bloque_id", "hora_inicio_bloque", "hora_fin_bloque"):
            if not (row.get(req) or "").strip():
                missing_field = req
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

        fecha_val = parse_iso_date_strict(row.get("fecha"))
        if fecha_val is None:
            _append_validation_error(
                errors,
                total_counter,
                truncated_flag,
                row_index=row_index,
                code="INVALID_DATE",
                field="fecha",
            )
            continue

        win, bad_field = resolve_block_window(
            fecha_val,
            row.get("hora_inicio_bloque"),
            row.get("hora_fin_bloque"),
            source_format=source_format,
        )
        if win is None or bad_field is not None:
            _append_validation_error(
                errors,
                total_counter,
                truncated_flag,
                row_index=row_index,
                code="INVALID_BLOCK_WINDOW",
                field=bad_field or "hora_inicio_bloque",
            )
            continue

        key = (
            fecha_val.isoformat(),
            (row.get("pabellon") or "").strip(),
            (row.get("bloque_id") or "").strip(),
        )
        if key in seen_blocks:
            _append_validation_error(
                errors,
                total_counter,
                truncated_flag,
                row_index=row_index,
                code="DUPLICATE_BLOCK_KEY",
                field="bloque_id",
            )
        else:
            seen_blocks.add(key)


def _dry_run_or_blocks_rows(
    rows: Sequence[Mapping[str, str]],
    *,
    source_format: str,
    has_window_cols: bool,
    recorder: OrQuarantineRecorder,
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

    seen_case_ids: set[tuple[str, str, str, str]] = set()
    block_windows: dict[tuple[str, str, str], ResolvedBlockWindow] = {}
    empty_marker_blocks: set[tuple[str, str, str]] = set()
    case_blocks: set[tuple[str, str, str]] = set()
    coexistence_reported: set[tuple[str, str, str]] = set()

    for row_index, row in enumerate(rows, start=1):
        fecha_raw = (row.get("fecha") or "").strip()
        if not fecha_raw:
            recorder.record(row_index, "MISSING_DATE", "fecha")
            continue

        fecha_val = parse_iso_date_strict(fecha_raw)
        if fecha_val is None:
            recorder.record(row_index, "INVALID_DATE", "fecha")
            continue
        fecha_iso = fecha_val.isoformat()

        pabellon = (row.get("pabellon") or "").strip()
        if not pabellon:
            recorder.record(row_index, "MISSING_ROOM", "pabellon")
            continue

        bloque_id = (row.get("bloque_id") or "").strip()
        if not bloque_id:
            recorder.record(row_index, "MISSING_BLOCK_ID", "bloque_id")
            continue

        status_norm = normalize_case_status(row.get("estado_caso"))
        case_id_anon = (row.get("case_id_anon") or "").strip()
        if status_norm != "BLOQUE_VACIO" and not case_id_anon:
            recorder.record(row_index, "MISSING_CASE_ID", "case_id_anon")
            continue

        block_key = (fecha_iso, pabellon, bloque_id)
        resolved_win: ResolvedBlockWindow | None = None
        if has_window_cols:
            resolved_win, bad_win_field = resolve_block_window(
                fecha_val,
                row.get("hora_inicio_bloque"),
                row.get("hora_fin_bloque"),
                source_format=source_format,
            )
            if resolved_win is None or bad_win_field is not None:
                recorder.record(
                    row_index,
                    "INVALID_BLOCK_WINDOW",
                    bad_win_field or "hora_inicio_bloque",
                )
                continue

        if status_norm is None:
            recorder.record(row_index, "INVALID_CASE_STATUS", "estado_caso")
            continue

        if status_norm == "BLOQUE_VACIO":
            if resolved_win is not None:
                existing_win = block_windows.get(block_key)
                if (
                    existing_win is not None
                    and existing_win.window_signature != resolved_win.window_signature
                ):
                    _append_validation_error(
                        errors,
                        total_counter,
                        truncated_flag,
                        row_index=row_index,
                        code="INCONSISTENT_BLOCK_WINDOW",
                        field="hora_inicio_bloque",
                    )
                    continue
                block_windows[block_key] = resolved_win
            empty_marker_blocks.add(block_key)
            if block_key in case_blocks and block_key not in coexistence_reported:
                coexistence_reported.add(block_key)
                _append_validation_error(
                    errors,
                    total_counter,
                    truncated_flag,
                    row_index=row_index,
                    code="BLOQUE_VACIO_COEXISTENCE",
                    field="estado_caso",
                )
            continue

        if status_norm == "REALIZADA":
            raw_r_start = (row.get("hora_real_inicio") or "").strip()
            raw_r_end = (row.get("hora_real_fin") or "").strip()
            if not raw_r_start:
                recorder.record(row_index, "MISSING_ACTUAL_TIMESTAMPS", "hora_real_inicio")
                continue
            if not raw_r_end:
                recorder.record(row_index, "MISSING_ACTUAL_TIMESTAMPS", "hora_real_fin")
                continue

            if resolved_win is not None:
                ts_errors: list[tuple[str, str]] = []
                _, r_err = resolve_case_interval(
                    resolved_win,
                    raw_r_start,
                    raw_r_end,
                    start_field="hora_real_inicio",
                    end_field="hora_real_fin",
                    source_format=source_format,
                )
                if r_err is not None:
                    ts_errors.append(r_err)

                raw_p_start = (row.get("hora_prog_inicio") or "").strip()
                raw_p_end = (row.get("hora_prog_fin") or "").strip()
                if raw_p_start and raw_p_end:
                    _, p_err = resolve_case_interval(
                        resolved_win,
                        raw_p_start,
                        raw_p_end,
                        start_field="hora_prog_inicio",
                        end_field="hora_prog_fin",
                        source_format=source_format,
                    )
                    if p_err is not None:
                        ts_errors.append(p_err)
                elif raw_p_start:
                    _, _, p_err = resolve_single_case_timestamp(
                        resolved_win,
                        raw_p_start,
                        field="hora_prog_inicio",
                        source_format=source_format,
                    )
                    if p_err is not None:
                        ts_errors.append(p_err)
                elif raw_p_end:
                    _, _, p_err = resolve_single_case_timestamp(
                        resolved_win,
                        raw_p_end,
                        field="hora_prog_fin",
                        source_format=source_format,
                    )
                    if p_err is not None:
                        ts_errors.append(p_err)

                if ts_errors:
                    rank = {
                        "INVALID_TIMESTAMP": 1,
                        "INVERTED_TIMESTAMP": 2,
                        "ZERO_DURATION_CASE": 3,
                        "TIMESTAMP_OUT_OF_BLOCK_RANGE": 4,
                    }
                    err_reason, err_field = min(ts_errors, key=lambda x: rank.get(x[0], 99))
                    recorder.record(row_index, err_reason, err_field)
                    continue
            else:
                # Without block window (calendar required), still verify cell parseability
                rs_cell = parse_time_cell(raw_r_start, source_format=source_format)
                re_cell = parse_time_cell(raw_r_end, source_format=source_format)
                if rs_cell is None:
                    recorder.record(row_index, "INVALID_TIMESTAMP", "hora_real_inicio")
                    continue
                if re_cell is None or rs_cell.time_class != re_cell.time_class:
                    recorder.record(row_index, "INVALID_TIMESTAMP", "hora_real_fin")
                    continue
        else:
            # SUSPENDIDA
            raw_p_start = (row.get("hora_prog_inicio") or "").strip()
            raw_p_end = (row.get("hora_prog_fin") or "").strip()
            if not raw_p_start:
                recorder.record(row_index, "MISSING_SCHEDULED_WINDOW", "hora_prog_inicio")
                continue
            if not raw_p_end:
                recorder.record(row_index, "MISSING_SCHEDULED_WINDOW", "hora_prog_fin")
                continue

            if resolved_win is not None:
                _, p_err = resolve_case_interval(
                    resolved_win,
                    raw_p_start,
                    raw_p_end,
                    start_field="hora_prog_inicio",
                    end_field="hora_prog_fin",
                    source_format=source_format,
                )
                if p_err is not None:
                    recorder.record(row_index, p_err[0], p_err[1])
                    continue
            else:
                ps_cell = parse_time_cell(raw_p_start, source_format=source_format)
                pe_cell = parse_time_cell(raw_p_end, source_format=source_format)
                if ps_cell is None:
                    recorder.record(row_index, "INVALID_TIMESTAMP", "hora_prog_inicio")
                    continue
                if pe_cell is None or ps_cell.time_class != pe_cell.time_class:
                    recorder.record(row_index, "INVALID_TIMESTAMP", "hora_prog_fin")
                    continue

        dup_key = (fecha_iso, pabellon, bloque_id, case_id_anon)
        if dup_key in seen_case_ids:
            recorder.record(row_index, "DUPLICATE_CASE_ID", "case_id_anon")
            continue

        if resolved_win is not None:
            existing_win = block_windows.get(block_key)
            if (
                existing_win is not None
                and existing_win.window_signature != resolved_win.window_signature
            ):
                _append_validation_error(
                    errors,
                    total_counter,
                    truncated_flag,
                    row_index=row_index,
                    code="INCONSISTENT_BLOCK_WINDOW",
                    field="hora_inicio_bloque",
                )
                continue
            block_windows[block_key] = resolved_win

        seen_case_ids.add(dup_key)
        case_blocks.add(block_key)
        if block_key in empty_marker_blocks and block_key not in coexistence_reported:
            coexistence_reported.add(block_key)
            _append_validation_error(
                errors,
                total_counter,
                truncated_flag,
                row_index=row_index,
                code="BLOQUE_VACIO_COEXISTENCE",
                field="estado_caso",
            )


def inspect_or_block_file(
    file_path: Path,
    *,
    table_kind: str,
    erp_profile: str = "auto",
    sheet_name: str | None = None,
) -> dict[str, Any]:
    """Perform read-only, fail-closed pre-flight inspection on an A3 OR block CSV/XLSX input."""
    if table_kind not in _INSPECTABLE_SET:
        raise ValueError("Unsupported OR block table_kind for inspection")
    if erp_profile not in _SUPPORTED_ERP_PROFILE_SET:
        raise ValueError("Unsupported erp_profile")
    if sheet_name is not None:
        assert_no_phi_or_samd([sheet_name], as_keys=True)

    source_path = Path(file_path)
    is_xlsx = source_path.suffix.casefold() == ".xlsx"
    available_sheets: list[str] = list_xlsx_sheets(source_path) if is_xlsx else []

    file_format, headers, spec = resolve_file_profile(
        source_path,
        table_kind,
        erp_profile,
        sheet_name=sheet_name,
    )
    resolved_profile = spec.profile

    _, _, raw_rows = read_table_safe(
        source_path,
        structural_cols=None,
        allow_corporate_rut_in_cols=(),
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

    validation_errors: list[dict[str, Any]] = []
    val_err_total = [0]
    val_err_truncated = [False]
    recorder = OrQuarantineRecorder(table_kind, max_details=DEFAULT_MAX_QUARANTINE_DETAILS)
    needs_block_calendar_file = False

    if table_kind == "or_blocks":
        missing_set = {req for req in spec.required_cols if req not in mapped_set}
        has_start = "hora_inicio_bloque" in mapped_set
        has_end = "hora_fin_bloque" in mapped_set
        if not has_start and not has_end:
            needs_block_calendar_file = True
        elif has_start and not has_end:
            missing_set.add("hora_fin_bloque")
        elif has_end and not has_start:
            missing_set.add("hora_inicio_bloque")
        missing_required_cols = sorted(missing_set)

        if alias_collision_error is None and not missing_required_cols:
            projected = resolve_columns(
                headers,
                raw_rows,
                spec.alias_map,
                required=spec.required_cols,
            )
            _dry_run_or_blocks_rows(
                projected,
                source_format=file_format,
                has_window_cols=(has_start and has_end),
                recorder=recorder,
                errors=validation_errors,
                total_counter=val_err_total,
                truncated_flag=val_err_truncated,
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
            len(raw_rows) - recorder.total
            if (
                alias_collision_error is None
                and not missing_required_cols
                and not validation_errors
                and raw_rows
            )
            else 0
        )
    else:
        missing_required_cols = sorted(req for req in spec.required_cols if req not in mapped_set)
        if alias_collision_error is None and not missing_required_cols:
            projected = resolve_columns(
                headers,
                raw_rows,
                spec.alias_map,
                required=spec.required_cols,
            )
            _validate_calendar_rows(
                projected,
                source_format=file_format,
                errors=validation_errors,
                total_counter=val_err_total,
                truncated_flag=val_err_truncated,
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

    selected_sheet: str | None = None
    if is_xlsx:
        selected_sheet = (
            sheet_name
            if sheet_name is not None
            else (available_sheets[0] if available_sheets else None)
        )

    ready_for_audit = (
        alias_collision_error is None
        and not missing_required_cols
        and not validation_errors
    )

    result: dict[str, Any] = {
        "schema": "valar-or-block-inspector/1",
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
        "currencies_detected": [],
        "needs_fx_rates": [],
        "unrecognized_currency_rows": 0,
        "needs_movements_file": False,
        "needs_block_calendar_file": needs_block_calendar_file,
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
    "OR_BLOCK_INSPECTABLE_TABLE_KINDS",
    "inspect_or_block_file",
]
