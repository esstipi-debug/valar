"""AST Core-Isolation Enforcer, Zero-Float Check & End-to-End Unified CLI Smoke Tests."""

from __future__ import annotations

import ast
import copy
from datetime import datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from valar import __version__
from valar.cli import main as cli_main
from valar.core import list_xlsx_sheets, read_jsonl, write_xlsx_safe

ROOT = Path(__file__).resolve().parents[1]
CORE_DIR = ROOT / "src" / "valar" / "core"
SUPPLY_DIR = ROOT / "src" / "valar" / "modules" / "supply_clinic"
OR_BLOCK_DIR = ROOT / "src" / "valar" / "modules" / "or_block_sync"
CLI_FILE = ROOT / "src" / "valar" / "cli.py"
TPL_DIR = ROOT / "plantillas_operador"
DEIS_CSV = ROOT / "data" / "reference" / "deis_rem20_chile_2025_2026.csv"


def test_core_has_zero_module_imports_and_zero_domain_leaks() -> None:
    """Enforce zero-Frankenstein isolation: Core cannot import or mention modules."""
    for py_file in sorted(CORE_DIR.glob("*.py")):
        src = py_file.read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "modules" not in alias.name, f"{py_file.name} imports module {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert "modules" not in mod, f"{py_file.name} imports from {mod}"
        low = src.lower()
        for forbidden_domain in (
            "supply_clinic",
            "capacity_beds",
            "cold_chain",
            "kardex",
            "consignacion",
            "measurereport",
            "or_block_sync",
            "pabellon",
            "quirofano",
            "ceye",
            "recambio",
        ):
            assert forbidden_domain not in low, f"{py_file.name} leaks domain identifier {forbidden_domain!r}"


def test_or_block_sync_has_zero_cross_module_or_third_party_imports() -> None:
    """AST guard (AUD-310): Module A3 imports only Python stdlib, valar.core, or relative modules."""
    stdlib = sys.stdlib_module_names
    py_files = sorted(OR_BLOCK_DIR.glob("*.py"))
    assert py_files, "Expected or_block_sync module source files"
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in stdlib or alias.name == "valar.core" or alias.name.startswith("valar.core."), (
                        f"{py_file.name} imports disallowed module {alias.name!r}"
                    )
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    continue
                mod = node.module or ""
                top = mod.split(".")[0]
                assert top in stdlib or mod == "valar.core" or mod.startswith("valar.core."), (
                    f"{py_file.name} imports from disallowed module {mod!r}"
                )


def test_supply_clinic_and_cli_have_zero_python_floats() -> None:
    """AST guard: zero float literals, float() calls, or total_seconds() in Core, Modules A3/B1-B3, and CLI."""
    targets = [
        *sorted(CORE_DIR.glob("*.py")),
        *sorted(SUPPLY_DIR.glob("*.py")),
        *sorted(OR_BLOCK_DIR.glob("*.py")),
        CLI_FILE,
    ]
    for py_file in targets:
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, float):
                raise AssertionError(f"Float literal {node.value!r} forbidden in {py_file.name}")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "float":
                raise AssertionError(f"float() call forbidden in {py_file.name}")
            if py_file.parent == OR_BLOCK_DIR and isinstance(node, ast.Attribute) and node.attr == "total_seconds":
                raise AssertionError(f"timedelta.total_seconds() (returns float) forbidden in {py_file.name}")


