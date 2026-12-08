"""Core Function 4: Read-only human-gated Safe-Staging drafts and chained human signoff."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .envelope import (
    canonical_json_bytes,
    canonical_sha256,
    read_jsonl,
    seal_event,
    verify_chain,
)
from .guards import assert_no_floats, assert_no_phi_or_samd

HUMAN_BOUNDARY_NOTICE = (
    "FRONTERA HUMANA / SAFE-STAGING: borrador determinista solo-lectura; "
    "prohibida toda escritura directa en ERP, HIS o portal externo sin firma humana."
)

VALID_SIGNOFF_DECISIONS: frozenset[str] = frozenset({"APPROVE", "REJECT", "DEFER"})
_TERMINAL_SIGNOFF_DECISIONS: frozenset[str] = frozenset({"APPROVE", "REJECT"})
_DEFAULT_SIGNOFF_STREAM = "valar-signoff/1"


def _require_utc_datetime(dt: datetime, label: str) -> datetime:
    if not isinstance(dt, datetime):
        raise ValueError(f"{label} must be a timezone-aware datetime")
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return dt.astimezone(timezone.utc)


def _format_utc(dt: datetime) -> str:
    utc_dt = dt.astimezone(timezone.utc)
    if utc_dt.microsecond:
        return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc(raw: Any, label: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{label} must be a valid ISO-8601 UTC timestamp")
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{label} must be a valid ISO-8601 UTC timestamp") from exc
    return _require_utc_datetime(parsed, label)


def build_safe_staging_draft(
    *,
    draft_type: str,
    scope: str,
    summary: str,
    action_payload: Mapping[str, Any],
    ttl_seconds: int = 900,
    org_id: str | None = None,
    draft_id: str | None = None,
    created_at_utc: datetime | None = None,
) -> dict[str, Any]:
    """Emit a deterministic read-only draft proposal requiring human approval."""
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be a positive integer")

    if created_at_utc is None:
        created_dt = datetime.now(timezone.utc).replace(microsecond=0)
    else:
        created_dt = _require_utc_datetime(created_at_utc, "created_at_utc").replace(microsecond=0)
    expires_dt = created_dt + timedelta(seconds=ttl_seconds)

    cleaned_draft_id: str | None = None
    if draft_id is not None:
        if isinstance(draft_id, str):
            assert_no_phi_or_samd({"draft_id": draft_id})
        if not isinstance(draft_id, str) or not draft_id.strip():
            raise ValueError("draft_id must be a non-empty string")
        cleaned_draft_id = draft_id.strip()

    draft: dict[str, Any] = {
        "schema": "valar-safe-staging-draft/1",
        "mode": "READ_ONLY_DRAFT_NO_AUTOWRITE",
        "requires_human_signoff": True,
        "ttl_seconds": ttl_seconds,
        "created_at_utc": _format_utc(created_dt),
        "expires_at_utc": _format_utc(expires_dt),
        "draft_type": draft_type,
        "scope": scope,
        "summary": summary,
        "action_payload": dict(action_payload),
        "human_boundary_notice": HUMAN_BOUNDARY_NOTICE,
    }
    if org_id is not None:
        draft["org_id"] = org_id

    assert_no_floats(draft)
    assert_no_phi_or_samd(draft)

    if cleaned_draft_id is None:
        draft["draft_id"] = f"DRF-{canonical_sha256(draft)[:12]}"
    else:
        draft["draft_id"] = cleaned_draft_id

    assert_no_phi_or_samd(draft)
    draft["canonical_sha256"] = canonical_sha256(draft)
    return draft


def _extract_sealed_staging(
    events: Sequence[Mapping[str, Any]],
) -> tuple[
    Mapping[str, Any],
    Mapping[str, Any],
    dict[str, dict[str, Any]],
    dict[str, list[tuple[datetime, str, Mapping[str, Any]]]],
]:
    chain_errors = verify_chain(events)
    if chain_errors:
        raise ValueError(f"Invalid event chain: {'; '.join(chain_errors)}")

    staging_envelopes = [ev for ev in events if ev.get("module") == "SAFE_STAGING"]
    if len(staging_envelopes) != 1:
        raise ValueError(
            f"Event chain must contain exactly 1 SAFE_STAGING envelope (found {len(staging_envelopes)})"
        )

    staging_envelope = staging_envelopes[0]
    staging_seq = staging_envelope["seq"]
    sealed_bundle = staging_envelope.get("payload")
    if not isinstance(sealed_bundle, Mapping):
        raise ValueError("SAFE_STAGING envelope payload must be a mapping")

    staging_org_id = staging_envelope.get("org_id")
    if staging_org_id is not None and (
        not isinstance(staging_org_id, str) or not staging_org_id.strip()
    ):
        raise ValueError("Invalid org_id type in event chain")

    if sealed_bundle.get("org_id") != staging_org_id:
        raise ValueError(
            "Inconsistent org_id across SAFE_STAGING envelope, bundle, draft, and chain tail"
        )

    if "canonical_sha256" in sealed_bundle:
        bundle_sha = sealed_bundle.get("canonical_sha256")
        recomputed_bundle_sha = canonical_sha256(
            {k: v for k, v in sealed_bundle.items() if k != "canonical_sha256"}
        )
        if not isinstance(bundle_sha, str) or bundle_sha != recomputed_bundle_sha:
            raise ValueError("SAFE_STAGING bundle canonical_sha256 mismatch")

    raw_drafts = sealed_bundle.get("drafts")
    if not isinstance(raw_drafts, Sequence) or isinstance(raw_drafts, (str, bytes)):
        raise ValueError("SAFE_STAGING bundle must contain a drafts sequence")

    drafts_by_id: dict[str, dict[str, Any]] = {}
    for draft in raw_drafts:
        if not isinstance(draft, Mapping):
            raise ValueError("Each Safe-Staging draft must be a mapping")
        if draft.get("org_id") != staging_org_id:
            raise ValueError(
                "Inconsistent org_id across SAFE_STAGING envelope, bundle, draft, and chain tail"
            )
        draft_hash = draft.get("canonical_sha256")
        if not isinstance(draft_hash, str) or not draft_hash.strip():
            raise ValueError("Safe-Staging draft missing canonical_sha256")
        recomputed_draft_hash = canonical_sha256(
            {k: v for k, v in draft.items() if k != "canonical_sha256"}
        )
        if draft_hash != recomputed_draft_hash:
            raise ValueError("Safe-Staging draft canonical_sha256 mismatch")

        raw_did = draft.get("draft_id")
        if raw_did is None:
            effective_id = f"DRF-{draft_hash[:12]}"
        else:
            if not isinstance(raw_did, str) or not raw_did.strip():
                raise ValueError("Invalid draft_id in SAFE_STAGING bundle")
            effective_id = raw_did.strip()

        if effective_id in drafts_by_id:
            raise ValueError("Duplicate draft_id in SAFE_STAGING bundle")

        created_dt = _parse_iso_utc(draft.get("created_at_utc"), "draft.created_at_utc")
        ttl_val = draft.get("ttl_seconds")
        if isinstance(ttl_val, bool) or not isinstance(ttl_val, int) or ttl_val <= 0:
            raise ValueError("Safe-Staging draft ttl_seconds must be a positive integer")

        raw_expires = draft.get("expires_at_utc")
        if raw_expires is not None:
            expires_dt = _parse_iso_utc(raw_expires, "draft.expires_at_utc")
            if expires_dt < created_dt:
                raise ValueError("Draft expires_at_utc precedes created_at_utc")
        else:
            expires_dt = created_dt + timedelta(seconds=ttl_val)

        drafts_by_id[effective_id] = {
            "draft": draft,
            "draft_id": effective_id,
            "draft_sha256": draft_hash,
            "created_dt": created_dt,
            "expires_dt": expires_dt,
        }

    signoff_history: dict[str, list[tuple[datetime, str, Mapping[str, Any]]]] = {}
    for ev in events:
        if ev.get("module") != "HUMAN_SIGNOFF":
            continue
        if ev["seq"] <= staging_seq:
            raise ValueError("HUMAN_SIGNOFF envelope precedes SAFE_STAGING envelope")
        sp = ev.get("payload")
        if not isinstance(sp, Mapping):
            raise ValueError("HUMAN_SIGNOFF envelope payload must be a mapping")
        if ev.get("org_id") != staging_org_id or sp.get("org_id") != staging_org_id:
            raise ValueError("Inconsistent org_id in HUMAN_SIGNOFF envelope")
        sp_did = sp.get("draft_id")
        if not isinstance(sp_did, str) or sp_did not in drafts_by_id:
            raise ValueError("HUMAN_SIGNOFF references unknown draft_id")
        draft_info = drafts_by_id[sp_did]
        sp_draft_sha = sp.get("draft_canonical_sha256")
        if not isinstance(sp_draft_sha, str) or sp_draft_sha != draft_info["draft_sha256"]:
            raise ValueError("HUMAN_SIGNOFF draft_canonical_sha256 mismatch")
        sp_dec = sp.get("decision")
        if not isinstance(sp_dec, str) or sp_dec not in VALID_SIGNOFF_DECISIONS:
            raise ValueError("Invalid decision in existing HUMAN_SIGNOFF envelope")
        sp_actor = sp.get("actor_id")
        sp_reason = sp.get("reason")
        if (
            not isinstance(sp_actor, str)
            or not sp_actor.strip()
            or not isinstance(sp_reason, str)
            or not sp_reason.strip()
        ):
            raise ValueError("HUMAN_SIGNOFF actor_id and reason must be non-empty strings")
        sp_dt = _parse_iso_utc(sp.get("decided_at_utc"), "signoff.decided_at_utc")
        expected_expired = sp_dt > draft_info["expires_dt"]
        if (
            "expired_at_decision" not in sp
            or not isinstance(sp["expired_at_decision"], bool)
            or sp["expired_at_decision"] != expected_expired
        ):
            raise ValueError("HUMAN_SIGNOFF expired_at_decision mismatch")
        prior = signoff_history.get(sp_did, [])
        if any(prev_dec in _TERMINAL_SIGNOFF_DECISIONS for _, prev_dec, _ in prior):
            raise ValueError("HUMAN_SIGNOFF event follows terminal signoff decision")
        if sp_dec == "APPROVE" and expected_expired:
            raise ValueError("HUMAN_SIGNOFF APPROVE exceeds draft TTL")
        if sp_dt < draft_info["created_dt"]:
            raise ValueError("HUMAN_SIGNOFF decided_at_utc precedes draft creation")
        if prior and sp_dt < prior[-1][0]:
            raise ValueError("HUMAN_SIGNOFF decided_at_utc precedes prior signoff event")
        signoff_history.setdefault(sp_did, []).append((sp_dt, sp_dec, ev))

    if events[-1].get("org_id") != staging_org_id:
        raise ValueError(
            "Inconsistent org_id across SAFE_STAGING envelope, bundle, draft, and chain tail"
        )

    return staging_envelope, sealed_bundle, drafts_by_id, signoff_history


def _verify_drafts_json_against_bundle(
    drafts_json: Path,
    sealed_bundle: Mapping[str, Any],
) -> None:
    raw_text = Path(drafts_json).read_text(encoding="utf-8")
    disk_bundle = json.loads(raw_text)
    if not isinstance(disk_bundle, Mapping):
        raise ValueError("drafts_json must contain a JSON object")

    assert_no_floats(disk_bundle)
    assert_no_phi_or_samd(disk_bundle)

    recomputed = canonical_sha256(
        {k: v for k, v in disk_bundle.items() if k != "canonical_sha256"}
    )
    disk_sha = disk_bundle.get("canonical_sha256")
    sealed_sha = sealed_bundle.get("canonical_sha256")
    if (
        not isinstance(disk_sha, str)
        or not isinstance(sealed_sha, str)
        or not (recomputed == disk_sha == sealed_sha)
        or canonical_sha256(disk_bundle) != canonical_sha256(sealed_bundle)
    ):
        raise ValueError(
            "drafts_json cryptographic integrity mismatch against sealed SAFE_STAGING bundle"
        )


def _atomic_write_jsonl(path: Path, envelopes: Sequence[Mapping[str, Any]]) -> None:
    serialized = "".join(
        canonical_json_bytes(sobre).decode("utf-8") + "\n" for sobre in envelopes
    )
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.stem}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_fh:
            tmp_path = Path(tmp_fh.name)
            tmp_fh.write(serialized)
            tmp_fh.flush()
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def record_draft_signoff(
    events_jsonl: Path,
    *,
    draft_id: str,
    decision: str,
    actor_id: str,
    reason: str,
    as_of_utc: datetime | None = None,
    drafts_json: Path | None = None,
) -> dict[str, Any]:
    """Validate and append a hash-chained HUMAN_SIGNOFF envelope atomically."""
    assert_no_phi_or_samd({"draft_id": draft_id, "actor_id": actor_id, "reason": reason})

    if not isinstance(draft_id, str) or not draft_id.strip():
        raise ValueError("draft_id must be a non-empty string")
    if not isinstance(decision, str) or decision not in VALID_SIGNOFF_DECISIONS:
        raise ValueError("Invalid signoff decision: expected APPROVE, REJECT, or DEFER")
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor_id must be a non-empty string")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("reason must be a non-empty string")

    draft_id_clean = draft_id.strip()
    actor_id_clean = actor_id.strip()
    reason_clean = reason.strip()

    if as_of_utc is None:
        decided_dt = datetime.now(timezone.utc)
    else:
        decided_dt = _require_utc_datetime(as_of_utc, "as_of_utc")

    events_path = Path(events_jsonl)
    existing = read_jsonl(events_path)
    staging_envelope, sealed_bundle, drafts_by_id, signoff_history = _extract_sealed_staging(
        existing
    )

    if drafts_json is not None:
        _verify_drafts_json_against_bundle(Path(drafts_json), sealed_bundle)

    target_info = drafts_by_id.get(draft_id_clean)
    if target_info is None:
        raise ValueError("Requested draft_id not found in SAFE_STAGING bundle")

    target_draft: Mapping[str, Any] = target_info["draft"]
    target_draft_sha: str = target_info["draft_sha256"]
    created_dt: datetime = target_info["created_dt"]
    expires_dt: datetime = target_info["expires_dt"]

    if decided_dt < created_dt:
        raise ValueError("Decision timestamp precedes draft creation")

    prior_events = signoff_history.get(draft_id_clean, [])
    if any(prev_dec in _TERMINAL_SIGNOFF_DECISIONS for _, prev_dec, _ in prior_events):
        raise ValueError("Draft already finalized with terminal decision")
    if prior_events:
        last_signoff_dt = max(prev_dt for prev_dt, _, _ in prior_events)
        if decided_dt < last_signoff_dt:
            raise ValueError("Decision timestamp precedes prior signoff event")

    expired_at_decision = decided_dt > expires_dt
    if expired_at_decision and decision == "APPROVE":
        raise ValueError("Draft TTL expired: APPROVE blocked")

    staging_org_id = staging_envelope.get("org_id")
    if staging_org_id is not None and (
        not isinstance(staging_org_id, str) or not staging_org_id.strip()
    ):
        raise ValueError("Invalid org_id type in event chain")
    chain_org_id: str | None = staging_org_id

    raw_stream = existing[-1].get("stream")
    stream = (
        raw_stream.strip()
        if isinstance(raw_stream, str) and raw_stream.strip()
        else _DEFAULT_SIGNOFF_STREAM
    )

    decided_at_str = _format_utc(decided_dt)
    signoff_payload: dict[str, Any] = {
        "schema": "valar-human-signoff/1",
        "mode": "READ_ONLY_HUMAN_SIGNOFF_NO_AUTOWRITE",
        "draft_id": draft_id_clean,
        "draft_canonical_sha256": target_draft_sha,
        "draft_type": str(target_draft.get("draft_type", "")),
        "decision": decision,
        "actor_id": actor_id_clean,
        "reason": reason_clean,
        "decided_at_utc": decided_at_str,
        "draft_created_at_utc": _format_utc(created_dt),
        "draft_expires_at_utc": _format_utc(expires_dt),
        "expired_at_decision": expired_at_decision,
    }
    if chain_org_id is not None:
        signoff_payload["org_id"] = chain_org_id

    new_envelope = seal_event(
        {
            "kind": "decision",
            "stream": stream,
            "module": "HUMAN_SIGNOFF",
            "payload": signoff_payload,
        },
        prev=existing[-1],
        org_id=chain_org_id,
    )

    updated = [*existing, new_envelope]
    updated_errors = verify_chain(updated)
    if updated_errors:
        raise RuntimeError(f"Updated signoff event chain invalid: {updated_errors}")

    _atomic_write_jsonl(events_path, updated)

    receipt: dict[str, Any] = {
        "schema": "valar-human-signoff-receipt/1",
        "events_jsonl": events_path.name,
        "draft_id": draft_id_clean,
        "draft_canonical_sha256": target_draft_sha,
        "decision": decision,
        "actor_id": actor_id_clean,
        "decided_at_utc": decided_at_str,
        "expired_at_decision": expired_at_decision,
        "envelope_seq": new_envelope["seq"],
        "envelope_hash": new_envelope["hash"],
        "events_count": len(updated),
        "chain_valid": True,
    }
    if chain_org_id is not None:
        receipt["org_id"] = chain_org_id
    return receipt


def summarize_draft_signoffs(
    events_jsonl: Path,
    *,
    as_of_utc: datetime | None = None,
) -> dict[str, Any]:
    """Summarize signoff lifecycle status for every draft sealed in an event chain."""
    if as_of_utc is None:
        ref_dt = datetime.now(timezone.utc)
    else:
        ref_dt = _require_utc_datetime(as_of_utc, "as_of_utc")

    events_path = Path(events_jsonl)
    existing = read_jsonl(events_path)
    staging_envelope, _, drafts_by_id, signoff_history = _extract_sealed_staging(existing)

    status_counts: dict[str, int] = {
        "PENDING": 0,
        "EXPIRED_PENDING": 0,
        "DEFERRED": 0,
        "APPROVED": 0,
        "REJECTED": 0,
    }
    draft_summaries: list[dict[str, Any]] = []

    for did, info in drafts_by_id.items():
        history = signoff_history.get(did, [])
        is_expired = ref_dt > info["expires_dt"]
        if not history:
            status = "EXPIRED_PENDING" if is_expired else "PENDING"
            last_decision: str | None = None
            last_decided_at: str | None = None
            last_actor_id: str | None = None
        else:
            last_dt, last_dec, last_env = history[-1]
            if last_dec == "APPROVE":
                status = "APPROVED"
            elif last_dec == "REJECT":
                status = "REJECTED"
            else:
                status = "DEFERRED"
            last_decision = last_dec
            last_decided_at = _format_utc(last_dt)
            last_actor_id = str(last_env["payload"]["actor_id"]).strip()

        status_counts[status] += 1
        draft_summaries.append(
            {
                "draft_id": did,
                "draft_type": str(info["draft"].get("draft_type", "")),
                "draft_canonical_sha256": info["draft_sha256"],
                "created_at_utc": _format_utc(info["created_dt"]),
                "expires_at_utc": _format_utc(info["expires_dt"]),
                "status": status,
                "expired": is_expired,
                "signoff_count": len(history),
                "last_decision": last_decision,
                "last_decided_at_utc": last_decided_at,
                "last_actor_id": last_actor_id,
            }
        )

    summary: dict[str, Any] = {
        "schema": "valar-human-signoff-summary/1",
        "events_jsonl": events_path.name,
        "as_of_utc": _format_utc(ref_dt),
        "total_drafts": len(drafts_by_id),
        "status_counts": status_counts,
        "drafts": draft_summaries,
        "events_count": len(existing),
        "chain_valid": True,
    }
    if staging_envelope.get("org_id") is not None:
        summary["org_id"] = staging_envelope["org_id"]
    return summary
