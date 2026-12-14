"""Backend implementations of the Agent workflow ports.

Only plain snapshots cross graph checkpoints. ORM instances and sessions stay here.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from sqlmodel import select

from a2human.agent.graph import OrgReconcileState, OrgStartState
from a2human.agent.memory import embed_text_async, should_distill_memory
from a2human.agent.tracing import make_span, now_ms
from a2human.backend.domain.rules import DomainError
from a2human.backend.org.access import emit_audit_event
from a2human.backend.org.audit import dispatch_webhook
from a2human.backend.org.market_bridge import (
    apply_subtask_scores,
    fanout_initial_stages,
    spawn_conflict_arbitration,
    sync_reroute_and_unlock,
)
from a2human.backend.org.memory_store import (
    load_active_memories,
    persist_distilled_memories,
)
from a2human.backend.org.memory_store import (
    reinforce_memory_hits as reinforce_memory_hits,
)
from a2human.backend.org.repo import fetch_on_duty_nodes
from a2human.backend.org.serializers import (
    compact_memory_hits,
    normalize_score,
    run_row_to_dict,
)
from a2human.backend.persistence.bus import (
    notify,
    publish_agent_event,
    publish_org_run_event,
)
from a2human.backend.persistence.db import session_maker
from a2human.backend.persistence.models import OrgRunRow, OrgSubtaskRow
from a2human.backend.persistence.store import update_store


async def _emit_run_push(run_id: str, webhook_url: str | None, event_type: str, payload: dict[str, Any]) -> None:
    try:
        await publish_org_run_event(run_id, event_type, payload)
    except Exception:
        pass
    if webhook_url:
        await dispatch_webhook(webhook_url, event_type, payload)


async def load_context(org_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Load the inputs needed to plan a run.

    Args:
        org_id: Organization whose active memories to retrieve.

    Returns:
        Active memories and the current on-duty roster, in that order.
    """
    async with session_maker()() as session:
        memories = await load_active_memories(session, org_id=org_id)
        nodes = await fetch_on_duty_nodes(session)
    return memories, nodes


async def finalize_containment(state: OrgStartState) -> dict[str, Any]:
    """Complete a run directly from a matching memory.

    Args:
        state: Start state containing a direct answer and its provenance.

    Returns:
        A result update with the completed run and no subtasks.
    """
    run_id = state["run_id"]
    org_id = state["org_id"]
    goal = state["goal"]
    plan = dict(state["plan"])
    now = state["now"]
    plan["metrics"] = {
        "memoryContained": True,
        "durationMs": 0,
        "totalReroutes": 0,
        "conflictDetected": False,
        "tokenBudget": state["budget_dict"],
    }
    run_row = OrgRunRow(
        id=run_id,
        org_id=org_id,
        goal=goal,
        caller_id=state["caller_id"],
        status="completed",
        dag_plan=plan,
        memory_hits=compact_memory_hits(state["memory_hits"]),
        final_output=plan["directAnswer"],
        created_at=now,
        updated_at=now,
    )
    async with session_maker()() as session:
        session.add(run_row)
        await session.commit()
    emit_audit_event("org.run.memory_contained", orgId=org_id, runId=run_id, callerId=state["caller_id"])
    await _emit_run_push(
        run_id,
        state.get("webhook_url"),
        "run.completed",
        {"runId": run_id, "orgId": org_id, "status": "completed", "goal": goal, "memoryContained": True, "finalOutput": plan["directAnswer"]},
    )
    return {"result": run_row_to_dict(run_row, subtasks=[])}


