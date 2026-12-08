"""Unified headless CLI for Valar Clinical Operations Assurance (Core + Modular Extensions)."""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, NoReturn

from valar.core import (
    CHILEAN_RUT_RE,
    ClinicalBoundaryViolationError,
    DeterministicFloatError,
    assert_no_phi_or_samd,
    parse_decimal_strict,
    read_jsonl,
    record_draft_signoff,
    score_validation_gate,
    verify_chain,
)
from valar.modules.capacity_beds import run_bed_network_audit
from valar.modules.or_block_sync import (
    OR_BLOCK_INSPECTABLE_TABLE_KINDS,
    inspect_or_block_file,
    run_or_block_audit,
)
from valar.modules.supply_clinic import (
    INSPECTABLE_TABLE_KINDS,
    SUPPORTED_ERP_PROFILES,
    inspect_input_file,
    run_clinic_48h_audit,
    run_consignment_audit,
)

CLI_INSPECTABLE_TABLE_KINDS: tuple[str, ...] = (
    *INSPECTABLE_TABLE_KINDS,
    *OR_BLOCK_INSPECTABLE_TABLE_KINDS,
)
SIGNOFF_DECISION_CHOICES: tuple[str, ...] = ("APPROVE", "REJECT", "DEFER")

_STRICT_JSON_SUBCOMMANDS: frozenset[str] = frozenset({"inspect", "signoff", "or-block-audit"})
_STRICT_JSON_PROG_SUFFIXES: tuple[str, ...] = tuple(
    f" {cmd}" for cmd in sorted(_STRICT_JSON_SUBCOMMANDS)
)
_ARGPARSE_OPT_RE = re.compile(r"^argument (--[a-z0-9-]+): invalid choice:")
_ARGPARSE_REQ_RE = re.compile(r"^the following arguments are required: ([a-z0-9_,\s-]+)$")
_ARGPARSE_EXP_RE = re.compile(r"^argument (--[a-z0-9-]+): expected")


class _CliInputContractError(ValueError):
    """Raised internally when strict CLI input-contract validation fails (exit 2)."""


def _sanitize_argparse_error(message: str) -> str:
    m_choice = _ARGPARSE_OPT_RE.match(message)
    if m_choice:
        return f"Invalid choice for CLI option {m_choice.group(1)}"
    m_req = _ARGPARSE_REQ_RE.match(message)
    if m_req:
        return f"Missing required CLI arguments: {m_req.group(1).strip()}"
    m_exp = _ARGPARSE_EXP_RE.match(message)
    if m_exp:
        return f"Missing or invalid value for CLI option {m_exp.group(1)}"
    if message.startswith("unrecognized arguments:"):
        return "Unrecognized CLI arguments"
    return "Invalid CLI arguments"


def _sanitize_runtime_error(exc: Exception) -> str:
    if isinstance(exc, ClinicalBoundaryViolationError):
        msg = str(exc).strip()
        if not msg or CHILEAN_RUT_RE.search(msg):
            return "No-PHI / No-SaMD boundary violation"
        return msg
    if isinstance(exc, (FileNotFoundError, IsADirectoryError, PermissionError, OSError)):
        return "Input file not found or not readable"
    if isinstance(exc, json.JSONDecodeError):
        return "Invalid JSON input file"
    if isinstance(exc, DeterministicFloatError):
        return "Floating-point value forbidden by deterministic contract"
    msg = str(exc).strip()
    if not msg:
        return "Validation error"
    try:
        assert_no_phi_or_samd(msg)
    except ClinicalBoundaryViolationError:
        return "Operational validation failed"
    return msg


def _emit_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))


