"""Core Function 2: Fail-closed No-PHI, No-SaMD, and zero-float boundary guards."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any


class ClinicalBoundaryViolationError(PermissionError):
    """Raised fail-closed if PHI, patient references, or SaMD markers enter any payload."""


class DeterministicFloatError(ValueError):
    """Raised if a Python float enters deterministic accounting or emitted envelopes."""


PHI_FORBIDDEN_MARKERS: tuple[str, ...] = (
    "ficha_clinica",
    "historia_clinica",
    "rut_paciente",
    "nombre_paciente",
    "diagnostico_paciente",
    "receta_medica",
    "evolucion_clinica",
    "epicrisis",
    "cie10",
    "ds41_paciente",
    "nota_enfermeria",
    "diagnostico",
    "episodio_clinico",
    "numero_ficha",
    "prevision_paciente",
    "id_paciente",
    "paciente_rut",
    "patient_id",
    "patient_name",
    "mrn",
    "medical_record_number",
    "ssn",
    "patient_ssn",
    "birth_date",
    "date_of_birth",
    "dob",
    "icd10",
    "encounter_id",
)

SAMD_FORBIDDEN_MARKERS: tuple[str, ...] = (
    "triage_score",
    "dosage_recommendation",
    "diagnosis_probability",
    "clinical_prescription",
    "predicted_mortality",
    "sepsis_score",
    "treatment_order",
)

PHI_FHIR_RESOURCE_TYPES: frozenset[str] = frozenset(
    {"patient", "observation", "condition", "diagnosticreport", "medicationrequest", "encounter"}
)

CHILEAN_RUT_RE = re.compile(
    r"(?<![\d.])(\d{7,8}|\d{1,2}\.\d{3}\.\d{3})-[\dkK]\b(?!-[A-Za-z]{2}\d{2}\b)"
)
_PATIENT_REF_RE = re.compile(r"(^|/)patient/", re.IGNORECASE)
_GUARD_SEP_RE = re.compile(r"[\s/-]+")
_SHORT_AMBIGUOUS_MARKERS: frozenset[str] = frozenset({"dob", "mrn", "ssn", "diagnostico"})
_SHORT_AMBIGUOUS_VALUE_RE = re.compile(r"(?<![a-z])(?:dob|mrn|ssn|diagnostico)(?![a-z])")
_CORPORATE_RUT_MIN = 50_000_000


def _normalize_for_guard(text: str) -> tuple[str, str]:
    """Return (NFKD diacritic-stripped casefolded text, underscore-separated form)."""
    decomposed = unicodedata.normalize("NFKD", text)
    norm = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()
    norm_underscored = _GUARD_SEP_RE.sub("_", norm)
    return norm, norm_underscored


def _normalize_col_name(name: str) -> str:
    _, underscored = _normalize_for_guard(name.strip())
    return underscored


def _is_corporate_rut_allowed_col(
    col_name: str,
    allowed_exact: frozenset[str],
    allowed_compact: frozenset[str],
) -> bool:
    if not allowed_exact:
        return False
    norm_u = _normalize_col_name(col_name)
    return norm_u in allowed_exact or norm_u.replace("_", "") in allowed_compact


def _scan_string(
    value: str,
    all_markers: tuple[str, ...],
    value_substring_markers: tuple[str, ...],
    path: str,
    *,
    is_key: bool,
    allow_corporate_rut: bool,
) -> None:
    norm, norm_underscored = _normalize_for_guard(value)

    if is_key:
        for tok in all_markers:
            if tok in norm_underscored:
                raise ClinicalBoundaryViolationError(
                    f"No-PHI / No-SaMD boundary violation (rule={tok!r}) at {path}"
                )
        if CHILEAN_RUT_RE.search(value):
            raise ClinicalBoundaryViolationError(
                f"National ID pattern detected in key at {path}"
            )
        return

    for tok in value_substring_markers:
        if tok in norm_underscored:
            raise ClinicalBoundaryViolationError(
                f"No-PHI / No-SaMD boundary violation (rule={tok!r}) at {path}"
            )

    short_match = _SHORT_AMBIGUOUS_VALUE_RE.search(norm)
    if short_match is not None:
        raise ClinicalBoundaryViolationError(
            f"No-PHI / No-SaMD boundary violation (rule={short_match.group(0)!r}) at {path}"
        )

    for rut_match in CHILEAN_RUT_RE.finditer(value):
        if not allow_corporate_rut:
            raise ClinicalBoundaryViolationError(
                f"National ID pattern detected in string payload at {path}"
            )
        rut_num = int(rut_match.group(1).replace(".", ""))
        if rut_num < _CORPORATE_RUT_MIN:
            raise ClinicalBoundaryViolationError(
                f"Personal national ID pattern detected in string payload at {path}"
            )


def _scan_value(
    value: Any,
    all_markers: tuple[str, ...],
    value_substring_markers: tuple[str, ...],
    path: str,
    *,
    is_key: bool,
    allow_corporate_rut: bool,
    allowed_corp_exact: frozenset[str],
    allowed_corp_compact: frozenset[str],
) -> None:
    if isinstance(value, str):
        _scan_string(
            value,
            all_markers,
            value_substring_markers,
            path,
            is_key=is_key,
            allow_corporate_rut=allow_corporate_rut,
        )
        return

    if isinstance(value, Mapping):
        rt = value.get("resourceType")
        if isinstance(rt, str) and rt.strip().casefold() in PHI_FHIR_RESOURCE_TYPES:
            raise ClinicalBoundaryViolationError(
                f"Forbidden patient-level FHIR resourceType at {path}"
            )
        subj = value.get("subject")
        if isinstance(subj, Mapping):
            ref = subj.get("reference")
            if isinstance(ref, str) and _PATIENT_REF_RE.search(ref.strip()):
                raise ClinicalBoundaryViolationError(
                    f"Forbidden patient subject reference at {path}.subject"
                )
        for idx, (k, v) in enumerate(value.items()):
            k_str = str(k)
            _scan_string(
                k_str,
                all_markers,
                value_substring_markers,
                f"{path}[key#{idx}]",
                is_key=True,
                allow_corporate_rut=False,
            )
            child_allow_corp = _is_corporate_rut_allowed_col(
                k_str, allowed_corp_exact, allowed_corp_compact
            )
            _scan_value(
                v,
                all_markers,
                value_substring_markers,
                f"{path}[{k_str!r}]",
                is_key=False,
                allow_corporate_rut=child_allow_corp,
                allowed_corp_exact=allowed_corp_exact,
                allowed_corp_compact=allowed_corp_compact,
            )
        return

    if isinstance(value, (list, tuple, set, frozenset)):
        for idx, item in enumerate(value):
            _scan_value(
                item,
                all_markers,
                value_substring_markers,
                f"{path}[{idx}]",
                is_key=is_key,
                allow_corporate_rut=allow_corporate_rut,
                allowed_corp_exact=allowed_corp_exact,
                allowed_corp_compact=allowed_corp_compact,
            )


def assert_no_phi_or_samd(
    payload: Any,
    extra_markers: Iterable[str] = (),
    *,
    allow_corporate_rut_in_cols: Iterable[str] = (),
    as_keys: bool = False,
) -> None:
    """Fail closed if any PHI marker, ID pattern, Patient reference, or SaMD key appears."""
    normalized_markers = {
        _normalize_for_guard(m.strip())[1]
        for m in (*PHI_FORBIDDEN_MARKERS, *SAMD_FORBIDDEN_MARKERS, *extra_markers)
        if m and m.strip()
    }
    all_markers = tuple(sorted(m for m in normalized_markers if m))
    value_substring_markers = tuple(m for m in all_markers if m not in _SHORT_AMBIGUOUS_MARKERS)

    allowed_corp_exact = frozenset(
        norm_col
        for col in allow_corporate_rut_in_cols
        if col and col.strip() and (norm_col := _normalize_col_name(col))
    )
    allowed_corp_compact = frozenset(col.replace("_", "") for col in allowed_corp_exact)

    _scan_value(
        payload,
        all_markers,
        value_substring_markers,
        "$",
        is_key=as_keys,
        allow_corporate_rut=False,
        allowed_corp_exact=allowed_corp_exact,
        allowed_corp_compact=allowed_corp_compact,
    )


def assert_no_floats(payload: Any, path: str = "$") -> None:
    """Fail closed if any Python float exists anywhere in the payload (keys or values)."""
    if isinstance(payload, float):
        raise DeterministicFloatError(
            f"Python float forbidden in deterministic payload at {path} (type={type(payload).__name__})"
        )
    if isinstance(payload, Mapping):
        for idx, (k, v) in enumerate(payload.items()):
            assert_no_floats(k, f"{path}[key#{idx}]")
            key_label = k if isinstance(k, str) else f"key#{idx}"
            assert_no_floats(v, f"{path}.{key_label}")
    elif isinstance(payload, (list, tuple, set, frozenset)):
        for idx, item in enumerate(payload):
            assert_no_floats(item, f"{path}[{idx}]")
