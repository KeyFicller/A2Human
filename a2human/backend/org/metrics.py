"""Zero-dependency Prometheus / OpenMetrics text exposition for A2Human Org."""

from __future__ import annotations

from typing import Any


def render_prometheus_metrics(stats: dict[str, Any]) -> str:
    """Format organization statistics for Prometheus scraping.

    Args:
        stats: Run, memory, filtering and node counts from the backend.

    Returns:
        A text exposition in Prometheus format 0.0.4.
    """
    lines = [
        "# HELP a2human_org_runs_total Total Org Manager runs by status.",
        "# TYPE a2human_org_runs_total gauge",
    ]
    for status, count in sorted((stats.get("runsByStatus") or {}).items()):
        lines.append(f'a2human_org_runs_total{{status="{status}"}} {int(count)}')

    lines.extend([
        "# HELP a2human_org_active_memories Number of active (non-expired) organizational memories.",
        "# TYPE a2human_org_active_memories gauge",
        f'a2human_org_active_memories {int(stats.get("activeMemories", 0))}',
        "# HELP a2human_org_memory_containment_total Total runs answered directly from org memory.",
        "# TYPE a2human_org_memory_containment_total counter",
        f'a2human_org_memory_containment_total {int(stats.get("memoryContainedTotal", 0))}',
        "# HELP a2human_org_reroutes_total Total SLA timeout reroutes across org runs.",
        "# TYPE a2human_org_reroutes_total counter",
        f'a2human_org_reroutes_total {int(stats.get("reroutesTotal", 0))}',
        "# HELP a2human_org_injection_blocked_total Total runs where indirect prompt injection was quarantined.",
        "# TYPE a2human_org_injection_blocked_total counter",
        f'a2human_org_injection_blocked_total {int(stats.get("injectionsBlockedTotal", 0))}',
        "# HELP a2human_org_pii_redacted_total Total PII entities redacted across untrusted artifacts.",
        "# TYPE a2human_org_pii_redacted_total counter",
        f'a2human_org_pii_redacted_total {int(stats.get("piiRedactedTotal", 0))}',
        "# HELP a2human_org_active_nodes Currently on-duty BS human and CS Personal Agent nodes.",
        "# TYPE a2human_org_active_nodes gauge",
    ])
    for node_type, count in sorted((stats.get("activeNodes") or {}).items()):
        lines.append(f'a2human_org_active_nodes{{node_type="{node_type}"}} {int(count)}')
    return "\n".join(lines) + "\n"
