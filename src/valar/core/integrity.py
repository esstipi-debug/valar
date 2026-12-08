"""Core Function 3b: Domain-neutral silent-node and baseline-drop anomaly detectors."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any

from .intake import quantize_2


def detect_stale_nodes(
    expected_ids: Iterable[str],
    observed_ids_by_period: Mapping[str, set[str]],
    *,
    labels: Mapping[str, str] | None = None,
    context_meta: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Flag expected active nodes that fail to emit in any observed period."""
    expected_sorted = sorted(set(expected_ids))
    meta = dict(context_meta or {})
    alerts: list[dict[str, Any]] = []
    for period in sorted(observed_ids_by_period):
        seen = observed_ids_by_period[period]
        for node_id in expected_sorted:
            if node_id not in seen:
                alerts.append(
                    {
                        **meta,
                        "period": period,
                        "node_id": node_id,
                        "node_label": (labels or {}).get(node_id, node_id),
                        "alert": "STALE_NODE",
                    }
                )
    return alerts


def detect_capacity_drop_anomalies(
    series_by_node: Mapping[str, Sequence[tuple[str, Decimal]]],
    *,
    drop_threshold: Decimal = Decimal("0.15"),
    min_baseline: Decimal = Decimal("4"),
    labels: Mapping[str, str] | None = None,
    context_meta: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Flag abrupt >= drop_threshold contractions in a node's reported baseline capacity."""
    meta = dict(context_meta or {})
    alerts: list[dict[str, Any]] = []
    for node_id in sorted(series_by_node):
        points = sorted(series_by_node[node_id], key=lambda item: item[0])
        for (prev_period, prev_val), (curr_period, curr_val) in zip(points, points[1:]):
            if prev_val < min_baseline or prev_val <= Decimal("0"):
                continue
            drop_ratio = (prev_val - curr_val) / prev_val
            if drop_ratio >= drop_threshold:
                alerts.append(
                    {
                        **meta,
                        "period": curr_period,
                        "prev_period": prev_period,
                        "node_id": node_id,
                        "node_label": (labels or {}).get(node_id, node_id),
                        "prev_baseline": quantize_2(prev_val),
                        "curr_baseline": quantize_2(curr_val),
                        "drop_pct": quantize_2(drop_ratio * Decimal("100")),
                        "alert": "ANOMALY_DROP",
                    }
                )
    return alerts
