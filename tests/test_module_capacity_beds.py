"""Tests for Wedge #2: Intra-Hospital Exit-Block + Regional Bed Audit & FHIR SAFR."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

from valar.core import (
    ClinicalBoundaryViolationError,
    DeterministicFloatError,
    assert_no_floats,
    assert_no_phi_or_samd,
    read_jsonl,
    verify_chain,
)
from valar.modules.capacity_beds import (
    analyze_intra_hospital_flow,
    run_bed_network_audit,
    validate_safr_hrd_measurereport,
)

ROOT = Path(__file__).resolve().parents[1]
REF_DIR = ROOT / "data" / "reference"
DEIS_CSV = REF_DIR / "deis_rem20_chile_2025_2026.csv"


def test_reference_manifest_sha256_seals_deis_and_modularity_proof() -> None:
    manifest = json.loads((REF_DIR / "MANIFEST_SHA256.json").read_text(encoding="utf-8"))
    datasets = manifest["datasets"]
    assert "deis_rem20_chile_2025_2026.csv" in datasets
    assert "proofs/core_modularity_proof.json" in datasets

    for rel_path, meta in datasets.items():
        target = REF_DIR / rel_path
        assert target.exists(), f"Missing sealed reference asset: {rel_path}"
        raw = target.read_bytes()
        assert len(raw) == meta["bytes"]
        assert hashlib.sha256(raw).hexdigest() == meta["sha256"]

    assert (
        datasets["deis_rem20_chile_2025_2026.csv"]["sha256"]
        == "a6c4425f8f8d2657b24e010bae2ce6d1cbbfce989e9c9a26c39793f3e40c75cd"
    )
    proof = json.loads((REF_DIR / "proofs" / "core_modularity_proof.json").read_text(encoding="utf-8"))
    assert proof["shared_chain_valid"] is True
    assert proof["module_b1_procurement_pareto"]["raw_rows"] == 29039
    assert_no_floats(proof)
    assert_no_phi_or_samd(proof)


def test_bed_network_audit_on_real_chile_rem20(tmp_path: Path) -> None:
    out_dir = tmp_path / "beds_out"
    res = run_bed_network_audit(DEIS_CSV, out_dir)

    intra = res["intra_hospital_2026"]
    assert intra["conservation"]["conserved"] is True
    assert intra["top6_wards_saturated_share_pct"] == "83.68"
    assert intra["exit_block_coupling"]["p_uti_ge85_given_medios_ge85_pct"] == "89.11"
    assert intra["exit_block_coupling"]["p_uci_ge85_given_uti_ge85_pct"] == "76.84"
    assert intra["latest_month_rm_dual_lock"]["dual_lock_hospitals_count"] == 13
    assert any(w["ward_code"] == "427" for w in intra["prolonged_los_wards_ge90d"])

    for key in ("rm_adult_icu_405", "rm_pediatric_icu_411", "valparaiso_adult_icu_405", "osorno_adult_icu_405"):
        assert res[key]["conservation"]["conserved"] is True

    assert any(
        a["node_id"] == "109101" and a["period"] == "2026-10" and a["alert"] == "STALE_NODE"
        for a in res["rm_pediatric_icu_411"]["stale_node_alerts"]
    )
    assert len(res["rm_adult_icu_405"]["capacity_drop_alerts"]) + len(res["rm_pediatric_icu_411"]["capacity_drop_alerts"]) == 17
    assert res["fhir_safr"]["conformant"] is True
    assert_no_floats(res)
    assert_no_phi_or_samd(res)

    events = read_jsonl(out_dir / "bed_audit_events.jsonl")
    assert verify_chain(events) == []
    assert (out_dir / "minuta_capacidad_red.md").exists()


def test_fhir_safr_validation_rejects_bad_payloads(tmp_path: Path) -> None:
    out_dir = tmp_path / "beds_fhir"
    run_bed_network_audit(DEIS_CSV, out_dir)
    doc = json.loads((out_dir / "sample_safr_measurereport.json").read_text(encoding="utf-8"))
    assert validate_safr_hrd_measurereport(doc) == []

    bad_neg = copy.deepcopy(doc)
    bad_neg["group"][0]["population"][0]["count"] = -1
    assert validate_safr_hrd_measurereport(bad_neg)

    bad_float = copy.deepcopy(doc)
    bad_float["group"][0]["population"][0]["count"] = 10.5
    with pytest.raises(DeterministicFloatError):
        validate_safr_hrd_measurereport(bad_float)

    bad_patient = copy.deepcopy(doc)
    bad_patient["subject"] = {"reference": "Patient/999"}
    with pytest.raises(ClinicalBoundaryViolationError):
        validate_safr_hrd_measurereport(bad_patient)

    bad_csv = tmp_path / "bad_deis.csv"
    bad_csv.write_text("PERIODO;COD_SSS;CODIGO_ESTABLECIMIENTO;ESTABLECIMIENTO;COD_AREA_FUNCIONAL;AREA_FUNCIONAL;MES;DIAS_CAMAS_OCUPADAS;DIAS_CAMAS_DISPONIBLES;patient_id\n2026;09;1;H;405;UCI;1;10;20;P1\n", encoding="utf-8")
    with pytest.raises(ClinicalBoundaryViolationError):
        analyze_intra_hospital_flow(bad_csv)
