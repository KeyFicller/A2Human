"""Durable multi-stage DAG Org Manager Agent (high-level orchestration facade).

Responsibilities are cleanly separated:
  - ``serializers.py``    : pure DTO mappers & score normalization
  - ``market_bridge.py``  : market store task creation, failover, unlocking & scoring
  - ``memory_service.py`` : Postgres-backed memory retrieval, distillation, approval & invalidation
  - ``manager.py``        : top-level run lifecycle (start -> advance -> replay -> reconcile)
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlmodel import select

from a2human.domain.rules import DomainError
from a2human.org.governance.guardrails import TokenBudget, emit_audit_event
from a2human.org.orchestration.market_bridge import (
    ORG_MANAGER_ID,
    ORG_MANAGER_NAME,
    apply_subtask_scores,
    create_market_task as _create_market_task,
    fanout_initial_stages,
    spawn_conflict_arbitration,
    sync_reroute_and_unlock,
)
from a2human.org.memory.engine import embed_text_async, search_memories, should_distill_memory
from a2human.org.memory.service import (
    approve_procedural_memory,
    invalidate_org_memory,
    load_active_memories,
    persist_distilled_memories,
    reinforce_memory_hits,
    run_memory_consolidation,
)
from a2human.org.orchestration.planner import aggregate_results, plan_dag
from a2human.org.governance.policy import dispatch_webhook
from a2human.org.runtime.repo import fetch_on_duty_nodes, reap_stale_cs_nodes_sql
from a2human.org.runtime.serializers import (
    compact_memory_hits,
    memory_row_to_dict as _memory_row_to_dict,
    normalize_score,
    run_row_to_dict as _run_row_to_dict,
)
from a2human.org.observability.tracing import make_span, now_ms
from a2human.persistence.bus import notify, publish_agent_event, publish_org_run_event
from a2human.persistence.db import redis_client, session_maker
from a2human.persistence.models import OrgRunRow, OrgSubtaskRow
from a2human.persistence.store import update_store

__all__ = [
    "ORG_MANAGER_ID",
    "ORG_MANAGER_NAME",
    "_create_market_task",
    "_memory_row_to_dict",
    "_run_row_to_dict",
    "advance_org_run",
    "approve_procedural_memory",
    "invalidate_org_memory",
    "reconcile_active_runs",
    "replay_dlq_run",
    "run_memory_consolidation",
    "start_org_run",
]


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


async def _emit_run_push(
    run_id: str,
    webhook_url: str | None,
    event_type: str,
    payload: dict[str, Any],
) -> None:
    """Push lifecycle event to SSE subscribers (Redis) and optional external Webhook."""
    try:
        await publish_org_run_event(run_id, event_type, payload)
    except Exception:
        pass
    if webhook_url:
        await dispatch_webhook(webhook_url, event_type, payload)


async def _retrieve_context(
    org_id: str,
    goal: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Load on-duty nodes and run hybrid retrieval for semantic/episodic + procedural memories."""
    async with session_maker()() as session:
        active_memories = await load_active_memories(session, org_id=org_id)
        on_duty_nodes = await fetch_on_duty_nodes(session)

    query_embedding = await embed_text_async(goal)
    memory_hits = search_memories(
        active_memories,
        goal,
        top_k=5,
        query_embedding=query_embedding,
        org_id=org_id,
        memory_types={"semantic", "episodic"},
    )
    procedural_hits = search_memories(
        active_memories,
        goal,
        top_k=3,
        query_embedding=query_embedding,
        org_id=org_id,
        memory_types={"procedural"},
    )
    return on_duty_nodes, memory_hits, procedural_hits