async def fanout_dispatch(state: OrgStartState) -> dict[str, Any]:
    """Dispatch ready steps and retain dependent steps for later.

    Args:
        state: Start state containing a verified plan and timing information.

    Returns:
        A result update with the run and its initial subtask assignments.
    """
    run_id = state["run_id"]
    org_id = state["org_id"]
    goal = state["goal"]
    plan = state["plan"]
    now = state["now"]

    stage_entries, cs_pushes = await update_store(lambda store: fanout_initial_stages(store, run_id, plan["subtasks"]))
    run_row = OrgRunRow(
        id=run_id,
        org_id=org_id,
        goal=goal,
        caller_id=state["caller_id"],
        status="dispatching" if stage_entries else "dead_letter",
        dag_plan=plan,
        memory_hits=compact_memory_hits(state["memory_hits"]),
        final_output=None if stage_entries else "[DEAD_LETTER] No on-duty nodes available for requested skills.",
        created_at=now,
        updated_at=now,
    )
    subtask_rows = [
        OrgSubtaskRow(
            id=item["subtaskId"],
            run_id=run_id,
            task_id=item["taskId"],
            assigned_node_id=item["assignedNodeId"],
            node_type=item["nodeType"],
            skill=item["skill"],
            brief=item["brief"],
            stage_index=item["stageIndex"],
            depends_on=item["dependsOn"],
            status=item["status"],
            idempotency_key=item["idempotencyKey"],
            sla_deadline=(now + timedelta(seconds=item["slaSeconds"])) if item["status"] == "working" else None,
            reroute_count=0,
            created_at=now,
            updated_at=now,
        )
        for item in stage_entries
    ]
    async with session_maker()() as session:
        session.add(run_row)
        for row in subtask_rows:
            session.add(row)
        await session.commit()

    for node_id, payload in cs_pushes:
        await publish_agent_event(node_id, payload)
    active_task_ids = [item["taskId"] for item in stage_entries if item["taskId"]]
    if active_task_ids:
        await notify(active_task_ids, True)

    emit_audit_event("org.run.started" if stage_entries else "org.run.dead_letter", orgId=org_id, runId=run_id, subtasks=len(stage_entries))
    await _emit_run_push(
        run_id,
        state.get("webhook_url"),
        "run.started" if stage_entries else "run.dead_letter",
        {"runId": run_id, "orgId": org_id, "status": run_row.status, "goal": goal, "subtasks": len(stage_entries)},
    )
    return {"result": run_row_to_dict(run_row, subtasks=subtask_rows)}


async def sync_and_unlock(state: OrgReconcileState) -> dict[str, Any]:
    """Collect deliveries, reroute failed work and release ready stages.

    Args:
        state: Reconciliation inputs with the run ID, current time and retry limit.

    Returns:
        A terminal result or a state update with the run snapshot, stage deliveries and
        completion flag.

    Raises:
        DomainError: The backend cannot find the requested run.
    """
    run_id = state["run_id"]
    now = state["now"]
    async with session_maker()() as session:
        run_row = await session.get(OrgRunRow, run_id)
        if not run_row:
            raise DomainError("org run not found", 404)
        subtasks = list((await session.exec(select(OrgSubtaskRow).where(OrgSubtaskRow.run_id == run_id))).all())
        if run_row.status in {"completed", "failed", "dead_letter"}:
            return {"all_done": False, "result": run_row_to_dict(run_row, subtasks=subtasks)}

    plan_copy = dict(run_row.dag_plan or {})
    spans_list = list(plan_copy.get("spans") or [])
    failed_nodes_map: dict[str, list[str]] = {
        k: list(v) for k, v in (plan_copy.get("failedNodes") or {}).items() if isinstance(v, list)
    }
    webhook_url = plan_copy.get("webhookUrl") if isinstance(plan_copy.get("webhookUrl"), str) else None

    t_sync = now_ms()
    delivered_by_stage, reroute_events, cs_pushes = await update_store(
        lambda store: sync_reroute_and_unlock(store, run_id, run_row.goal, subtasks, failed_nodes_map, now, state["max_reroutes"])
    )
    for ev in reroute_events:
        emit_audit_event("org.subtask.rerouted", **ev)
        await _emit_run_push(run_id, webhook_url, "subtask.rerouted", ev)
        spans_list.append(make_span(run_id, "org.subtask.reroute", t_sync, attributes=ev))
        if ev.get("fromNode") and ev.get("cancelledTaskId"):
            await publish_agent_event(
                ev["fromNode"],
                {"type": "task.cancel", "runId": run_id, "taskId": ev["cancelledTaskId"], "reason": ev["reason"]},
            )
    for node_id, payload in cs_pushes:
        await publish_agent_event(node_id, payload)

    plan_copy["failedNodes"] = failed_nodes_map
    plan_copy["spans"] = spans_list
    # A timeout settles a dependency even though it contributes no artifact.
    # Waiting for a delivery here would leave the run pending indefinitely.
    all_done = all(st.status in {"delivered", "timed_out"} for st in subtasks)
    return {
        "goal": run_row.goal,
        "memory_hits": run_row.memory_hits or [],
        "snapshot": {"run": run_row.model_dump(), "subtasks": [st.model_dump() for st in subtasks]},
        "plan_copy": plan_copy,
        "webhook_url": webhook_url,
        "delivered_by_stage": delivered_by_stage,
        "all_done": all_done,
    }


