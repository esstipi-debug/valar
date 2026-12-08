"""Core Function 3a: Canonical event-envelope/1 hash-chained immutable ledger."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .guards import assert_no_floats, assert_no_phi_or_samd

CONTRACT = "event-envelope/1"
GENESIS = "GENESIS"


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize canonically after enforcing zero floats and zero PHI/SaMD."""
    assert_no_floats(obj)
    assert_no_phi_or_samd(obj)
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def canonical_sha256(obj: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(obj)).hexdigest()


def _envelope_hash(envelope: Mapping[str, Any]) -> str:
    return canonical_sha256({k: v for k, v in envelope.items() if k != "hash"})


def seal_event(
    event: Mapping[str, Any],
    prev: Mapping[str, Any] | None = None,
    *,
    org_id: str | None = None,
) -> dict[str, Any]:
    """Append an event onto the hash chain under contract event-envelope/1."""
    sobre: dict[str, Any] = {**event, "contract": CONTRACT}
    if org_id is not None:
        sobre["org_id"] = org_id
    if prev is None:
        sobre["seq"] = 1
        sobre["prev_hash"] = GENESIS
    else:
        prev_seq = prev["seq"]
        if isinstance(prev_seq, bool) or not isinstance(prev_seq, int):
            raise ValueError("Previous envelope seq must be an integer")
        sobre["seq"] = prev_seq + 1
        sobre["prev_hash"] = str(prev["hash"])
    if "payload" in sobre:
        sobre["payload_sha256"] = canonical_sha256(sobre["payload"])
    sobre["hash"] = _envelope_hash(sobre)
    return sobre


def verify_chain(envelopes: Sequence[Mapping[str, Any]]) -> list[str]:
    """Verify sequence continuity, prev_hash linking, payload_sha256, and envelope hashes."""
    if not envelopes:
        return ["Empty event chain"]

    errors: list[str] = []
    for idx, sobre in enumerate(envelopes, start=1):
        assert_no_floats(sobre, f"envelope[{idx}]")
        assert_no_phi_or_samd(sobre)
        expected_prev = GENESIS if idx == 1 else envelopes[idx - 2].get("hash")
        if sobre.get("contract") != CONTRACT:
            errors.append(f"envelope {idx}: unsupported contract")
        seq_val = sobre.get("seq")
        if isinstance(seq_val, bool) or not isinstance(seq_val, int) or seq_val != idx:
            errors.append(f"envelope {idx}: expected int seq {idx}, got {type(seq_val).__name__}")
        if sobre.get("prev_hash") != expected_prev:
            errors.append(f"envelope {idx}: prev_hash mismatch")
        if "payload" in sobre and sobre.get("payload_sha256") != canonical_sha256(sobre["payload"]):
            errors.append(f"envelope {idx}: payload_sha256 mismatch")
        if sobre.get("hash") != _envelope_hash(sobre):
            errors.append(f"envelope {idx}: hash mismatch")
    return errors


def write_jsonl(path: Path, envelopes: Iterable[Mapping[str, Any]]) -> None:
    lines = [canonical_json_bytes(sobre).decode("utf-8") + "\n" for sobre in envelopes]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(lines), encoding="utf-8", newline="\n")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    raw_lines = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return [json.loads(ln) for ln in raw_lines]