async def start_org_run(
    goal: str,
    caller_id: str = "external-caller",
    requested_skills: list[str] | None = None,
    org_id: str = "default",
    max_tokens: int = 8000,
    webhook_url: str | None = None,
) -> dict[str, Any]:
    """Start a new multi-stage 1-to-Many organizational run scoped by tenant ``org_id``."""
    run_id = str(uuid.uuid4())
    now = _now_utc()
    budget = TokenBudget(max_tokens=max_tokens)

    # 1. Retrieve organizational memory and on-duty roster
    t_mem = now_ms()
    on_duty_nodes, memory_hits, procedural_hits = await _retrieve_context(org_id, goal)
    spans = [
        make_span(
            run_id,
            "org.memory.retrieve",
            t_mem,
            attributes={"memoryHits": len(memory_hits), "proceduralHits": len(procedural_hits), "onDutyNodes": len(on_duty_nodes)},
        )
    ]
    await reinforce_memory_hits([m["id"] for m in (memory_hits[:2] + procedural_hits[:1])])

    # 2. Plan Policy-governed DAG
    t_plan = now_ms()
    plan = await plan_dag(
        run_id,
        goal,
        on_duty_nodes,
        memory_hits,
        requested_skills=requested_skills,
        procedural_hits=procedural_hits,
        budget=budget,
    )
    spans.append(
        make_span(
            run_id,
            "org.planner.plan_dag",
            t_plan,
            attributes={
                "containedByMemory": bool(plan.get("containedByMemory")),
                "riskTier": (plan.get("policyDecision") or {}).get("riskTier"),
                "subtasksPlanned": len(plan.get("subtasks") or []),
                "usedTokens": budget.used_tokens,
            },
        )
    )
    plan["spans"] = spans
    plan["tokenBudget"] = budget.to_dict()
    if webhook_url:
        plan["webhookUrl"] = webhook_url

    # 3. Fast path: standard-risk Memory Containment Hit
    if plan["containedByMemory"]:
        plan["metrics"] = {
            "memoryContained": True,
            "durationMs": 0,
            "totalReroutes": 0,
            "conflictDetected": False,
            "tokenBudget": budget.to_dict(),
        }
        run_row = OrgRunRow(
            id=run_id,
            org_id=org_id,
            goal=goal,
            caller_id=caller_id,
            status="completed",
            dag_plan=plan,
            memory_hits=compact_memory_hits(memory_hits),
            final_output=plan["directAnswer"],
            created_at=now,
            updated_at=now,
        )
        async with session_maker()() as session:
            session.add(run_row)
            await session.commit()
        emit_audit_event("org.run.memory_contained", orgId=org_id, runId=run_id, callerId=caller_id)
        await _emit_run_push(
            run_id,
            webhook_url,
            "run.completed",
            {"runId": run_id, "orgId": org_id, "status": "completed", "goal": goal, "memoryContained": True, "finalOutput": plan["directAnswer"]},
        )
        return _run_row_to_dict(run_row, subtasks=[])

    # 4. Fan-Out Stage 0 subtasks and persist blocked downstream stages
    stage_entries, cs_pushes = await update_store(lambda store: fanout_initial_stages(store, run_id, plan["subtasks"]))
    run_row = OrgRunRow(
        id=run_id,
        org_id=org_id,
        goal=goal,
        caller_id=caller_id,
        status="dispatching" if stage_entries else "dead_letter",
        dag_plan=plan,
        memory_hits=compact_memory_hits(memory_hits),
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
        webhook_url,
        "run.started" if stage_entries else "run.dead_letter",
        {"runId": run_id, "orgId": org_id, "status": run_row.status, "goal": goal, "subtasks": len(stage_entries)},
    )
    return _run_row_to_dict(run_row, subtasks=subtask_rows)


async def advance_org_run(run_id: str, max_reroutes: int = 2) -> dict[str, Any]:
    """Acquire per-run distributed lock and reconcile the run state machine."""
    lock_key = f"org_run_lock:{run_id}"
    redis = redis_client()
    if not await redis.set(lock_key, "1", nx=True, ex=15):
        async with session_maker()() as session:
            row = await session.get(OrgRunRow, run_id)
            if not row:
                raise DomainError("org run not found", 404)
            sts = list((await session.exec(select(OrgSubtaskRow).where(OrgSubtaskRow.run_id == run_id))).all())
            return _run_row_to_dict(row, subtasks=sts)
    try:
        return await _advance_org_run_locked(run_id, max_reroutes=max_reroutes)
    finally:
        await redis.delete(lock_key)