class _ValarArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that enforces sanitized JSON contract errors on inspect/signoff/or-block-audit."""

    def __init__(self, *args: Any, strict_json_errors: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._strict_json_errors = strict_json_errors

    def error(self, message: str) -> NoReturn:
        is_strict = self._strict_json_errors or self.prog.endswith(_STRICT_JSON_PROG_SUFFIXES)
        if is_strict:
            raise _CliInputContractError(_sanitize_argparse_error(message))
        super().error(message)


def _parse_fx_rates(
    parser: argparse.ArgumentParser,
    *,
    uf_clp: str | None,
    usd_clp: str | None,
) -> dict[str, Decimal] | None:
    rates: dict[str, Decimal] = {}
    for flag, code, raw in (("--uf-clp", "UF", uf_clp), ("--usd-clp", "USD", usd_clp)):
        if raw is None:
            continue
        parsed = parse_decimal_strict(raw)
        if parsed is None or not parsed.is_finite() or parsed <= Decimal("0"):
            parser.error(f"{flag} must be a positive finite decimal value")
        rates[code] = parsed
    return rates if rates else None


def _parse_as_of_utc(raw: str | None) -> datetime | None:
    """Parse optional --as-of ISO-8601 UTC datetime strictly (rejecting naive or malformed values)."""
    if raw is None:
        return None
    assert_no_phi_or_samd({"as_of": raw})
    text = raw.strip()
    if not text:
        raise _CliInputContractError(
            "Invalid --as-of timestamp: expected timezone-aware ISO-8601 UTC datetime"
        )
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise _CliInputContractError(
            "Invalid --as-of timestamp: expected timezone-aware ISO-8601 UTC datetime"
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise _CliInputContractError(
            "Naive --as-of timestamp forbidden: timezone offset or Z suffix required"
        )
    return parsed.astimezone(timezone.utc)


def _validate_consignment_flags(
    parser: argparse.ArgumentParser,
    args: argparse.Namespace,
    *,
    require_one_mode: bool,
) -> None:
    three_way = (args.or_usage_csv, args.account_charges_csv, args.vendor_invoices_csv)
    any_3way = any(p is not None for p in three_way)
    all_3way = all(p is not None for p in three_way)

    if args.consignment_csv is not None and any_3way:
        parser.error(
            "Cannot combine --consignment-csv with 3-way flags "
            "(--or-usage-csv, --account-charges-csv, --vendor-invoices-csv)"
        )
    if any_3way and not all_3way:
        parser.error(
            "Incomplete 3-way consignment flags: provide all 3 of "
            "--or-usage-csv, --account-charges-csv, and --vendor-invoices-csv"
        )
    if require_one_mode and args.consignment_csv is None and not all_3way:
        parser.error(
            "consignment-audit requires either --consignment-csv or all 3 of "
            "--or-usage-csv, --account-charges-csv, and --vendor-invoices-csv"
        )


def build_parser(*, strict_json_errors: bool = False) -> argparse.ArgumentParser:
    p = _ValarArgumentParser(
        prog="valar",
        description="Valar Core + Modular Operations CLI (No-PHI / No-SaMD)",
        strict_json_errors=strict_json_errors,
    )
    sub = p.add_subparsers(dest="cmd", required=True, parser_class=_ValarArgumentParser)

    pc = sub.add_parser("clinic-audit", help="Run Wedge #1 48h Private Clinic Supply & OR-Consignment Audit")
    pc.add_argument("--po-csv", type=Path, required=True)
    pc.add_argument("--agreed-prices-csv", type=Path, default=None)
    pc.add_argument("--kardex-csv", type=Path, default=None)
    pc.add_argument("--movements-csv", type=Path, default=None)
    pc.add_argument("--consignment-csv", type=Path, default=None)
    pc.add_argument("--or-usage-csv", type=Path, default=None)
    pc.add_argument("--account-charges-csv", type=Path, default=None)
    pc.add_argument("--vendor-invoices-csv", type=Path, default=None)
    pc.add_argument("--uf-clp", type=str, default=None)
    pc.add_argument("--usd-clp", type=str, default=None)
    pc.add_argument("--org-id", type=str, default=None)
    pc.add_argument(
        "--erp-profile",
        type=str,
        choices=SUPPORTED_ERP_PROFILES,
        default="auto",
    )
    pc.add_argument("--out-dir", type=Path, required=True)

    po = sub.add_parser("consignment-audit", help="Run Standalone OR Consignment Audit (1-way or 3-way)")
    po.add_argument("--consignment-csv", type=Path, default=None)
    po.add_argument("--or-usage-csv", type=Path, default=None)
    po.add_argument("--account-charges-csv", type=Path, default=None)
    po.add_argument("--vendor-invoices-csv", type=Path, default=None)
    po.add_argument("--agreed-prices-csv", type=Path, default=None)
    po.add_argument("--uf-clp", type=str, default=None)
    po.add_argument("--usd-clp", type=str, default=None)
    po.add_argument("--org-id", type=str, default=None)
    po.add_argument(
        "--erp-profile",
        type=str,
        choices=SUPPORTED_ERP_PROFILES,
        default="auto",
    )
    po.add_argument("--out-dir", type=Path, required=True)

    pi = sub.add_parser("inspect", help="Read-only fail-closed pre-flight inspection for CSV/XLSX inputs")
    pi.add_argument("--file", type=Path, required=True)
    pi.add_argument("--kind", type=str, choices=CLI_INSPECTABLE_TABLE_KINDS, required=True)
    pi.add_argument(
        "--erp-profile",
        type=str,
        choices=SUPPORTED_ERP_PROFILES,
        default="auto",
    )
    pi.add_argument("--sheet", type=str, default=None)

    pob = sub.add_parser(
        "or-block-audit",
        help="Run Module A3 Offline OR Block Productivity & CEYE/Supply Suspension Audit",
    )
    pob.add_argument("--or-blocks-csv", type=Path, required=True)
    pob.add_argument("--block-calendar-csv", type=Path, default=None)
    pob.add_argument("--sheet", type=str, default=None)
    pob.add_argument("--calendar-sheet", type=str, default=None)
    pob.add_argument(
        "--erp-profile",
        type=str,
        choices=SUPPORTED_ERP_PROFILES,
        default="auto",
    )
    pob.add_argument("--org-id", type=str, default=None)
    pob.add_argument("--fcots-tolerance-min", type=str, default="10")
    pob.add_argument("--turnover-target-min", type=str, default="20")
    pob.add_argument("--turnover-alert-min", type=str, default="45")
    pob.add_argument("--idle-cost-clp-hr", type=str, default=None)
    pob.add_argument("--overtime-cost-clp-hr", type=str, default=None)
    pob.add_argument("--out-dir", type=Path, required=True)

    ps = sub.add_parser("signoff", help="Record a hash-chained HUMAN_SIGNOFF decision for a Safe-Staging draft")
    ps.add_argument("--events-jsonl", type=Path, required=True)
    ps.add_argument("--draft-id", type=str, required=True)
    ps.add_argument("--decision", type=str, choices=SIGNOFF_DECISION_CHOICES, required=True)
    ps.add_argument("--actor-id", type=str, required=True)
    ps.add_argument("--reason", type=str, required=True)
    ps.add_argument("--drafts-json", type=Path, default=None)
    ps.add_argument("--as-of", type=str, default=None)

    pb = sub.add_parser("bed-audit", help="Run Wedge #2 Intra-Hospital + Regional Bed Audit")
    pb.add_argument("--deis-csv", type=Path, required=True)
    pb.add_argument("--out-dir", type=Path, required=True)

    pv = sub.add_parser("verify", help="Verify hash-chained event-envelope/1 JSONL integrity")
    pv.add_argument("--events-jsonl", type=Path, required=True)

    pg = sub.add_parser("score-gate", help="Score 14-day external validation gate tracker")
    pg.add_argument("--tracker", type=Path, required=True)
    pg.add_argument("--as-of", type=str, default=None)
    pg.add_argument("--cutoff", type=str, default="2026-12-14")
    return p


def _run_inspect_cmd(args: argparse.Namespace) -> int:
    try:
        if args.sheet is not None:
            assert_no_phi_or_samd([args.sheet], as_keys=True)
        if not args.file.is_file():
            raise FileNotFoundError("Input file not found")
        if args.kind in OR_BLOCK_INSPECTABLE_TABLE_KINDS:
            res = inspect_or_block_file(
                args.file,
                table_kind=args.kind,
                erp_profile=args.erp_profile,
                sheet_name=args.sheet,
            )
        else:
            res = inspect_input_file(
                args.file,
                table_kind=args.kind,
                erp_profile=args.erp_profile,
                sheet_name=args.sheet,
            )
    except (
        ClinicalBoundaryViolationError,
        DeterministicFloatError,
        FileNotFoundError,
        IsADirectoryError,
        PermissionError,
        OSError,
        ValueError,
        TypeError,
    ) as exc:
        _emit_json(
            {
                "error": _sanitize_runtime_error(exc),
                "error_type": type(exc).__name__,
            }
        )
        return 2

    _emit_json(res)
    return 0 if res.get("ready_for_audit") is True else 1


def _parse_nonneg_decimal_flag(raw: str, flag: str) -> Decimal:
    assert_no_phi_or_samd({flag: raw})
    parsed = parse_decimal_strict(raw)
    if parsed is None or not parsed.is_finite() or parsed < Decimal("0"):
        raise _CliInputContractError(f"{flag} must be a non-negative finite decimal value")
    return parsed


def _parse_optional_pos_decimal_flag(raw: str | None, flag: str) -> Decimal | None:
    if raw is None:
        return None
    assert_no_phi_or_samd({flag: raw})
    parsed = parse_decimal_strict(raw)
    if parsed is None or not parsed.is_finite() or parsed <= Decimal("0"):
        raise _CliInputContractError(f"{flag} must be a positive finite decimal value")
    return parsed


def _run_or_block_audit_cmd(args: argparse.Namespace) -> int:
    try:
        if args.sheet is not None:
            assert_no_phi_or_samd([args.sheet], as_keys=True)
        if args.calendar_sheet is not None:
            assert_no_phi_or_samd([args.calendar_sheet], as_keys=True)
        if args.calendar_sheet is not None and args.block_calendar_csv is None:
            raise _CliInputContractError(
                "--calendar-sheet requires --block-calendar-csv"
            )
        org_id_clean: str | None = None
        if args.org_id is not None:
            assert_no_phi_or_samd({"org_id": args.org_id})
            org_id_clean = args.org_id.strip()
            if not org_id_clean:
                raise _CliInputContractError("--org-id must be a non-empty string")

        fcots_tol = _parse_nonneg_decimal_flag(args.fcots_tolerance_min, "--fcots-tolerance-min")
        turnover_target = _parse_nonneg_decimal_flag(
            args.turnover_target_min, "--turnover-target-min"
        )
        turnover_alert = _parse_nonneg_decimal_flag(
            args.turnover_alert_min, "--turnover-alert-min"
        )
        if turnover_alert < turnover_target:
            raise _CliInputContractError(
                "--turnover-alert-min must be greater than or equal to --turnover-target-min"
            )
        idle_cost = _parse_optional_pos_decimal_flag(args.idle_cost_clp_hr, "--idle-cost-clp-hr")
        overtime_cost = _parse_optional_pos_decimal_flag(
            args.overtime_cost_clp_hr, "--overtime-cost-clp-hr"
        )

        if not args.or_blocks_csv.is_file():
            raise FileNotFoundError("Input file not found")
        if args.block_calendar_csv is not None and not args.block_calendar_csv.is_file():
            raise FileNotFoundError("Input file not found")

        res = run_or_block_audit(
            or_blocks_csv=args.or_blocks_csv,
            block_calendar_csv=args.block_calendar_csv,
            sheet_name=args.sheet,
            calendar_sheet_name=args.calendar_sheet,
            erp_profile=args.erp_profile,
            org_id=org_id_clean,
            fcots_tolerance_min=fcots_tol,
            turnover_target_min=turnover_target,
            turnover_alert_min=turnover_alert,
            idle_cost_clp_hr=idle_cost,
            overtime_cost_clp_hr=overtime_cost,
            out_dir=args.out_dir,
        )
    except (
        _CliInputContractError,
        ClinicalBoundaryViolationError,
        DeterministicFloatError,
        FileNotFoundError,
        IsADirectoryError,
        PermissionError,
        OSError,
        ValueError,
        TypeError,
    ) as exc:
        error_type = "ValueError" if isinstance(exc, _CliInputContractError) else type(exc).__name__
        _emit_json(
            {
                "error": _sanitize_runtime_error(exc),
                "error_type": error_type,
            }
        )
        return 2

    or_summary: dict[str, Any] = {
        "schema": res["schema"],
        "erp_profile_requested": res["erp_profile_requested"],
        "blocks_audited": res["blocks_audited"],
        "total_assigned_minutes": res["total_assigned_minutes"],
        "total_occupied_in_block_minutes": res["total_occupied_in_block_minutes"],
        "total_suspended_minutes": res["total_suspended_minutes"],
        "conservation_verified": res["conservation_verified"],
        "safe_staging_drafts_count": res["safe_staging_drafts_count"],
        "workbook_artifact": res["workbook_artifact"],
        "event_chain_valid": res["event_chain"]["valid"],
        "canonical_sha256": res["canonical_sha256"],
    }
    if "org_id" in res:
        or_summary["org_id"] = res["org_id"]
    _emit_json(or_summary)
    return 0


def _run_signoff_cmd(args: argparse.Namespace) -> int:
    try:
        assert_no_phi_or_samd(
            {
                "draft_id": args.draft_id,
                "actor_id": args.actor_id,
                "reason": args.reason,
            }
        )
        if not args.draft_id.strip():
            raise _CliInputContractError("draft_id must be a non-empty string")
        if not args.actor_id.strip():
            raise _CliInputContractError("actor_id must be a non-empty string")
        if not args.reason.strip():
            raise _CliInputContractError("reason must be a non-empty string")

        as_of_dt = _parse_as_of_utc(args.as_of)

        if not args.events_jsonl.is_file():
            raise FileNotFoundError("Events JSONL file not found")
        if args.drafts_json is not None and not args.drafts_json.is_file():
            raise FileNotFoundError("Drafts JSON file not found")
    except (
        _CliInputContractError,
        ClinicalBoundaryViolationError,
        DeterministicFloatError,
        FileNotFoundError,
        IsADirectoryError,
        PermissionError,
        OSError,
    ) as exc:
        error_type = "ValueError" if isinstance(exc, _CliInputContractError) else type(exc).__name__
        _emit_json(
            {
                "error": _sanitize_runtime_error(exc),
                "error_type": error_type,
            }
        )
        return 2

    try:
        receipt = record_draft_signoff(
            args.events_jsonl,
            draft_id=args.draft_id,
            decision=args.decision,
            actor_id=args.actor_id,
            reason=args.reason,
            as_of_utc=as_of_dt,
            drafts_json=args.drafts_json,
        )
    except (
        ClinicalBoundaryViolationError,
        DeterministicFloatError,
        FileNotFoundError,
        IsADirectoryError,
        PermissionError,
        OSError,
        json.JSONDecodeError,
    ) as exc:
        _emit_json(
            {
                "error": _sanitize_runtime_error(exc),
                "error_type": type(exc).__name__,
            }
        )
        return 2
    except ValueError as exc:
        _emit_json(
            {
                "error": _sanitize_runtime_error(exc),
                "error_type": type(exc).__name__,
                "recorded": False,
            }
        )
        return 1

    _emit_json(receipt)
    return 0


def main(argv: list[str] | None = None) -> int:
    effective_argv = list(argv) if argv is not None else sys.argv[1:]
    first_cmd = next((tok for tok in effective_argv if not tok.startswith("-")), None)
    strict_json_errors = first_cmd in _STRICT_JSON_SUBCOMMANDS

    parser = build_parser(strict_json_errors=strict_json_errors)
    try:
        args = parser.parse_args(argv)
    except _CliInputContractError as exc:
        _emit_json({"error": str(exc), "error_type": "ValueError"})
        return 2

    if args.cmd == "inspect":
        return _run_inspect_cmd(args)

    if args.cmd == "or-block-audit":
        return _run_or_block_audit_cmd(args)

    if args.cmd == "signoff":
        return _run_signoff_cmd(args)

    if args.cmd == "clinic-audit":
        if args.movements_csv is not None and args.kardex_csv is None:
            parser.error("--movements-csv requires --kardex-csv")
        _validate_consignment_flags(parser, args, require_one_mode=False)
        fx_rates = _parse_fx_rates(parser, uf_clp=args.uf_clp, usd_clp=args.usd_clp)
        res = run_clinic_48h_audit(
            po_csv=args.po_csv,
            agreed_prices_csv=args.agreed_prices_csv,
            kardex_csv=args.kardex_csv,
            movements_csv=args.movements_csv,
            consignment_csv=args.consignment_csv,
            or_usage_csv=args.or_usage_csv,
            account_charges_csv=args.account_charges_csv,
            vendor_invoices_csv=args.vendor_invoices_csv,
            fx_rates=fx_rates,
            org_id=args.org_id,
            erp_profile=args.erp_profile,
            out_dir=args.out_dir,
        )
        summary: dict[str, Any] = {
            "schema": res["schema"],
            "total_recoverable_exposure_clp": res["total_recoverable_exposure_clp"],
            "safe_staging_drafts_count": res["safe_staging_drafts_count"],
            "workbook_artifact": res["workbook_artifact"],
            "event_chain_valid": res["event_chain"]["valid"],
            "canonical_sha256": res["canonical_sha256"],
        }
        if "org_id" in res:
            summary["org_id"] = res["org_id"]
        _emit_json(summary)
        return 0

    if args.cmd == "consignment-audit":
        _validate_consignment_flags(parser, args, require_one_mode=True)
        fx_rates = _parse_fx_rates(parser, uf_clp=args.uf_clp, usd_clp=args.usd_clp)
        res = run_consignment_audit(
            consignment_csv=args.consignment_csv,
            or_usage_csv=args.or_usage_csv,
            account_charges_csv=args.account_charges_csv,
            vendor_invoices_csv=args.vendor_invoices_csv,
            agreed_prices_csv=args.agreed_prices_csv,
            fx_rates=fx_rates,
            org_id=args.org_id,
            erp_profile=args.erp_profile,
            out_dir=args.out_dir,
        )
        cons_summary: dict[str, Any] = {
            "schema": res["schema"],
            "mode": res["mode"],
            "total_recoverable_exposure_clp": res["total_recoverable_exposure_clp"],
            "safe_staging_drafts_count": res["safe_staging_drafts_count"],
            "workbook_artifact": res["workbook_artifact"],
            "event_chain_valid": res["event_chain"]["valid"],
            "canonical_sha256": res["canonical_sha256"],
        }
        if "org_id" in res:
            cons_summary["org_id"] = res["org_id"]
        _emit_json(cons_summary)
        return 0

    if args.cmd == "bed-audit":
        res = run_bed_network_audit(args.deis_csv, args.out_dir)
        _emit_json(
            {
                "schema": res["schema"],
                "intra_top6_wards_pct": res["intra_hospital_2026"]["top6_wards_saturated_share_pct"],
                "rm_dual_lock_hospitals": res["intra_hospital_2026"]["latest_month_rm_dual_lock"][
                    "dual_lock_hospitals_count"
                ],
                "fhir_conformant": res["fhir_safr"]["conformant"],
                "event_chain_valid": res["event_chain"]["valid"],
                "canonical_sha256": res["canonical_sha256"],
            }
        )
        return 0

    if args.cmd == "verify":
        envelopes = read_jsonl(args.events_jsonl)
        errs = verify_chain(envelopes)
        _emit_json(
            {
                "events_jsonl": str(args.events_jsonl),
                "events": len(envelopes),
                "valid": len(errs) == 0,
                "errors": errs,
            }
        )
        return 0 if not errs else 1

    if args.cmd == "score-gate":
        res = score_validation_gate(args.tracker, as_of=args.as_of, cutoff_date=args.cutoff)
        _emit_json(res)
        return 0

    return 2