def test_cli_end_to_end_subcommands(tmp_path: Path) -> None:
    assert __version__ == "0.7.0"

    # 1. clinic-audit (1-way) + verify
    out_clinic = tmp_path / "cli_clinic"
    rc = cli_main(
        [
            "clinic-audit",
            "--po-csv",
            str(TPL_DIR / "plantilla_compras_clinica_anon.csv"),
            "--agreed-prices-csv",
            str(TPL_DIR / "plantilla_precios_convenio_clinica_anon.csv"),
            "--kardex-csv",
            str(TPL_DIR / "plantilla_kardex_farmacia_ven_anon.csv"),
            "--consignment-csv",
            str(TPL_DIR / "plantilla_consignacion_pabellon_anon.csv"),
            "--out-dir",
            str(out_clinic),
        ]
    )
    assert rc == 0
    clinic_jsonl = out_clinic / "clinic_audit_events.jsonl"
    assert cli_main(["verify", "--events-jsonl", str(clinic_jsonl)]) == 0
    assert (out_clinic / "informe_ejecutivo_clinica_48h.md").exists()
    assert (out_clinic / "informe_ejecutivo_clinica_48h.xlsx").exists()
    assert len(list_xlsx_sheets(out_clinic / "informe_ejecutivo_clinica_48h.xlsx")) == 7
    assert (out_clinic / "acciones_recuperacion_clinica.csv").exists()

    # 2. clinic-audit (3-way + movements + fx + org-id) + verify
    out_clinic_3w = tmp_path / "cli_clinic_3way"
    assert (
        cli_main(
            [
                "clinic-audit",
                "--po-csv",
                str(TPL_DIR / "plantilla_compras_clinica_anon.csv"),
                "--agreed-prices-csv",
                str(TPL_DIR / "plantilla_precios_convenio_clinica_anon.csv"),
                "--kardex-csv",
                str(TPL_DIR / "plantilla_kardex_farmacia_ven_anon.csv"),
                "--movements-csv",
                str(TPL_DIR / "plantilla_movimientos_kardex_anon.csv"),
                "--or-usage-csv",
                str(TPL_DIR / "plantilla_uso_pabellon_anon.csv"),
                "--account-charges-csv",
                str(TPL_DIR / "plantilla_cargos_cuenta_anon.csv"),
                "--vendor-invoices-csv",
                str(TPL_DIR / "plantilla_facturas_consignacion_anon.csv"),
                "--uf-clp",
                "38500.50",
                "--usd-clp",
                "950",
                "--org-id",
                "CLINICA_CLI_01",
                "--out-dir",
                str(out_clinic_3w),
            ]
        )
        == 0
    )
    assert cli_main(["verify", "--events-jsonl", str(out_clinic_3w / "clinic_audit_events.jsonl")]) == 0

    # 3. consignment-audit (1-way and 3-way) + verify
    out_cons_1w = tmp_path / "cli_cons_1way"
    assert (
        cli_main(
            [
                "consignment-audit",
                "--consignment-csv",
                str(TPL_DIR / "plantilla_consignacion_pabellon_anon.csv"),
                "--out-dir",
                str(out_cons_1w),
            ]
        )
        == 0
    )
    assert cli_main(["verify", "--events-jsonl", str(out_cons_1w / "consignment_audit_events.jsonl")]) == 0
    assert (out_cons_1w / "informe_ejecutivo_consignacion.md").exists()
    assert (out_cons_1w / "informe_ejecutivo_consignacion.xlsx").exists()
    assert len(list_xlsx_sheets(out_cons_1w / "informe_ejecutivo_consignacion.xlsx")) == 5
    assert (out_cons_1w / "acciones_recuperacion_clinica.csv").exists()

    out_cons_3w = tmp_path / "cli_cons_3way"
    assert (
        cli_main(
            [
                "consignment-audit",
                "--or-usage-csv",
                str(TPL_DIR / "plantilla_uso_pabellon_anon.csv"),
                "--account-charges-csv",
                str(TPL_DIR / "plantilla_cargos_cuenta_anon.csv"),
                "--vendor-invoices-csv",
                str(TPL_DIR / "plantilla_facturas_consignacion_anon.csv"),
                "--agreed-prices-csv",
                str(TPL_DIR / "plantilla_precios_convenio_clinica_anon.csv"),
                "--uf-clp",
                "38500",
                "--org-id",
                "CLINICA_CONS_02",
                "--out-dir",
                str(out_cons_3w),
            ]
        )
        == 0
    )
    assert cli_main(["verify", "--events-jsonl", str(out_cons_3w / "consignment_audit_events.jsonl")]) == 0

    # 4. Tampered JSONL & Empty JSONL verify -> exit 1
    tampered = copy.deepcopy(read_jsonl(clinic_jsonl))
    tampered[1]["payload"]["tampered"] = "INVALID_MUTATION"
    bad_jsonl = tmp_path / "tampered_events.jsonl"
    bad_jsonl.write_text("\n".join(json.dumps(x) for x in tampered) + "\n", encoding="utf-8")
    assert cli_main(["verify", "--events-jsonl", str(bad_jsonl)]) == 1

    empty_jsonl = tmp_path / "empty_events.jsonl"
    empty_jsonl.write_text("", encoding="utf-8")
    assert cli_main(["verify", "--events-jsonl", str(empty_jsonl)]) == 1

    # 5. bed-audit + score-gate
    out_beds = tmp_path / "cli_beds"
    assert cli_main(["bed-audit", "--deis-csv", str(DEIS_CSV), "--out-dir", str(out_beds)]) == 0
    assert cli_main(["verify", "--events-jsonl", str(out_beds / "bed_audit_events.jsonl")]) == 0

    assert (
        cli_main(
            [
                "score-gate",
                "--tracker",
                str(ROOT / "plantillas_operador" / "plantilla_tracker_validacion_14d_anon.csv"),
                "--as-of",
                "2026-12-07",
            ]
        )
        == 0
    )


@pytest.mark.parametrize(
    "bad_argv",
    [
        # consignment-audit: 0 modes
        ["consignment-audit", "--out-dir", "{out}"],
        # consignment-audit: both modes
        [
            "consignment-audit",
            "--consignment-csv",
            str(TPL_DIR / "plantilla_consignacion_pabellon_anon.csv"),
            "--or-usage-csv",
            str(TPL_DIR / "plantilla_uso_pabellon_anon.csv"),
            "--account-charges-csv",
            str(TPL_DIR / "plantilla_cargos_cuenta_anon.csv"),
            "--vendor-invoices-csv",
            str(TPL_DIR / "plantilla_facturas_consignacion_anon.csv"),
            "--out-dir",
            "{out}",
        ],
        # consignment-audit: incomplete 3-way
        [
            "consignment-audit",
            "--or-usage-csv",
            str(TPL_DIR / "plantilla_uso_pabellon_anon.csv"),
            "--account-charges-csv",
            str(TPL_DIR / "plantilla_cargos_cuenta_anon.csv"),
            "--out-dir",
            "{out}",
        ],
        # clinic-audit: both 1-way and 3-way consignment
        [
            "clinic-audit",
            "--po-csv",
            str(TPL_DIR / "plantilla_compras_clinica_anon.csv"),
            "--consignment-csv",
            str(TPL_DIR / "plantilla_consignacion_pabellon_anon.csv"),
            "--or-usage-csv",
            str(TPL_DIR / "plantilla_uso_pabellon_anon.csv"),
            "--account-charges-csv",
            str(TPL_DIR / "plantilla_cargos_cuenta_anon.csv"),
            "--vendor-invoices-csv",
            str(TPL_DIR / "plantilla_facturas_consignacion_anon.csv"),
            "--out-dir",
            "{out}",
        ],
        # clinic-audit: incomplete 3-way consignment
        [
            "clinic-audit",
            "--po-csv",
            str(TPL_DIR / "plantilla_compras_clinica_anon.csv"),
            "--or-usage-csv",
            str(TPL_DIR / "plantilla_uso_pabellon_anon.csv"),
            "--out-dir",
            "{out}",
        ],
        # clinic-audit: --movements-csv without --kardex-csv
        [
            "clinic-audit",
            "--po-csv",
            str(TPL_DIR / "plantilla_compras_clinica_anon.csv"),
            "--movements-csv",
            str(TPL_DIR / "plantilla_movimientos_kardex_anon.csv"),
            "--out-dir",
            "{out}",
        ],
        # clinic-audit: --uf-clp <= 0 or non-numeric
        [
            "clinic-audit",
            "--po-csv",
            str(TPL_DIR / "plantilla_compras_clinica_anon.csv"),
            "--uf-clp",
            "0",
            "--out-dir",
            "{out}",
        ],
        [
            "clinic-audit",
            "--po-csv",
            str(TPL_DIR / "plantilla_compras_clinica_anon.csv"),
            "--uf-clp",
            "-38000",
            "--out-dir",
            "{out}",
        ],
        [
            "clinic-audit",
            "--po-csv",
            str(TPL_DIR / "plantilla_compras_clinica_anon.csv"),
            "--usd-clp",
            "not-a-number",
            "--out-dir",
            "{out}",
        ],
        # consignment-audit: --usd-clp <= 0
        [
            "consignment-audit",
            "--consignment-csv",
            str(TPL_DIR / "plantilla_consignacion_pabellon_anon.csv"),
            "--usd-clp",
            "-5",
            "--out-dir",
            "{out}",
        ],
        # clinic-audit: invalid --erp-profile
        [
            "clinic-audit",
            "--po-csv",
            str(TPL_DIR / "plantilla_compras_clinica_anon.csv"),
            "--erp-profile",
            "unknown_erp",
            "--out-dir",
            "{out}",
        ],
        # consignment-audit: invalid --erp-profile
        [
            "consignment-audit",
            "--consignment-csv",
            str(TPL_DIR / "plantilla_consignacion_pabellon_anon.csv"),
            "--erp-profile",
            "unknown_erp",
            "--out-dir",
            "{out}",
        ],
    ],
)
def test_cli_validation_rejections(tmp_path: Path, bad_argv: list[str]) -> None:
    resolved = [str(tmp_path / "out") if arg == "{out}" else arg for arg in bad_argv]
    with pytest.raises(SystemExit) as exc_info:
        cli_main(resolved)
    assert exc_info.value.code != 0


