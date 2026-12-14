"""Pure DTO serializers and normalization helpers for A2Human Org."""

from __future__ import annotations

from typing import Any

from a2human.backend.persistence.models import OrgMemoryRow, OrgRunRow, OrgSubtaskRow


def normalize_score(raw: Any) -> int:
    """Convert scores to the five-point scale used by the task market.

    Args:
        raw: Numeric score or text. Values above five use the hundred-point scale.

    Returns:
        An integer from one to five, defaulting to four on conversion failure.
    """
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 4
    if val > 5:
        val = val / 20.0
    return max(1, min(5, int(round(val))))


def compact_memory_hits(memory_hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Prepare bounded memory references for run storage.

    Args:
        memory_hits: Ranked records with IDs, similarity, scope and optional content.

    Returns:
        References with content snippets limited to 240 characters.
    """
    return [
        {
            "id": m["id"],
            "similarity": m["similarity"],
            "scope": m["scope"],
            "snippet": str(m.get("content", ""))[:240],
        }
        for m in memory_hits
    ]


def memory_row_to_dict(row: OrgMemoryRow) -> dict[str, Any]:
    """Serialize an organization memory for retrieval and display.

    Args:
        row: Stored memory row.

    Returns:
        A mapping with content, provenance, embedding and validity information.
    """
    return {
        "id": row.id,
        "orgId": row.org_id,
        "memoryType": row.memory_type,
        "scope": row.scope,
        "content": row.content,
        "embedding": row.embedding,
        "provenance": row.provenance,
        "importance": row.importance,
        "accessCount": row.access_count,
        "validUntil": row.valid_until.isoformat() if row.valid_until else None,
        "createdAt": row.created_at.isoformat(),
    }


def subtask_row_to_dict(row: OrgSubtaskRow) -> dict[str, Any]:
    """Serialize one workflow stage.

    Args:
        row: Subtask row with routing and deadline information.

    Returns:
        A mapping with assignment, dependency and retry details.
    """
    return {
        "id": row.id,
        "runId": row.run_id,
        "taskId": row.task_id,
        "assignedNodeId": row.assigned_node_id,
        "nodeType": row.node_type,
        "skill": row.skill,
        "brief": row.brief,
        "stageIndex": row.stage_index,
        "dependsOn": row.depends_on or [],
        "status": row.status,
        "idempotencyKey": row.idempotency_key,
        "slaDeadline": row.sla_deadline.isoformat() if row.sla_deadline else None,
        "rerouteCount": row.reroute_count,
    }


def run_row_to_dict(row: OrgRunRow, subtasks: list[OrgSubtaskRow] | None = None) -> dict[str, Any]:
    """Serialize a run with optional stage details.

    Args:
        row: Stored organization run.
        subtasks: Rows to include, or None to omit the subtasks field.

    Returns:
        The run representation used by the API and worker.
    """
    data: dict[str, Any] = {
        "id": row.id,
        "orgId": row.org_id,
        "goal": row.goal,
        "callerId": row.caller_id,
        "status": row.status,
        "dagPlan": row.dag_plan,
        "memoryHits": row.memory_hits or [],
        "finalOutput": row.final_output,
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
    }
    if subtasks is not None:
        data["subtasks"] = [subtask_row_to_dict(st) for st in subtasks]
    return data