def _restore(state: OrgReconcileState) -> tuple[OrgRunRow, list[OrgSubtaskRow]]:
    snapshot = state["snapshot"]
    return OrgRunRow(**snapshot["run"]), [OrgSubtaskRow(**row) for row in snapshot["subtasks"]]


async def persist_progress(state: OrgReconcileState) -> dict[str, Any]:
    """Save unfinished work for the next reconciliation cycle.

    Args:
        state: Current snapshot and plan with updated routing information.

    Returns:
        A result update containing the pending run and its subtasks.
    """
    run_row, subtasks = _restore(state)
    run_row.dag_plan = state["plan_copy"]
    run_row.updated_at = state["now"]
    async with session_maker()() as session:
        await session.merge(run_row)
        for st in subtasks:
            await session.merge(st)
        await session.commit()
    return {"result": run_row_to_dict(run_row, subtasks=subtasks)}


async def spawn_arbitration(state: OrgReconcileState) -> dict[str, Any]:
    """Request human review of conflicting results.

    Args:
        state: Run snapshot, delivered evidence and aggregation decision.

    Returns:
        A pending run with an arbitration task, or a cleared arbitration request when no
        reviewer is available.
    """
    run_id = state["run_id"]
    run_row, subtasks = _restore(state)
    plan_copy = dict(state["plan_copy"])
    now = state["now"]
    subtask_results = list((state.get("delivered_by_stage") or {}).values())

    arb = await update_store(lambda store: spawn_conflict_arbitration(store, run_id, run_row.goal, subtask_results))
    if not arb:
        return {"needs_arbitration": False}

    plan_copy["arbitrationAttempted"] = True
    next_stage = max((st.stage_index for st in subtasks), default=0) + 1
    subtasks.append(
        OrgSubtaskRow(
            id=str(uuid.uuid4()),
            run_id=run_id,
            task_id=arb["taskId"],
            assigned_node_id=arb["assignedNodeId"],
            node_type="human_bs",
            skill=arb["skill"],
            brief=arb["brief"],
            stage_index=next_stage,
            depends_on=[st.stage_index for st in subtasks],
            status="working",
            idempotency_key=arb["idempotencyKey"],
            sla_deadline=now + timedelta(seconds=60),
            reroute_count=0,
            created_at=now,
            updated_at=now,
        )
    )
    run_row.dag_plan = plan_copy
    run_row.updated_at = now
    async with session_maker()() as session:
        await session.merge(run_row)
        for st in subtasks:
            await session.merge(st)
        await session.commit()
    await notify([arb["taskId"]], True)
    await _emit_run_push(
        run_id,
        state.get("webhook_url"),
        "conflict.arbitration",
        {"runId": run_id, "orgId": run_row.org_id, "status": "dispatching", "taskId": arb["taskId"], "goal": run_row.goal},
    )
    return {"plan_copy": plan_copy, "result": run_row_to_dict(run_row, subtasks=subtasks)}