def _run_valar_subprocess(args: list[str]) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    return subprocess.run(
        [sys.executable, "-m", "valar", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        check=False,
    )


def test_cli_erp_profile_flag_on_clinic_and_consignment_audits(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sap_po = tmp_path / "sap_po_cli.csv"
    sap_po.write_text(
        "EBELN;LIFNR;MATNR;LGORT;MENGE;NETPR;NETWR;WAERS\n"
        "4500001;77.137.860-9;MAT_CLI;BOD1;4;6000;24000;CLP\n",
        encoding="utf-8",
    )
    sap_agreed = tmp_path / "sap_agreed_cli.csv"
    sap_agreed.write_text(
        "MATNR;LIFNR;KBETR;WAERS\n"
        "MAT_CLI;77.137.860-9;5000;CLP\n",
        encoding="utf-8",
    )
    out_sap = tmp_path / "out_sap_cli"
    rc = cli_main(
        [
            "clinic-audit",
            "--po-csv",
            str(sap_po),
            "--agreed-prices-csv",
            str(sap_agreed),
            "--erp-profile",
            "sap",
            "--out-dir",
            str(out_sap),
        ]
    )
    assert rc == 0
    out_json = json.loads(capsys.readouterr().out)
    assert out_json["total_recoverable_exposure_clp"] == "4000"
    assert out_json["workbook_artifact"]["path"] == "informe_ejecutivo_clinica_48h.xlsx"
    assert out_json["workbook_artifact"]["sheets_count"] == 7

    medisyn_cons = tmp_path / "medisyn_cons_cli.csv"
    medisyn_cons.write_text(
        "folio_pabellon_anon;pabellon_medisyn;cod_insumo_medisyn;cant_pabellon_medisyn;cant_cuenta_medisyn;cant_facturada_medisyn;precio_convenio_medisyn;precio_factura_medisyn;moneda_medisyn\n"
        "CASE_M1;PAB_1;INS_M1;2;1;2;100000;100000;CLP\n",
        encoding="utf-8",
    )
    out_med = tmp_path / "out_med_cons"
    rc_cons = cli_main(
        [
            "consignment-audit",
            "--consignment-csv",
            str(medisyn_cons),
            "--erp-profile",
            "medisyn",
            "--out-dir",
            str(out_med),
        ]
    )
    assert rc_cons == 0
    cons_json = json.loads(capsys.readouterr().out)
    assert cons_json["total_recoverable_exposure_clp"] == "100000"
    assert cons_json["workbook_artifact"]["path"] == "informe_ejecutivo_consignacion.xlsx"
    assert cons_json["workbook_artifact"]["sheets_count"] == 5


def test_cli_inspect_exit_codes_0_1_2_and_zero_raw_leaks(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Exit 0: valid CSV (auto profile detects SAP)
    sap_po = tmp_path / "inspect_sap.csv"
    sap_po.write_text(
        "EBELN;LIFNR;MATNR;LGORT;MENGE;NETPR;NETWR;WAERS\n"
        "4500001;77.137.860-9;MAT_1;BOD1;3;5000;15000;CLP\n",
        encoding="utf-8",
    )
    rc_ok = cli_main(["inspect", "--file", str(sap_po), "--kind", "po", "--erp-profile", "auto"])
    assert rc_ok == 0
    payload_ok = json.loads(capsys.readouterr().out)
    assert payload_ok["ready_for_audit"] is True
    assert payload_ok["resolved_erp_profile"] == "sap"

    # Exit 0: valid multi-sheet .xlsx with --sheet
    kardex_xlsx = tmp_path / "inspect_kardex.xlsx"
    write_xlsx_safe(
        kardex_xlsx,
        {
            "Portada": (["nota"], [["resumen"]]),
            "Stock": (
                [
                    "hospital_id",
                    "bodega",
                    "sku",
                    "ven_class",
                    "lot_id",
                    "quantity",
                    "daily_demand",
                    "days_to_expiry",
                    "unit_cost_clp",
                ],
                [["H1", "B1", "SKU_1", "VITAL", "L1", Decimal("10"), Decimal("2"), 15, Decimal("1000")]],
            ),
        },
    )
    rc_xlsx = cli_main(["inspect", "--file", str(kardex_xlsx), "--kind", "kardex", "--sheet", "Stock"])
    assert rc_xlsx == 0
    payload_xlsx = json.loads(capsys.readouterr().out)
    assert payload_xlsx["ready_for_audit"] is True
    assert payload_xlsx["selected_sheet"] == "Stock"
    assert payload_xlsx["available_sheets"] == ["Portada", "Stock"]

    # Exit 1: operational failure (missing required columns)
    bad_schema = tmp_path / "missing_cols.csv"
    bad_schema.write_text("orden_compra;bodega\nOC-1;B1\n", encoding="utf-8")
    rc_not_ready = cli_main(["inspect", "--file", str(bad_schema), "--kind", "po"])
    assert rc_not_ready == 1
    payload_nr = json.loads(capsys.readouterr().out)
    assert payload_nr["ready_for_audit"] is False
    assert payload_nr["missing_required_columns"]

    # Exit 1: kardex invalid row -> validation_errors & ready_for_audit=False
    bad_kardex = tmp_path / "bad_kardex.csv"
    bad_kardex.write_text(
        "hospital_id;bodega;sku;ven_class;lot_id;quantity;daily_demand;days_to_expiry\n"
        "H1;B1;S1;VITAL;L1;10;2;NOT_INT_RAW\n",
        encoding="utf-8",
    )
    rc_kardex_fail = cli_main(["inspect", "--file", str(bad_kardex), "--kind", "kardex"])
    assert rc_kardex_fail == 1
    out_kf = capsys.readouterr().out
    payload_kf = json.loads(out_kf)
    assert payload_kf["ready_for_audit"] is False
    assert payload_kf["validation_errors_count"] >= 1
    assert "NOT_INT_RAW" not in out_kf

    # Exit 2: PHI / personal RUT violation -> sanitized JSON, ZERO raw value leaked
    phi_csv = tmp_path / "phi_inspect.csv"
    phi_csv.write_text(
        "orden_compra;proveedor;sku;cantidad;precio_unitario\n"
        "OC-1;PERSONA 12.345.678-9;SKU1;1;1000\n",
        encoding="utf-8",
    )
    rc_phi = cli_main(["inspect", "--file", str(phi_csv), "--kind", "po"])
    assert rc_phi == 2
    cap_phi = capsys.readouterr()
    err_phi = json.loads(cap_phi.out)
    assert err_phi["error_type"] == "ClinicalBoundaryViolationError"
    assert "Input file not found" not in err_phi["error"]
    assert "national ID" in err_phi["error"] or "boundary violation" in err_phi["error"]
    assert "12.345.678-9" not in cap_phi.out
    assert "12.345.678-9" not in cap_phi.err

    # Exit 2: PHI marker in --sheet (as_keys=True catches PatientMRN consistently with list_xlsx_sheets)
    rc_phi_sheet = cli_main(["inspect", "--file", str(kardex_xlsx), "--kind", "kardex", "--sheet", "PatientMRN"])
    assert rc_phi_sheet == 2
    cap_ps = capsys.readouterr()
    err_ps = json.loads(cap_ps.out)
    assert err_ps["error_type"] == "ClinicalBoundaryViolationError"
    assert "Input file not found" not in err_ps["error"]
    assert "boundary violation" in err_ps["error"]
    assert "PatientMRN" not in cap_ps.out + cap_ps.err

    # Exit 2: unsupported format (.xlsm / .txt)
    bad_ext = tmp_path / "macro_file.xlsm"
    bad_ext.write_bytes(b"not-a-valid-xlsx")
    rc_ext = cli_main(["inspect", "--file", str(bad_ext), "--kind", "po"])
    assert rc_ext == 2
    err_ext = json.loads(capsys.readouterr().out)
    assert err_ext["error_type"] == "ValueError"

    # Exit 2: missing file -> sanitized JSON (no full path leak)
    missing_path = tmp_path / "secret_missing_dir" / "missing_secret.csv"
    rc_missing = cli_main(["inspect", "--file", str(missing_path), "--kind", "po"])
    assert rc_missing == 2
    cap_miss = capsys.readouterr()
    err_miss = json.loads(cap_miss.out)
    assert err_miss["error_type"] == "FileNotFoundError"
    assert "missing_secret.csv" not in cap_miss.out

    # Exit 2: invalid --kind and invalid --erp-profile (with sensitive token) -> sanitized JSON, zero leak
    rc_kind = cli_main(["inspect", "--file", str(sap_po), "--kind", "12.345.678-9"])
    assert rc_kind == 2
    cap_kind = capsys.readouterr()
    err_kind = json.loads(cap_kind.out)
    assert err_kind["error_type"] == "ValueError"
    assert "12.345.678-9" not in cap_kind.out
    assert "12.345.678-9" not in cap_kind.err

    rc_prof = cli_main(["inspect", "--file", str(sap_po), "--kind", "po", "--erp-profile", "SECRET_ERP"])
    assert rc_prof == 2
    cap_prof = capsys.readouterr()
    err_prof = json.loads(cap_prof.out)
    assert err_prof["error_type"] == "ValueError"
    assert "SECRET_ERP" not in cap_prof.out
    assert "SECRET_ERP" not in cap_prof.err

    # Subprocess verification for exit 0, 1, 2
    proc0 = _run_valar_subprocess(["inspect", "--file", str(sap_po), "--kind", "po"])
    assert proc0.returncode == 0
    assert json.loads(proc0.stdout)["ready_for_audit"] is True

    proc1 = _run_valar_subprocess(["inspect", "--file", str(bad_schema), "--kind", "po"])
    assert proc1.returncode == 1
    assert json.loads(proc1.stdout)["ready_for_audit"] is False

    proc2 = _run_valar_subprocess(["inspect", "--file", str(phi_csv), "--kind", "po"])
    assert proc2.returncode == 2
    assert json.loads(proc2.stdout)["error_type"] == "ClinicalBoundaryViolationError"
    assert "12.345.678-9" not in proc2.stdout + proc2.stderr


def test_cli_signoff_exit_codes_0_1_2_and_verify_chain(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out_audit = tmp_path / "audit_for_signoff"
    assert (
        cli_main(
            [
                "clinic-audit",
                "--po-csv",
                str(TPL_DIR / "plantilla_compras_clinica_anon.csv"),
                "--agreed-prices-csv",
                str(TPL_DIR / "plantilla_precios_convenio_clinica_anon.csv"),
                "--out-dir",
                str(out_audit),
            ]
        )
        == 0
    )
    capsys.readouterr()

    events_jsonl = out_audit / "clinic_audit_events.jsonl"
    drafts_json = out_audit / "clinic_safe_staging_drafts.json"
    bundle = json.loads(drafts_json.read_text(encoding="utf-8"))
    drafts = bundle["drafts"]
    assert len(drafts) >= 2

    d1 = drafts[0]
    d2 = drafts[1]
    created_dt = datetime.fromisoformat(d1["created_at_utc"].replace("Z", "+00:00"))
    t_before = (created_dt - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    t_defer = (created_dt + timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    t_retro_defer = (created_dt + timedelta(seconds=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    t_approve = (created_dt + timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    t_expired = (created_dt + timedelta(seconds=3600)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Exit 0: DEFER then APPROVE within TTL (with --drafts-json) + verify == 0
    rc_defer = cli_main(
        [
            "signoff",
            "--events-jsonl",
            str(events_jsonl),
            "--draft-id",
            d1["draft_id"],
            "--decision",
            "DEFER",
            "--actor-id",
            "QF_JEFE_01",
            "--reason",
            "Revisando anexo convenio",
            "--drafts-json",
            str(drafts_json),
            "--as-of",
            t_defer,
        ]
    )
    assert rc_defer == 0
    defer_receipt = json.loads(capsys.readouterr().out)
    assert defer_receipt["decision"] == "DEFER"
    assert defer_receipt["chain_valid"] is True

    # Exit 1: retrograde timestamp before prior DEFER
    rc_retro_defer = cli_main(
        [
            "signoff",
            "--events-jsonl",
            str(events_jsonl),
            "--draft-id",
            d1["draft_id"],
            "--decision",
            "APPROVE",
            "--actor-id",
            "QF_JEFE_01",
            "--reason",
            "Intento retrogrado",
            "--as-of",
            t_retro_defer,
        ]
    )
    assert rc_retro_defer == 1
    retro_err = json.loads(capsys.readouterr().out)
    assert retro_err["recorded"] is False

    # Exit 0: APPROVE after DEFER within TTL
    rc_approve = cli_main(
        [
            "signoff",
            "--events-jsonl",
            str(events_jsonl),
            "--draft-id",
            d1["draft_id"],
            "--decision",
            "APPROVE",
            "--actor-id",
            "QF_JEFE_01",
            "--reason",
            "Aprobado para disputa formal",
            "--drafts-json",
            str(drafts_json),
            "--as-of",
            t_approve,
        ]
    )
    assert rc_approve == 0
    app_receipt = json.loads(capsys.readouterr().out)
    assert app_receipt["decision"] == "APPROVE"
    assert app_receipt["chain_valid"] is True

    # Exit 1: duplicate terminal decision
    rc_dup = cli_main(
        [
            "signoff",
            "--events-jsonl",
            str(events_jsonl),
            "--draft-id",
            d1["draft_id"],
            "--decision",
            "REJECT",
            "--actor-id",
            "QF_JEFE_01",
            "--reason",
            "Intento duplicado",
            "--as-of",
            t_approve,
        ]
    )
    assert rc_dup == 1
    assert json.loads(capsys.readouterr().out)["recorded"] is False

    # Exit 1: TTL expired on APPROVE for d2
    rc_exp_approve = cli_main(
        [
            "signoff",
            "--events-jsonl",
            str(events_jsonl),
            "--draft-id",
            d2["draft_id"],
            "--decision",
            "APPROVE",
            "--actor-id",
            "QF_JEFE_01",
            "--reason",
            "Aprobacion fuera de plazo",
            "--as-of",
            t_expired,
        ]
    )
    assert rc_exp_approve == 1
    assert json.loads(capsys.readouterr().out)["recorded"] is False

    # Exit 1: retrograde timestamp before draft creation for d2
    rc_before = cli_main(
        [
            "signoff",
            "--events-jsonl",
            str(events_jsonl),
            "--draft-id",
            d2["draft_id"],
            "--decision",
            "REJECT",
            "--actor-id",
            "QF_JEFE_01",
            "--reason",
            "Fecha anterior a creacion",
            "--as-of",
            t_before,
        ]
    )
    assert rc_before == 1
    assert json.loads(capsys.readouterr().out)["recorded"] is False

    # Exit 1: unknown draft_id
    rc_unknown = cli_main(
        [
            "signoff",
            "--events-jsonl",
            str(events_jsonl),
            "--draft-id",
            "DRF-999-UNKNOWN0",
            "--decision",
            "REJECT",
            "--actor-id",
            "QF_JEFE_01",
            "--reason",
            "Inexistente",
            "--as-of",
            t_approve,
        ]
    )
    assert rc_unknown == 1
    assert json.loads(capsys.readouterr().out)["recorded"] is False

    # Exit 1: tampered drafts_json mismatch
    tampered_drafts = copy.deepcopy(bundle)
    tampered_drafts["drafts"][1]["summary"] = "Mutacion no autorizada"
    tampered_drafts_path = tmp_path / "tampered_drafts.json"
    tampered_drafts_path.write_text(json.dumps(tampered_drafts), encoding="utf-8")
    rc_bad_dj = cli_main(
        [
            "signoff",
            "--events-jsonl",
            str(events_jsonl),
            "--draft-id",
            d2["draft_id"],
            "--decision",
            "REJECT",
            "--actor-id",
            "QF_JEFE_01",
            "--reason",
            "Rechazo con drafts alterado",
            "--drafts-json",
            str(tampered_drafts_path),
            "--as-of",
            t_expired,
        ]
    )
    assert rc_bad_dj == 1
    assert json.loads(capsys.readouterr().out)["recorded"] is False

    # Exit 1: tampered events_jsonl chain
    tampered_chain = copy.deepcopy(read_jsonl(events_jsonl))
    tampered_chain[1]["payload"]["tampered"] = "MUTATION"
    bad_chain_path = tmp_path / "tampered_chain.jsonl"
    bad_chain_path.write_text("\n".join(json.dumps(e) for e in tampered_chain) + "\n", encoding="utf-8")
    rc_bad_chain = cli_main(
        [
            "signoff",
            "--events-jsonl",
            str(bad_chain_path),
            "--draft-id",
            d2["draft_id"],
            "--decision",
            "REJECT",
            "--actor-id",
            "QF_JEFE_01",
            "--reason",
            "Cadena invalida",
            "--as-of",
            t_expired,
        ]
    )
    assert rc_bad_chain == 1
    assert json.loads(capsys.readouterr().out)["recorded"] is False

    # Exit 0 via subprocess: REJECT allowed on expired d2, followed by verify == 0
    proc_rej = _run_valar_subprocess(
        [
            "signoff",
            "--events-jsonl",
            str(events_jsonl),
            "--draft-id",
            d2["draft_id"],
            "--decision",
            "REJECT",
            "--actor-id",
            "QF_JEFE_01",
            "--reason",
            "Descartado tras vencimiento",
            "--drafts-json",
            str(drafts_json),
            "--as-of",
            t_expired,
        ]
    )
    assert proc_rej.returncode == 0
    rej_receipt = json.loads(proc_rej.stdout)
    assert rej_receipt["decision"] == "REJECT"
    assert rej_receipt["expired_at_decision"] is True
    assert rej_receipt["chain_valid"] is True

    assert cli_main(["verify", "--events-jsonl", str(events_jsonl)]) == 0
    capsys.readouterr()

    # Exit 2: security & input-contract errors with ZERO raw value leaks
    # (a) PHI / personal RUT in --actor-id
    rc_phi_actor = cli_main(
        [
            "signoff",
            "--events-jsonl",
            str(events_jsonl),
            "--draft-id",
            d2["draft_id"],
            "--decision",
            "DEFER",
            "--actor-id",
            "12.345.678-9",
            "--reason",
            "Valid",
            "--as-of",
            t_approve,
        ]
    )
    assert rc_phi_actor == 2
    cap_pa = capsys.readouterr()
    err_pa = json.loads(cap_pa.out)
    assert err_pa["error_type"] == "ClinicalBoundaryViolationError"
    assert "Input file not found" not in err_pa["error"]
    assert "National ID" in err_pa["error"] or "boundary violation" in err_pa["error"]
    assert "12.345.678-9" not in cap_pa.out + cap_pa.err

    # (b) PHI marker in --reason
    rc_phi_reason = cli_main(
        [
            "signoff",
            "--events-jsonl",
            str(events_jsonl),
            "--draft-id",
            d2["draft_id"],
            "--decision",
            "DEFER",
            "--actor-id",
            "AUDITOR_01",
            "--reason",
            "Ver ficha_clinica HC-991",
            "--as-of",
            t_approve,
        ]
    )
    assert rc_phi_reason == 2
    cap_pr = capsys.readouterr()
    err_pr = json.loads(cap_pr.out)
    assert err_pr["error_type"] == "ClinicalBoundaryViolationError"
    assert "Input file not found" not in err_pr["error"]
    assert "boundary violation" in err_pr["error"]
    assert "HC-991" not in cap_pr.out + cap_pr.err

    # (c) Naive --as-of datetime
    rc_naive = cli_main(
        [
            "signoff",
            "--events-jsonl",
            str(events_jsonl),
            "--draft-id",
            d2["draft_id"],
            "--decision",
            "DEFER",
            "--actor-id",
            "AUDITOR_01",
            "--reason",
            "Timestamp naive",
            "--as-of",
            "2026-12-08T10:00:00",
        ]
    )
    assert rc_naive == 2
    assert json.loads(capsys.readouterr().out)["error_type"] == "ValueError"

    # (d) Invalid --as-of string -> zero raw value leaked
    rc_bad_asof = cli_main(
        [
            "signoff",
            "--events-jsonl",
            str(events_jsonl),
            "--draft-id",
            d2["draft_id"],
            "--decision",
            "DEFER",
            "--actor-id",
            "AUDITOR_01",
            "--reason",
            "Bad timestamp",
            "--as-of",
            "INVALID_TS_SECRET_99",
        ]
    )
    assert rc_bad_asof == 2
    cap_ba = capsys.readouterr()
    assert json.loads(cap_ba.out)["error_type"] == "ValueError"
    assert "INVALID_TS_SECRET_99" not in cap_ba.out + cap_ba.err

    # (e) Missing events_jsonl file
    rc_miss_ev = cli_main(
        [
            "signoff",
            "--events-jsonl",
            str(tmp_path / "nonexistent_secret.jsonl"),
            "--draft-id",
            d2["draft_id"],
            "--decision",
            "DEFER",
            "--actor-id",
            "AUDITOR_01",
            "--reason",
            "Missing file",
        ]
    )
    assert rc_miss_ev == 2
    cap_me = capsys.readouterr()
    assert json.loads(cap_me.out)["error_type"] == "FileNotFoundError"
    assert "nonexistent_secret.jsonl" not in cap_me.out

    # (f) Invalid --decision choice -> sanitized JSON, zero raw value leaked
    rc_bad_dec = cli_main(
        [
            "signoff",
            "--events-jsonl",
            str(events_jsonl),
            "--draft-id",
            d2["draft_id"],
            "--decision",
            "MAYBE_SECRET",
            "--actor-id",
            "AUDITOR_01",
            "--reason",
            "Bad decision",
        ]
    )
    assert rc_bad_dec == 2
    cap_bd = capsys.readouterr()
    assert json.loads(cap_bd.out)["error_type"] == "ValueError"
    assert "MAYBE_SECRET" not in cap_bd.out + cap_bd.err

    # Subprocess verification for exit 1 and 2 on signoff
    proc_s1 = _run_valar_subprocess(
        [
            "signoff",
            "--events-jsonl",
            str(events_jsonl),
            "--draft-id",
            d1["draft_id"],
            "--decision",
            "APPROVE",
            "--actor-id",
            "AUDITOR_01",
            "--reason",
            "Duplicate via subprocess",
            "--as-of",
            t_approve,
        ]
    )
    assert proc_s1.returncode == 1
    assert json.loads(proc_s1.stdout)["recorded"] is False

    proc_s2 = _run_valar_subprocess(
        [
            "signoff",
            "--events-jsonl",
            str(events_jsonl),
            "--draft-id",
            d1["draft_id"],
            "--decision",
            "DEFER",
            "--actor-id",
            "AUDITOR_01",
            "--reason",
            "Naive via subprocess",
            "--as-of",
            "2026-12-08T10:00:00",
        ]
    )
    assert proc_s2.returncode == 2
    assert json.loads(proc_s2.stdout)["error_type"] == "ValueError"


def test_cli_or_block_audit_inspect_signoff_and_security_guards(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """End-to-end CLI verification for Module A3 (or-block-audit, inspect routing, signoff, fail-closed guards)."""
    from valar.modules.supply_clinic import INSPECTABLE_TABLE_KINDS as SUPPLY_KINDS

    assert len(SUPPLY_KINDS) == 8

    # 1. valar inspect on A3 templates (or_blocks and or_block_calendar) -> exit 0
    rc_insp_blk = cli_main(
        [
            "inspect",
            "--file",
            str(TPL_DIR / "plantilla_bloques_pabellon_anon.csv"),
            "--kind",
            "or_blocks",
            "--erp-profile",
            "auto",
        ]
    )
    assert rc_insp_blk == 0
    rep_blk = json.loads(capsys.readouterr().out)
    assert rep_blk["schema"] == "valar-or-block-inspector/1"
    assert rep_blk["ready_for_audit"] is True
    assert rep_blk["needs_block_calendar_file"] is False
    assert rep_blk["unrecognized_currency_rows"] == 0

    rc_insp_cal = cli_main(
        [
            "inspect",
            "--file",
            str(TPL_DIR / "plantilla_calendario_bloques_pabellon_anon.csv"),
            "--kind",
            "or_block_calendar",
        ]
    )
    assert rc_insp_cal == 0
    rep_cal = json.loads(capsys.readouterr().out)
    assert rep_cal["schema"] == "valar-or-block-inspector/1"
    assert rep_cal["ready_for_audit"] is True

    # 2. inspect or_blocks without both window cols -> needs_block_calendar_file=True (exit 0);
    #    with only 1 of the 2 window cols -> missing_required_columns (exit 1)
    no_win_csv = tmp_path / "or_no_window.csv"
    no_win_csv.write_text(
        "fecha;pabellon;bloque_id;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin\n"
        "2026-12-08;PAB_01;BLK_1;C01;REALIZADA;08:05;09:05\n",
        encoding="utf-8",
    )
    rc_nw = cli_main(["inspect", "--file", str(no_win_csv), "--kind", "or_blocks"])
    assert rc_nw == 0
    rep_nw = json.loads(capsys.readouterr().out)
    assert rep_nw["needs_block_calendar_file"] is True
    assert rep_nw["missing_required_columns"] == []

    half_win_csv = tmp_path / "or_half_window.csv"
    half_win_csv.write_text(
        "fecha;pabellon;bloque_id;hora_inicio_bloque;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin\n"
        "2026-12-08;PAB_01;BLK_1;08:00;C01;REALIZADA;08:05;09:05\n",
        encoding="utf-8",
    )
    rc_hw = cli_main(["inspect", "--file", str(half_win_csv), "--kind", "or_blocks"])
    assert rc_hw == 1
    rep_hw = json.loads(capsys.readouterr().out)
    assert rep_hw["ready_for_audit"] is False
    assert rep_hw["needs_block_calendar_file"] is False
    assert "hora_fin_bloque" in rep_hw["missing_required_columns"]

    # 3. Full or-block-audit -> verify -> signoff (DEFER -> APPROVE + +500ms REJECT AUD-201) -> verify
    out_a3 = tmp_path / "cli_a3"
    rc_a3 = cli_main(
        [
            "or-block-audit",
            "--or-blocks-csv",
            str(TPL_DIR / "plantilla_bloques_pabellon_anon.csv"),
            "--block-calendar-csv",
            str(TPL_DIR / "plantilla_calendario_bloques_pabellon_anon.csv"),
            "--erp-profile",
            "auto",
            "--org-id",
            "CLINICA_A3",
            "--idle-cost-clp-hr",
            "350000",
            "--overtime-cost-clp-hr",
            "450000",
            "--out-dir",
            str(out_a3),
        ]
    )
    assert rc_a3 == 0
    a3_out = json.loads(capsys.readouterr().out)
    assert a3_out["schema"] == "valar-or-block-audit/1"
    assert a3_out["org_id"] == "CLINICA_A3"
    assert a3_out["conservation_verified"] is True
    assert a3_out["event_chain_valid"] is True
    assert a3_out["blocks_audited"] == 6
    assert a3_out["safe_staging_drafts_count"] >= 2
    assert len(list_xlsx_sheets(out_a3 / "informe_ejecutivo_pabellon_bloques.xlsx")) == 7
    assert (out_a3 / "acciones_productividad_pabellon.csv").exists()
    assert (out_a3 / "informe_ejecutivo_pabellon_bloques.md").exists()

    a3_events = out_a3 / "or_block_audit_events.jsonl"
    a3_drafts_path = out_a3 / "or_block_safe_staging_drafts.json"
    assert cli_main(["verify", "--events-jsonl", str(a3_events)]) == 0
    capsys.readouterr()

    a3_bundle = json.loads(a3_drafts_path.read_text(encoding="utf-8"))
    d_a1 = a3_bundle["drafts"][0]
    d_a2 = a3_bundle["drafts"][1]
    created_dt = datetime.fromisoformat(d_a1["created_at_utc"].replace("Z", "+00:00"))
    expires_dt = datetime.fromisoformat(d_a2["expires_at_utc"].replace("Z", "+00:00"))

    assert (
        cli_main(
            [
                "signoff",
                "--events-jsonl",
                str(a3_events),
                "--drafts-json",
                str(a3_drafts_path),
                "--draft-id",
                d_a1["draft_id"],
                "--decision",
                "DEFER",
                "--actor-id",
                "JEFE_PABELLON",
                "--reason",
                "Revision CEYE en curso",
                "--as-of",
                (created_dt + timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        cli_main(
            [
                "signoff",
                "--events-jsonl",
                str(a3_events),
                "--drafts-json",
                str(a3_drafts_path),
                "--draft-id",
                d_a1["draft_id"],
                "--decision",
                "APPROVE",
                "--actor-id",
                "COO_CLINICA",
                "--reason",
                "Plan de mitigacion aprobado",
                "--as-of",
                (created_dt + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            ]
        )
        == 0
    )
    capsys.readouterr()

    # Sub-second +500ms REJECT on d_a2 verifies AUD-201 alignment end-to-end on A3 chain
    t_exp_500 = (expires_dt + timedelta(milliseconds=500)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    rc_rej_500 = cli_main(
        [
            "signoff",
            "--events-jsonl",
            str(a3_events),
            "--drafts-json",
            str(a3_drafts_path),
            "--draft-id",
            d_a2["draft_id"],
            "--decision",
            "REJECT",
            "--actor-id",
            "COO_CLINICA",
            "--reason",
            "Ventana TTL expirada en borde sub-segundo",
            "--as-of",
            t_exp_500,
        ]
    )
    assert rc_rej_500 == 0
    rej_receipt = json.loads(capsys.readouterr().out)
    assert rej_receipt["expired_at_decision"] is True
    assert rej_receipt["decided_at_utc"].endswith(".500000Z")
    assert cli_main(["verify", "--events-jsonl", str(a3_events)]) == 0
    capsys.readouterr()

    # 4. Fail-closed CLI security & contract guards (exit 2, sanitized JSON, zero raw leaks)
    # (a) PHI in --sheet (as_keys=True)
    rc_phi_sheet = cli_main(
        [
            "or-block-audit",
            "--or-blocks-csv",
            str(TPL_DIR / "plantilla_bloques_pabellon_anon.csv"),
            "--sheet",
            "PatientMRN_Sheet",
            "--out-dir",
            str(tmp_path / "fail_sheet"),
        ]
    )
    assert rc_phi_sheet == 2
    out_ps = json.loads(capsys.readouterr().out)
    assert out_ps["error_type"] == "ClinicalBoundaryViolationError"

    # (b) --calendar-sheet without --block-calendar-csv (clean name -> ValueError; PHI name -> ClinicalBoundaryViolationError AUD-404)
    rc_orphan_cs = cli_main(
        [
            "or-block-audit",
            "--or-blocks-csv",
            str(TPL_DIR / "plantilla_bloques_pabellon_anon.csv"),
            "--calendar-sheet",
            "Calendario",
            "--out-dir",
            str(tmp_path / "fail_cs"),
        ]
    )
    assert rc_orphan_cs == 2
    assert json.loads(capsys.readouterr().out)["error_type"] == "ValueError"

    rc_orphan_phi_cs = cli_main(
        [
            "or-block-audit",
            "--or-blocks-csv",
            str(TPL_DIR / "plantilla_bloques_pabellon_anon.csv"),
            "--calendar-sheet",
            "PatientMRN_Orphan",
            "--out-dir",
            str(tmp_path / "fail_orphan_phi_cs"),
        ]
    )
    assert rc_orphan_phi_cs == 2
    assert json.loads(capsys.readouterr().out)["error_type"] == "ClinicalBoundaryViolationError"

    # (c) PHI in --calendar-sheet (as_keys=True)
    rc_phi_cs = cli_main(
        [
            "or-block-audit",
            "--or-blocks-csv",
            str(TPL_DIR / "plantilla_bloques_pabellon_anon.csv"),
            "--block-calendar-csv",
            str(TPL_DIR / "plantilla_calendario_bloques_pabellon_anon.csv"),
            "--calendar-sheet",
            "Ficha_Clinica_2026",
            "--out-dir",
            str(tmp_path / "fail_phi_cs"),
        ]
    )
    assert rc_phi_cs == 2
    assert json.loads(capsys.readouterr().out)["error_type"] == "ClinicalBoundaryViolationError"

    # (d) AUD-312 inverted turnover thresholds + non-positive idle cost
    rc_inv_turn = cli_main(
        [
            "or-block-audit",
            "--or-blocks-csv",
            str(TPL_DIR / "plantilla_bloques_pabellon_anon.csv"),
            "--turnover-target-min",
            "30",
            "--turnover-alert-min",
            "15",
            "--out-dir",
            str(tmp_path / "fail_turn"),
        ]
    )
    assert rc_inv_turn == 2
    assert json.loads(capsys.readouterr().out)["error_type"] == "ValueError"

    rc_zero_cost = cli_main(
        [
            "or-block-audit",
            "--or-blocks-csv",
            str(TPL_DIR / "plantilla_bloques_pabellon_anon.csv"),
            "--idle-cost-clp-hr",
            "0",
            "--out-dir",
            str(tmp_path / "fail_cost"),
        ]
    )
    assert rc_zero_cost == 2
    assert json.loads(capsys.readouterr().out)["error_type"] == "ValueError"

    # (e) Corporate RUT >= 50M in A3 MUST trigger ClinicalBoundaryViolationError (caught before PermissionError)
    corp_rut_csv = tmp_path / "or_corp_rut.csv"
    corp_rut_csv.write_text(
        "fecha;pabellon;bloque_id;hora_inicio_bloque;hora_fin_bloque;case_id_anon;estado_caso;hora_real_inicio;hora_real_fin;equipo_anon\n"
        "2026-12-08;PAB_01;BLK_1;08:00;12:00;C01;REALIZADA;08:05;09:05;76.123.456-7\n",
        encoding="utf-8",
    )
    rc_rut = cli_main(
        [
            "or-block-audit",
            "--or-blocks-csv",
            str(corp_rut_csv),
            "--out-dir",
            str(tmp_path / "fail_rut"),
        ]
    )
    assert rc_rut == 2
    cap_rut = capsys.readouterr()
    assert json.loads(cap_rut.out)["error_type"] == "ClinicalBoundaryViolationError"
    assert "76.123.456-7" not in cap_rut.out + cap_rut.err

    # (f) Invalid --erp-profile choice -> strict JSON error (zero raw stderr leak)
    rc_bad_prof = cli_main(
        [
            "or-block-audit",
            "--or-blocks-csv",
            str(TPL_DIR / "plantilla_bloques_pabellon_anon.csv"),
            "--erp-profile",
            "BAD_SECRET_PROF_99",
            "--out-dir",
            str(tmp_path / "fail_prof"),
        ]
    )
    assert rc_bad_prof == 2
    cap_bp = capsys.readouterr()
    assert json.loads(cap_bp.out)["error_type"] == "ValueError"
    assert "BAD_SECRET_PROF_99" not in cap_bp.out + cap_bp.err

    # 5. Subprocess smoke check for valar or-block-audit
    proc_a3 = _run_valar_subprocess(
        [
            "or-block-audit",
            "--or-blocks-csv",
            str(TPL_DIR / "plantilla_bloques_pabellon_anon.csv"),
            "--out-dir",
            str(tmp_path / "sub_a3"),
        ]
    )
    assert proc_a3.returncode == 0
    assert json.loads(proc_a3.stdout)["conservation_verified"] is True
