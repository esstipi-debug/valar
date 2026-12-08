"""Module A3: Offline Operating Room Block Productivity & Conservation Sync."""

from .block_audit import (
    CAPACITY_DROP_MIN_BASELINE_MIN,
    CAPACITY_DROP_THRESHOLD,
    DBR_CEYE_TARGET_MIN,
    DBR_CONSIGNMENT_TARGET_MIN,
    SUSPENSION_CAUSE_PRECEDENCE,
    audit_or_blocks,
    classify_suspension_cause,
    normalize_case_status,
    validate_audit_parameters,
)
from .erp_profiles import (
    OR_BLOCK_TABLE_KINDS,
    SUPPORTED_ERP_PROFILES,
    ProfileSpec,
    get_profile_spec,
    normalize_column_key,
    resolve_erp_profile,
    resolve_file_profile,
)
from .inspector import OR_BLOCK_INSPECTABLE_TABLE_KINDS, inspect_or_block_file
from .orchestrator import (
    OR_BLOCK_ACTION_CSV_HEADERS,
    OR_BLOCK_XLSX_SHEETS,
    run_or_block_audit,
)
from .quarantine import (
    DEFAULT_MAX_QUARANTINE_DETAILS,
    OR_QUARANTINE_REASON_PRECEDENCE,
    OrQuarantineRecorder,
)
from .time_math import (
    ParsedTimeCell,
    ResolvedBlockWindow,
    ResolvedCaseInterval,
    parse_iso_date_strict,
    parse_time_cell,
    resolve_block_window,
    resolve_buffer_lead_minutes,
    resolve_case_interval,
    resolve_single_case_timestamp,
    round_sec_to_min,
    round_signed_diff_to_min,
)

__all__ = [
    "CAPACITY_DROP_MIN_BASELINE_MIN",
    "CAPACITY_DROP_THRESHOLD",
    "DBR_CEYE_TARGET_MIN",
    "DBR_CONSIGNMENT_TARGET_MIN",
    "DEFAULT_MAX_QUARANTINE_DETAILS",
    "OR_BLOCK_ACTION_CSV_HEADERS",
    "OR_BLOCK_INSPECTABLE_TABLE_KINDS",
    "OR_BLOCK_TABLE_KINDS",
    "OR_BLOCK_XLSX_SHEETS",
    "OR_QUARANTINE_REASON_PRECEDENCE",
    "OrQuarantineRecorder",
    "ParsedTimeCell",
    "ProfileSpec",
    "ResolvedBlockWindow",
    "ResolvedCaseInterval",
    "SUPPORTED_ERP_PROFILES",
    "SUSPENSION_CAUSE_PRECEDENCE",
    "audit_or_blocks",
    "classify_suspension_cause",
    "get_profile_spec",
    "inspect_or_block_file",
    "normalize_case_status",
    "normalize_column_key",
    "parse_iso_date_strict",
    "parse_time_cell",
    "resolve_block_window",
    "resolve_buffer_lead_minutes",
    "resolve_case_interval",
    "resolve_erp_profile",
    "resolve_file_profile",
    "resolve_single_case_timestamp",
    "round_sec_to_min",
    "round_signed_diff_to_min",
    "run_or_block_audit",
    "validate_audit_parameters",
]
