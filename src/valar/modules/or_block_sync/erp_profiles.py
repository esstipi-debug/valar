"""ERP Header Profiles & Safe Pre-Read Resolution for Module A3 (OR Block Sync).

Supports profiles ``auto``, ``generic``, ``medisyn``, ``trakcare``, and ``sap`` across
``or_blocks`` and ``or_block_calendar``. Enforces strict zero-PHI and zero-RUT intake
(``structural_cols=None`` and ``corporate_rut_cols=()`` on all profiles and tables).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from valar.core import assert_no_phi_or_samd, read_table_headers_safe

SUPPORTED_ERP_PROFILES: tuple[str, ...] = (
    "auto",
    "generic",
    "medisyn",
    "trakcare",
    "sap",
)
_CONCRETE_ERP_PROFILES: tuple[str, ...] = ("generic", "medisyn", "trakcare", "sap")
_AUTO_CANDIDATE_PROFILES: tuple[str, ...] = ("medisyn", "trakcare", "sap")

OR_BLOCK_TABLE_KINDS: tuple[str, ...] = (
    "or_blocks",
    "or_block_calendar",
)
_OR_BLOCK_TABLE_KIND_SET: frozenset[str] = frozenset(OR_BLOCK_TABLE_KINDS)
_SUPPORTED_PROFILE_SET: frozenset[str] = frozenset(SUPPORTED_ERP_PROFILES)

_COL_SEP_RE = re.compile(r"[\s/-]+")

_REQUIRED_COLS_BY_TABLE: dict[str, tuple[str, ...]] = {
    "or_blocks": (
        "fecha",
        "pabellon",
        "bloque_id",
        "case_id_anon",
        "estado_caso",
    ),
    "or_block_calendar": (
        "fecha",
        "pabellon",
        "bloque_id",
        "hora_inicio_bloque",
        "hora_fin_bloque",
    ),
}

_GENERIC_CALENDAR_MAP: dict[str, tuple[str, ...]] = {
    "fecha": (
        "date",
        "fecha_bloque",
        "fecha_cirugia",
        "fecha_operacion",
        "op_date",
        "block_date",
    ),
    "pabellon": (
        "quirofano",
        "sala",
        "sala_pabellon",
        "or_room",
        "pabellon_id",
        "room_id",
        "theatre_room",
    ),
    "bloque_id": (
        "bloque",
        "id_bloque",
        "cod_bloque",
        "codigo_bloque",
        "block_id",
        "or_block",
        "turno_bloque",
    ),
    "hora_inicio_bloque": (
        "inicio_bloque",
        "block_start",
        "block_start_time",
        "hora_apertura_bloque",
        "apertura_bloque",
        "hora_ini_bloque",
    ),
    "hora_fin_bloque": (
        "fin_bloque",
        "termino_bloque",
        "hora_termino_bloque",
        "block_end",
        "block_end_time",
        "hora_cierre_bloque",
        "cierre_bloque",
    ),
    "especialidad": (
        "specialty",
        "servicio_quirurgico",
        "area_quirurgica",
        "especialidad_quirurgica",
    ),
}

_GENERIC_ALIAS_MAPS: dict[str, dict[str, tuple[str, ...]]] = {
    "or_block_calendar": dict(_GENERIC_CALENDAR_MAP),
    "or_blocks": {
        **_GENERIC_CALENDAR_MAP,
        "case_id_anon": (
            "case_id",
            "caso_anon",
            "id_caso",
            "id_caso_anon",
            "episodio_anon",
            "cirugia_id",
            "cirugia_anon",
            "caso_quirurgico_anon",
        ),
        "estado_caso": (
            "estado",
            "status",
            "case_status",
            "estado_cirugia",
            "situacion_caso",
        ),
        "hora_prog_inicio": (
            "inicio_programado",
            "prog_inicio",
            "scheduled_start",
            "sched_start",
            "hora_programada_inicio",
            "hora_cita_inicio",
        ),
        "hora_prog_fin": (
            "fin_programado",
            "termino_programado",
            "prog_fin",
            "scheduled_end",
            "sched_end",
            "hora_programada_fin",
            "hora_termino_programado",
        ),
        "hora_real_inicio": (
            "inicio_real",
            "real_inicio",
            "actual_start",
            "wheels_in",
            "ingreso_pabellon",
            "hora_ingreso_pabellon",
        ),
        "hora_real_fin": (
            "fin_real",
            "termino_real",
            "real_fin",
            "actual_end",
            "wheels_out",
            "egreso_pabellon",
            "hora_salida_pabellon",
            "hora_egreso_pabellon",
        ),
        "causa_suspension": (
            "motivo_suspension",
            "suspension_reason",
            "razon_suspension",
            "causa_cancelacion",
            "motivo_cancelacion",
            "cancellation_reason",
        ),
        "causa_atraso": (
            "motivo_atraso",
            "delay_reason",
            "razon_atraso",
            "causa_demora",
            "motivo_demora",
        ),
        "equipo_anon": (
            "equipo",
            "equipo_quirurgico_anon",
            "team_anon",
            "grupo_quirurgico_anon",
            "staff_team_anon",
        ),
        "hora_liberacion_ceye": (
            "liberacion_ceye",
            "ceye_release_time",
            "hora_ceye",
            "ceye_ready_time",
            "esterilizacion_lista",
            "cssd_release_time",
        ),
        "hora_check_consignacion": (
            "check_consignacion",
            "consignment_check_time",
            "hora_consignacion",
            "consignacion_lista",
            "caja_lista_hora",
            "tray_ready_time",
        ),
    },
}

_MEDISYN_CALENDAR_EXT: dict[str, tuple[str, ...]] = {
    "fecha": ("fecha_pabellon_medisyn",),
    "pabellon": ("pabellon_medisyn", "sala_medisyn"),
    "bloque_id": ("bloque_medisyn", "cod_bloque_medisyn"),
    "hora_inicio_bloque": ("hora_ini_bloque_medisyn",),
    "hora_fin_bloque": ("hora_fin_bloque_medisyn",),
    "especialidad": ("especialidad_medisyn",),
}

_TRAKCARE_CALENDAR_EXT: dict[str, tuple[str, ...]] = {
    "fecha": ("or_date_tc", "session_date_tc"),
    "pabellon": ("or_theatre_tc", "rb_res_theatre_tc"),
    "bloque_id": ("session_id_tc", "or_block_tc"),
    "hora_inicio_bloque": ("session_start_tc", "block_start_tc"),
    "hora_fin_bloque": ("session_end_tc", "block_end_tc"),
    "especialidad": ("specialty_tc",),
}

_SAP_CALENDAR_EXT: dict[str, tuple[str, ...]] = {
    "fecha": ("op_datum_sap", "opdat_sap"),
    "pabellon": ("op_saal_sap", "pabellon_sap"),
    "bloque_id": ("op_block_sap", "block_id_sap"),
    "hora_inicio_bloque": ("block_von_sap",),
    "hora_fin_bloque": ("block_bis_sap",),
    "especialidad": ("fachabt_sap",),
}

_ERP_EXTENSIONS: dict[str, dict[str, dict[str, tuple[str, ...]]]] = {
    "medisyn": {
        "or_block_calendar": _MEDISYN_CALENDAR_EXT,
        "or_blocks": {
            **_MEDISYN_CALENDAR_EXT,
            "case_id_anon": ("folio_pabellon_anon", "caso_medisyn_anon"),
            "estado_caso": ("estado_pabellon_medisyn",),
            "hora_prog_inicio": ("hora_prog_ini_medisyn",),
            "hora_prog_fin": ("hora_prog_fin_medisyn",),
            "hora_real_inicio": ("hora_real_ini_medisyn",),
            "hora_real_fin": ("hora_real_fin_medisyn",),
            "causa_suspension": ("motivo_susp_medisyn",),
            "causa_atraso": ("motivo_atraso_medisyn",),
            "equipo_anon": ("equipo_medisyn_anon",),
            "hora_liberacion_ceye": ("hora_ceye_medisyn",),
            "hora_check_consignacion": ("hora_consig_medisyn",),
        },
    },
    "trakcare": {
        "or_block_calendar": _TRAKCARE_CALENDAR_EXT,
        "or_blocks": {
            **_TRAKCARE_CALENDAR_EXT,
            "case_id_anon": ("theatre_case_anon", "or_case_tc_anon"),
            "estado_caso": ("theatre_status_tc", "case_status_tc"),
            "hora_prog_inicio": ("sched_start_tc",),
            "hora_prog_fin": ("sched_end_tc",),
            "hora_real_inicio": ("actual_start_tc", "wheels_in_tc"),
            "hora_real_fin": ("actual_end_tc", "wheels_out_tc"),
            "causa_suspension": ("cancel_reason_tc",),
            "causa_atraso": ("delay_reason_tc",),
            "equipo_anon": ("team_code_tc_anon",),
            "hora_liberacion_ceye": ("cssd_ready_tc",),
            "hora_check_consignacion": ("tray_check_tc",),
        },
    },
    "sap": {
        "or_block_calendar": _SAP_CALENDAR_EXT,
        "or_blocks": {
            **_SAP_CALENDAR_EXT,
            "case_id_anon": ("falnr_anon", "case_sap_anon"),
            "estado_caso": ("op_status_sap",),
            "hora_prog_inicio": ("plan_von_sap",),
            "hora_prog_fin": ("plan_bis_sap",),
            "hora_real_inicio": ("ist_von_sap",),
            "hora_real_fin": ("ist_bis_sap",),
            "causa_suspension": ("storno_grund_sap",),
            "causa_atraso": ("verzug_grund_sap",),
            "equipo_anon": ("op_team_sap_anon",),
            "hora_liberacion_ceye": ("zsva_frei_sap",),
            "hora_check_consignacion": ("konsig_chk_sap",),
        },
    },
}


@dataclass(frozen=True)
class ProfileSpec:
    """Resolved concrete ERP profile specification for an OR block table."""

    profile: str
    table_kind: str
    alias_map: dict[str, tuple[str, ...]]
    required_cols: tuple[str, ...]
    structural_cols: tuple[str, ...] | None
    corporate_rut_cols: tuple[str, ...]


def normalize_column_key(name: str) -> str:
    """Normalize a column header key identically to valar.core.intake._norm_col_key."""
    decomposed = unicodedata.normalize("NFKD", name.strip())
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()
    return _COL_SEP_RE.sub("_", stripped)


def _merge_alias_map(
    base: Mapping[str, tuple[str, ...]],
    extensions: Mapping[str, tuple[str, ...]],
) -> dict[str, tuple[str, ...]]:
    merged: dict[str, tuple[str, ...]] = {}
    for canonical, aliases in base.items():
        ext_aliases = extensions.get(canonical, ())
        merged[canonical] = tuple(dict.fromkeys([*aliases, *ext_aliases]))
    return merged


def _build_exclusive_signatures() -> dict[str, dict[str, frozenset[str]]]:
    """Compute exclusive normalized signature header sets per (table_kind, candidate_profile)."""
    by_table: dict[str, dict[str, frozenset[str]]] = {}
    for table_kind in OR_BLOCK_TABLE_KINDS:
        generic_keys = {
            normalize_column_key(item)
            for canon, aliases in _GENERIC_ALIAS_MAPS[table_kind].items()
            for item in (canon, *aliases)
        }
        raw_ext_sets: dict[str, set[str]] = {}
        for prof in _AUTO_CANDIDATE_PROFILES:
            ext_map = _ERP_EXTENSIONS[prof][table_kind]
            raw_ext_sets[prof] = {
                normalize_column_key(alias)
                for aliases in ext_map.values()
                for alias in aliases
                if normalize_column_key(alias) not in generic_keys
            }
        exclusive: dict[str, frozenset[str]] = {}
        for prof in _AUTO_CANDIDATE_PROFILES:
            other_keys: set[str] = set()
            for other_prof, other_set in raw_ext_sets.items():
                if other_prof != prof:
                    other_keys |= other_set
            exclusive[prof] = frozenset(raw_ext_sets[prof] - other_keys)
        by_table[table_kind] = exclusive
    return by_table


_EXCLUSIVE_SIGNATURES: dict[str, dict[str, frozenset[str]]] = _build_exclusive_signatures()


def _validate_table_kind(table_kind: str) -> None:
    if table_kind not in _OR_BLOCK_TABLE_KIND_SET:
        raise ValueError("Unsupported OR block table_kind")


def _validate_requested_profile(profile: str) -> None:
    if profile not in _SUPPORTED_PROFILE_SET:
        raise ValueError("Unsupported erp_profile")


def resolve_erp_profile(
    headers: Sequence[str],
    table_kind: str,
    requested_profile: str = "auto",
) -> str:
    """Resolve concrete ERP profile ('generic'|'medisyn'|'trakcare'|'sap') from headers."""
    _validate_table_kind(table_kind)
    _validate_requested_profile(requested_profile)
    if requested_profile != "auto":
        return requested_profile

    header_keys = {normalize_column_key(h) for h in headers if h and h.strip()}
    if not header_keys:
        return "generic"

    sigs = _EXCLUSIVE_SIGNATURES[table_kind]
    scores = {prof: len(header_keys & sigs[prof]) for prof in _AUTO_CANDIDATE_PROFILES}
    max_score = max(scores.values())
    if max_score < 1:
        return "generic"

    winners = [prof for prof, score in scores.items() if score == max_score]
    if len(winners) != 1:
        return "generic"
    return winners[0]


def get_profile_spec(table_kind: str, profile: str) -> ProfileSpec:
    """Return concrete ProfileSpec with strict No-PHI / No-RUT settings."""
    _validate_table_kind(table_kind)
    if profile not in _CONCRETE_ERP_PROFILES:
        raise ValueError("profile must be a resolved concrete ERP profile")

    base_map = _GENERIC_ALIAS_MAPS[table_kind]
    if profile == "generic":
        alias_map = dict(base_map)
    else:
        alias_map = _merge_alias_map(base_map, _ERP_EXTENSIONS[profile][table_kind])

    return ProfileSpec(
        profile=profile,
        table_kind=table_kind,
        alias_map=alias_map,
        required_cols=_REQUIRED_COLS_BY_TABLE[table_kind],
        structural_cols=None,
        corporate_rut_cols=(),
    )


def resolve_file_profile(
    path: Path,
    table_kind: str,
    requested_profile: str = "auto",
    *,
    sheet_name: str | None = None,
) -> tuple[str, list[str], ProfileSpec]:
    """Scan optional sheet_name, read validated headers, and resolve concrete ProfileSpec."""
    _validate_table_kind(table_kind)
    _validate_requested_profile(requested_profile)
    if sheet_name is not None:
        assert_no_phi_or_samd([sheet_name], as_keys=True)
    file_format, headers = read_table_headers_safe(Path(path), sheet_name=sheet_name)
    resolved = resolve_erp_profile(headers, table_kind, requested_profile)
    spec = get_profile_spec(table_kind, resolved)
    return file_format, headers, spec


__all__ = [
    "OR_BLOCK_TABLE_KINDS",
    "ProfileSpec",
    "SUPPORTED_ERP_PROFILES",
    "get_profile_spec",
    "normalize_column_key",
    "resolve_erp_profile",
    "resolve_file_profile",
]