async def _advance_org_run_locked(run_id: str, max_reroutes: int = 2) -> dict[str, Any]:
    now = _now_utc()
    async with session_maker()() as session:
        run_row = await session.get(OrgRunRow, run_id)
        if not run_row:
            raise DomainError("org run not found", 404)
        subtasks = list((await session.exec(select(OrgSubtaskRow).where(OrgSubtaskRow.run_id == run_id))).all())
        if run_row.status in {"completed", "failed", "dead_letter"}:
            return _run_row_to_dict(run_row, subtasks=subtasks)

    plan_copy = dict(run_row.dag_plan or {})
    spans_list = list(plan_copy.get("spans") or [])
    failed_nodes_map: dict[str, list[str]] = {
        k: list(v) for k, v in (plan_copy.get("failedNodes") or {}).items() if isinstance(v, list)
    }
    webhook_url = plan_copy.get("webhookUrl") if isinstance(plan_copy.get("webhookUrl"), str) else None

    # 1. Sync delivered artifacts, failover offline/timed-out nodes, and unlock ready DAG stages
    t_sync = now_ms()
    delivered_by_stage, reroute_events, cs_pushes = await update_store(
        lambda store: sync_reroute_and_unlock(store, run_id, run_row.goal, subtasks, failed_nodes_map, now, max_reroutes)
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

    # 2. If any subtask is still in flight, persist progress and wait for next wakeup
    if not all(st.status in {"delivered", "timed_out"} for st in subtasks):
        run_row.dag_plan = plan_copy
        run_row.updated_at = now
        async with session_maker()() as session:
            await session.merge(run_row)
            for st in subtasks:
                await session.merge(st)
            await session.commit()
        return _run_row_to_dict(run_row, subtasks=subtasks)

    # 3. Fan-In aggregation (short-circuit LLM when 0 deliverables -> DLQ)
    subtask_results = list(delivered_by_stage.values())
    raw_budget = plan_copy.get("tokenBudget") or {}
    budget = TokenBudget(max_tokens=int(raw_budget.get("maxTokens", 8000)), used_tokens=int(raw_budget.get("usedTokens", 0)))
    t_fanin = now_ms()
    if not subtask_results:
        agg: dict[str, Any] = {
            "finalOutput": "[DEAD_LETTER] All subtasks timed out or failed within SLA.",
            "conflictDetected": False,
            "injectionDetected": False,
            "piiRedacted": 0,
            "scores": {},
        }
    else:
        agg = await aggregate_results(run_row.goal, subtask_results, run_row.memory_hits or [], budget=budget)
        spans_list.append(
            make_span(
                run_id,
                "org.fanin.aggregate",
                t_fanin,
                attributes={
                    "deliveredCount": len(subtask_results),
                    "conflictDetected": bool(agg.get("conflictDetected")),
                    "injectionDetected": bool(agg.get("injectionDetected")),
                    "usedTokens": budget.used_tokens,
                },
            )
        )
        plan_copy["spans"] = spans_list
    plan_copy["tokenBudget"] = budget.to_dict()

    conflict_detected = bool(agg.get("conflictDetected"))
    injection_detected = bool(agg.get("injectionDetected"))
    pii_redacted = int(agg.get("piiRedacted", 0))
    arbitrated_by_human = any(item.get("isArbitration") for item in subtask_results)

    # 4. Dynamic Re-planning: spawn bounded BS Human arbitration if unresolved conflict exists
    if conflict_detected and not plan_copy.get("arbitrationAttempted"):
        arb = await update_store(lambda store: spawn_conflict_arbitration(store, run_id, run_row.goal, subtask_results))
        if arb:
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
                webhook_url,
                "conflict.arbitration",
                {"runId": run_id, "orgId": run_row.org_id, "status": "dispatching", "taskId": arb["taskId"], "goal": run_row.goal},
            )
            return _run_row_to_dict(run_row, subtasks=subtasks)

    # 5. Score nodes, distill organizational memory (guarded against poisoning), and finalize run
    scores_map = agg.get("scores") or {}
    if subtask_results:
        await update_store(lambda store: apply_subtask_scores(store, subtask_results, scores_map))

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
    content_embedding = (
        await embed_text_async(f"Goal: {run_row.goal.strip()}\nConsensus: {agg['finalOutput'].strip()}")
        if allow_distill
        else None
    )

    is_dead_letter = len(subtask_results) == 0
    async with session_maker()() as session:
        locked_row = (await session.exec(select(OrgRunRow).where(OrgRunRow.id == run_id).with_for_update())).first()
        if not locked_row or locked_row.status in {"completed", "failed", "dead_letter"}:
            return _run_row_to_dict(locked_row or run_row, subtasks=subtasks)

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
            "tokenBudget": budget.to_dict(),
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
    emit_audit_event(f"org.{event_name}", orgId=run_row.org_id, runId=run_id, durationMs=duration_ms, memoryDistilled=allow_distill, injectionDetected=injection_detected, piiRedacted=pii_redacted)
    await _emit_run_push(
        run_id,
        webhook_url,
        event_name,
        {"runId": run_id, "orgId": run_row.org_id, "status": run_row.status, "goal": run_row.goal, "finalOutput": run_row.final_output, "durationMs": duration_ms, "memoryDistilled": allow_distill, "injectionDetected": injection_detected},
    )
    return _run_row_to_dict(run_row, subtasks=subtasks)


