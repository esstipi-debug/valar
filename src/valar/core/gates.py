"""Core Function 5: Cryptographic input sealing and binary validation kill-gates."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .envelope import canonical_sha256
from .guards import assert_no_floats, assert_no_phi_or_samd
from .intake import parse_bool_flag, read_csv_safe


def seal_inputs(paths: Iterable[Path]) -> dict[str, Any]:
    """Create a pre-commitment SHA-256 manifest of all input files before processing."""
    entries: list[dict[str, Any]] = []
    for p in sorted({Path(x) for x in paths}, key=lambda x: x.name):
        h = hashlib.sha256()
        with p.open("rb") as fh:
            while chunk := fh.read(65536):
                h.update(chunk)
        entries.append({"file": p.name, "bytes": p.stat().st_size, "sha256": h.hexdigest()})
    seal: dict[str, Any] = {
        "schema": "valar-input-seal/1",
        "sealed_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "inputs": entries,
    }
    assert_no_floats(seal)
    assert_no_phi_or_samd(seal)
    seal["canonical_sha256"] = canonical_sha256(seal)
    return seal


def _parse_gate_flag(raw: str | None) -> bool:
    val = (raw or "").strip()
    if not val:
        return False
    return parse_bool_flag(val)


def score_validation_gate(
    tracker_csv: Path,
    *,
    as_of: str | None = None,
    cutoff_date: str = "2026-12-14",
) -> dict[str, Any]:
    """Score the binary external operator gate (ADVANCE_STAGE_2 / FREEZE_SCOPE / HOLD_PENDIENTE)."""
    _, _, rows = read_csv_safe(tracker_csv)

    as_of_dt = date.fromisoformat(as_of.strip()) if as_of is not None else date.today()
    cutoff_dt = date.fromisoformat(cutoff_date.strip())

    contacted = 0
    passive_confirmed = 0
    csv_received = 0
    verdicts_received = 0
    qualified_passes = 0

    for r in rows:
        estado = (r.get("estado_envio") or "").strip().upper()
        if estado and estado != "PENDIENTE":
            contacted += 1
        ex = _parse_gate_flag(r.get("exhaust_pasivo_confirmado"))
        csv_ok = _parse_gate_flag(r.get("csv_anon_recibido"))
        ver_ok = _parse_gate_flag(r.get("veredicto_hostil_recibido"))
        if ex:
            passive_confirmed += 1
        if csv_ok:
            csv_received += 1
        if ver_ok:
            verdicts_received += 1
        if ex and (csv_ok or ver_ok):
            qualified_passes += 1

    if qualified_passes >= 1:
        decision = "ADVANCE_STAGE_2"
    elif as_of_dt > cutoff_dt:
        decision = "FREEZE_SCOPE"
    else:
        decision = "HOLD_PENDIENTE"

    res: dict[str, Any] = {
        "schema": "valar-gate-score/1",
        "tracker_csv": Path(tracker_csv).name,
        "as_of_date": as_of_dt.isoformat(),
        "cutoff_date": cutoff_dt.isoformat(),
        "targets_total": len(rows),
        "contacted": contacted,
        "passive_exhaust_confirmed": passive_confirmed,
        "csv_received": csv_received,
        "verdicts_received": verdicts_received,
        "qualified_passes": qualified_passes,
        "decision": decision,
    }
    assert_no_floats(res)
    assert_no_phi_or_samd(res)
    return res