async def score_and_finalize(state: OrgReconcileState) -> dict[str, Any]:
    """Apply scores and persist the final run outcome.

    Args:
        state: Snapshot, aggregation result and remaining budget information.

    Returns:
        A result update with the completed or dead-lettered run.
    """
    run_id = state["run_id"]
    run_row, subtasks = _restore(state)
    plan_copy = dict(state["plan_copy"])
    agg = state["agg"]
    now = state["now"]
    subtask_results = list((state.get("delivered_by_stage") or {}).values())
    scores_map = agg.get("scores") or {}

    if subtask_results:
        await update_store(lambda store: apply_subtask_scores(store, subtask_results, scores_map))

    conflict_detected = bool(agg.get("conflictDetected"))
    injection_detected = bool(agg.get("injectionDetected"))
    pii_redacted = int(agg.get("piiRedacted", 0))
    arbitrated_by_human = any(item.get("isArbitration") and item["nodeType"] == "human_bs" for item in subtask_results)

    numeric_scores = [normalize_score(scores_map.get(item["subtaskId"], 4)) for item in subtask_results]
    avg_score = round(sum(numeric_scores) / len(numeric_scores), 2) if numeric_scores else None
    participants = [{"nodeId": item["assignedNodeId"], "nodeType": item["nodeType"], "skill": item["skill"]} for item in subtask_results]
    allow_distill = should_distill_memory(
        delivered_count=len(subtask_results),
        total_subtasks=len(subtasks),
        avg_score=avg_score,
        conflict_detected=conflict_detected,
        arbitrated_by_human=arbitrated_by_human,
        injection_detected=injection_detected,
    )
    # Compute the embedding before taking the row lock. A provider call can
    # outlive the Redis lease, so recheck the run status under the lock below.
    content_embedding = (
        await embed_text_async(f"Goal: {run_row.goal.strip()}\nConsensus: {agg['finalOutput'].strip()}")
        if allow_distill
        else None
    )

    is_dead_letter = len(subtask_results) == 0
    async with session_maker()() as session:
        locked_row = (await session.exec(select(OrgRunRow).where(OrgRunRow.id == run_id).with_for_update())).first()
        if not locked_row or locked_row.status in {"completed", "failed", "dead_letter"}:
            return {"result": run_row_to_dict(locked_row or run_row, subtasks=subtasks)}

        if allow_distill:
            await persist_distilled_memories(
                session,
                run_id=run_id,
                org_id=locked_row.org_id,
                goal=locked_row.goal,
                final_output=agg["finalOutput"],
                participants=participants,
                avg_score=avg_score,
                subtasks=subtasks,
                content_embedding=content_embedding,
                now=now,
            )

        duration_ms = max(0, int((now - locked_row.created_at).total_seconds() * 1000))
        plan_copy["metrics"] = {
            "memoryContained": False,
            "memoryDistilled": allow_distill,
            "durationMs": duration_ms,
            "totalReroutes": sum(st.reroute_count for st in subtasks),
            "conflictDetected": conflict_detected,
            "arbitratedByHuman": arbitrated_by_human,
            "injectionDetected": injection_detected,
            "piiRedacted": pii_redacted,
            "tokenBudget": state["budget_dict"],
            "stageCount": len({st.stage_index for st in subtasks}),
        }
        locked_row.dag_plan = plan_copy
        locked_row.status = "dead_letter" if is_dead_letter else "completed"
        locked_row.final_output = agg["finalOutput"]
        locked_row.updated_at = now
        session.add(locked_row)
        for st in subtasks:
            await session.merge(st)
        await session.commit()
        run_row = locked_row

    event_name = "run.dead_letter" if is_dead_letter else "run.completed"
    emit_audit_event(
        f"org.{event_name}",
        orgId=run_row.org_id,
        runId=run_id,
        durationMs=duration_ms,
        memoryDistilled=allow_distill,
        injectionDetected=injection_detected,
        piiRedacted=pii_redacted,
    )
    await _emit_run_push(
        run_id,
        state.get("webhook_url"),
        event_name,
        {
            "runId": run_id,
            "orgId": run_row.org_id,
            "status": run_row.status,
            "goal": run_row.goal,
            "finalOutput": run_row.final_output,
            "durationMs": duration_ms,
            "memoryDistilled": allow_distill,
            "injectionDetected": injection_detected,
        },
    )
    return {"result": run_row_to_dict(run_row, subtasks=subtasks)}