async def replay_dlq_run(run_id: str, org_id: str = "default") -> dict[str, Any]:
    """Replay a dead-lettered OrgRun; re-plans DAG when original run had 0 subtasks."""
    now = _now_utc()
    async with session_maker()() as session:
        row = (await session.exec(select(OrgRunRow).where(OrgRunRow.id == run_id, OrgRunRow.org_id == org_id).with_for_update())).first()
        if not row:
            raise DomainError("org run not found", 404)
        if row.status != "dead_letter":
            raise DomainError("only dead_letter runs can be replayed", 400)
        subtasks = list((await session.exec(select(OrgSubtaskRow).where(OrgSubtaskRow.run_id == run_id))).all())
        plan_copy = dict(row.dag_plan or {})
        replay_count = int(plan_copy.get("replayCount", 0)) + 1

        if not subtasks:
            on_duty_nodes, memory_hits, procedural_hits = await _retrieve_context(org_id, row.goal)
            raw_budget = plan_copy.get("tokenBudget") or {}
            budget = TokenBudget(max_tokens=int(raw_budget.get("maxTokens", 8000)), used_tokens=int(raw_budget.get("usedTokens", 0)))
            plan_copy = await plan_dag(run_id, row.goal, on_duty_nodes, memory_hits, procedural_hits=procedural_hits, budget=budget)
            plan_copy["tokenBudget"] = budget.to_dict()
            for item in plan_copy.get("subtasks") or []:
                st_row = OrgSubtaskRow(
                    id=str(uuid.uuid4()),
                    run_id=run_id,
                    task_id=None,
                    assigned_node_id=None,
                    node_type=item.get("preferredNodeType") or "human_bs",
                    skill=item["skill"],
                    brief=item["brief"],
                    stage_index=item["index"],
                    depends_on=item.get("dependsOn") or [],
                    status="blocked",
                    idempotency_key=f"{run_id}:{item['index']}:{item['skill']}:replay{replay_count}",
                    sla_deadline=None,
                    reroute_count=0,
                    created_at=now,
                    updated_at=now,
                )
                session.add(st_row)
                subtasks.append(st_row)
        else:
            for st in subtasks:
                if st.status != "delivered":
                    st.status = "blocked"
                    st.task_id = None
                    st.assigned_node_id = None
                    st.reroute_count = 0
                    st.sla_deadline = None
                    st.idempotency_key = f"{run_id}:{st.stage_index}:{st.skill}:replay{replay_count}"
                    st.updated_at = now
                    session.add(st)

        plan_copy["replayCount"] = replay_count
        plan_copy["failedNodes"] = {}
        row.dag_plan = plan_copy
        row.status = "dispatching"
        row.final_output = None
        row.updated_at = now
        session.add(row)
        await session.commit()

    emit_audit_event("org.run.dlq_replayed", orgId=org_id, runId=run_id, replayCount=replay_count, subtasks=len(subtasks))
    return await advance_org_run(run_id)


async def reconcile_active_runs() -> int:
    """Reap stale CS heartbeats via targeted SQL and advance all dispatching runs."""
    async with session_maker()() as session:
        reaped = await reap_stale_cs_nodes_sql(session)
        if reaped:
            await session.commit()
            emit_audit_event("org.cs_nodes.reaped", count=len(reaped), nodeIds=reaped)
        rows = (await session.exec(select(OrgRunRow).where(OrgRunRow.status == "dispatching"))).all()
    for row in rows:
        try:
            await advance_org_run(row.id)
        except Exception as exc:
            emit_audit_event("org.reconciler.error", runId=row.id, error=repr(exc))
    return len(rows)
