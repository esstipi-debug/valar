"""HL7 FHIR R4 US-SAFR HRD MeasureReport builder and strict No-PHI structural validator."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from valar.core import assert_no_floats, assert_no_phi_or_samd

US_SAFR_PROFILE = "http://hl7.org/fhir/us/davinci-deqm/StructureDefinition/indv-measurereport-deqm"
US_SAFR_HRD_MEASURE = "http://hl7.org/fhir/us/safr/Measure/HRDMeasureExample|1.0.0"
US_SAFR_CODE_SYSTEM = "http://hl7.org/fhir/us/safr/CodeSystem/us-safr-hrd-example-codes"
POPULATION_SYSTEM = "http://terminology.hl7.org/CodeSystem/measure-population"

ALLOWED_BED_CODES: dict[str, str] = {
    "numInPtBeds": "Number Inpatient Beds",
    "numInPtBedsAdult": "Number Inpatient Adult Beds",
    "numInPtBedsPed": "Number Inpatient Ped Beds",
    "numICUBeds": "Number ICU Beds",
    "numICUBedsAdult": "Number ICU Adult Beds",
    "numICUBedsPed": "Number ICU Ped Beds",
    "numInPtBedsOcc": "Number Inpatient Occupancy Beds",
    "numInPtBedsOccAdult": "Number Inpatient Occupancy Adult Beds",
    "numInPtBedsOccPed": "Number Inpatient Occupancy Ped Beds",
    "numICUBedsOcc": "Number ICU Occupancy Beds",
    "numICUBedsOccAdult": "Number ICU Occupancy Adult Beds",
    "numICUBedsOccPed": "Number ICU Occupancy Pediatric Beds",
}


def build_safr_hrd_measurereport(
    *,
    facility_id: str,
    facility_name: str,
    period_start: str,
    period_end: str,
    counts: Mapping[str, int],
    report_date: str | None = None,
) -> dict[str, Any]:
    """Construct a facility-level aggregate HL7 FHIR R4 US-SAFR HRD MeasureReport."""
    if not counts:
        raise ValueError("counts must contain at least one US-SAFR bed code")
    groups: list[dict[str, Any]] = []
    for code, raw_val in counts.items():
        if code not in ALLOWED_BED_CODES:
            raise ValueError(f"Unsupported US-SAFR bed code: {code!r}")
        if isinstance(raw_val, bool) or not isinstance(raw_val, int) or raw_val < 0:
            raise ValueError(f"Count for {code!r} must be a non-negative int, got {raw_val!r}")
        groups.append(
            {
                "id": f"{code}-capacity-group",
                "code": {
                    "coding": [
                        {
                            "system": US_SAFR_CODE_SYSTEM,
                            "code": code,
                            "display": ALLOWED_BED_CODES[code],
                        }
                    ]
                },
                "population": [
                    {
                        "id": f"{code}-initial-population",
                        "code": {
                            "coding": [
                                {
                                    "system": POPULATION_SYSTEM,
                                    "code": "initial-population",
                                    "display": "Initial Population",
                                }
                            ]
                        },
                        "count": raw_val,
                    }
                ],
            }
        )

    doc: dict[str, Any] = {
        "resourceType": "MeasureReport",
        "id": f"valar-safr-{facility_id}-{period_start[:10]}",
        "meta": {"profile": [US_SAFR_PROFILE]},
        "status": "complete",
        "type": "summary",
        "measure": US_SAFR_HRD_MEASURE,
        "date": report_date or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reporter": {
            "identifier": {"system": "urn:valar:facility-pk", "value": facility_id},
            "display": facility_name,
        },
        "period": {"start": period_start, "end": period_end},
        "group": groups,
    }
    assert_no_phi_or_samd(doc)
    assert_no_floats(doc)
    return doc


def validate_safr_hrd_measurereport(doc: Mapping[str, Any]) -> list[str]:
    """Validate structural conformance against HL7 FHIR R4 US-SAFR HRD after fail-closed safety guards."""
    assert_no_phi_or_samd(doc)
    assert_no_floats(doc)

    errors: list[str] = []
    if doc.get("resourceType") != "MeasureReport":
        errors.append("resourceType must be 'MeasureReport'")
    if doc.get("status") != "complete":
        errors.append("status must be 'complete'")
    if doc.get("type") not in {"summary", "individual"}:
        errors.append("type must be 'summary' or 'individual'")
    if doc.get("measure") != US_SAFR_HRD_MEASURE:
        errors.append(f"measure must equal {US_SAFR_HRD_MEASURE!r}")

    profiles = (doc.get("meta") or {}).get("profile") if isinstance(doc.get("meta"), Mapping) else None
    if not isinstance(profiles, list) or US_SAFR_PROFILE not in profiles:
        errors.append(f"meta.profile must include {US_SAFR_PROFILE!r}")

    period = doc.get("period")
    if not isinstance(period, Mapping) or not period.get("start") or not period.get("end"):
        errors.append("period.start and period.end are required")

    reporter = doc.get("reporter")
    if not isinstance(reporter, Mapping) or not str(reporter.get("display") or "").strip():
        errors.append("reporter.display is required")

    groups = doc.get("group")
    if not isinstance(groups, list) or not groups:
        errors.append("group must be a non-empty list")
        return errors

    for idx, g in enumerate(groups):
        if not isinstance(g, Mapping):
            errors.append(f"group[{idx}] must be an object")
            continue
        codings = (g.get("code") or {}).get("coding") if isinstance(g.get("code"), Mapping) else None
        if not isinstance(codings, list) or not codings:
            errors.append(f"group[{idx}].code.coding is required")
            continue
        c0 = codings[0] if isinstance(codings[0], Mapping) else {}
        if c0.get("system") != US_SAFR_CODE_SYSTEM:
            errors.append(f"group[{idx}] system must be {US_SAFR_CODE_SYSTEM!r}")
        if c0.get("code") not in ALLOWED_BED_CODES:
            errors.append(f"group[{idx}] unsupported code {c0.get('code')!r}")

        pops = g.get("population")
        if not isinstance(pops, list) or not pops:
            errors.append(f"group[{idx}].population must be non-empty")
            continue
        for p_idx, pop in enumerate(pops):
            cnt = pop.get("count") if isinstance(pop, Mapping) else None
            if isinstance(cnt, bool) or not isinstance(cnt, int) or cnt < 0:
                errors.append(f"group[{idx}].population[{p_idx}].count must be non-negative int, got {cnt!r}")

    return errors
