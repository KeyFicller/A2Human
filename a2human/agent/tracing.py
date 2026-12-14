"""Zero-dependency OpenTelemetry-compatible Span tracing for A2Human Org runs."""

from __future__ import annotations

import time
import uuid
from typing import Any


def now_ms() -> int:
    """Return the wall-clock time in milliseconds since the Unix epoch."""
    return int(time.time() * 1000)


def make_span(
    trace_id: str,
    name: str,
    start_ms: int,
    end_ms: int | None = None,
    attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Record one timed operation in a run.

    Args:
        trace_id: Run identifier shared by related spans.
        name: Operation name used for phase totals.
        start_ms: Start time in Unix milliseconds.
        end_ms: Finish time in Unix milliseconds, defaulting to the current time.
        attributes: Optional operation metadata.

    Returns:
        A span with a generated ID and a duration clamped to zero or above.
    """
    finish = end_ms if end_ms is not None else now_ms()
    return {
        "traceId": trace_id,
        "spanId": uuid.uuid4().hex[:16],
        "name": name,
        "startTimeMs": start_ms,
        "endTimeMs": finish,
        "durationMs": max(0, finish - start_ms),
        "attributes": attributes or {},
    }


def build_trace_report(run_dict: dict[str, Any]) -> dict[str, Any]:
    """Summarize the spans stored on a run.

    Args:
        run_dict: Serialized run with optional spans and metrics in dagPlan.

    Returns:
        The original spans and summed durations by phase. Overlapping spans contribute
        separately to the total.
    """
    dag_plan = run_dict.get("dagPlan") or {}
    spans: list[dict[str, Any]] = list(dag_plan.get("spans") or [])
    total_span_ms = sum(int(s.get("durationMs") or 0) for s in spans)
    by_phase: dict[str, int] = {}
    for s in spans:
        name = str(s.get("name") or "unknown")
        by_phase[name] = by_phase.get(name, 0) + int(s.get("durationMs") or 0)
    return {
        "schemaVersion": "a2human.trace.v1",
        "traceId": run_dict.get("id"),
        "orgId": run_dict.get("orgId", "default"),
        "status": run_dict.get("status"),
        "spanCount": len(spans),
        "totalTrackedSpanMs": total_span_ms,
        "phaseBreakdownMs": by_phase,
        "metrics": dag_plan.get("metrics") or {},
        "spans": spans,
    }
