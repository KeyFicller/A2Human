"""High-level Org Manager facade powered by LangGraph StateGraphs.

Entrypoints:
  - ``start_org_run``       -> executes ``start_graph`` (LangGraph StateGraph)
  - ``advance_org_run``     -> acquires Redis lock & executes ``reconcile_graph`` (LangGraph StateGraph)
  - ``replay_dlq_run``      -> resets/re-plans dead-lettered run & invokes ``advance_org_run``
  - ``reconcile_active_runs`` -> reaps stale CS heartbeats & advances all dispatching runs
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlmodel import select

from a2human.agent.graph import retrieve_context
from a2human.agent.guardrails import TokenBudget
from a2human.agent.planner import plan_dag
from a2human.backend.domain.rules import DomainError
from a2human.backend.org.access import emit_audit_event
from a2human.backend.org.market_bridge import (
    ORG_MANAGER_ID,
    ORG_MANAGER_NAME,
)
from a2human.backend.org.market_bridge import (
    create_market_task as _create_market_task,
)
from a2human.backend.org.memory_store import (
    approve_procedural_memory,
    invalidate_org_memory,
    load_active_memories,
    run_memory_consolidation,
)
from a2human.backend.org.repo import fetch_on_duty_nodes, reap_stale_cs_nodes_sql
from a2human.backend.org.serializers import (
    memory_row_to_dict as _memory_row_to_dict,
)
from a2human.backend.org.serializers import (
    run_row_to_dict as _run_row_to_dict,
)
from a2human.backend.org.workflows import (
    get_graph_topologies,
    reconcile_graph,
    start_graph,
)
from a2human.backend.persistence.db import redis_client, session_maker
from a2human.backend.persistence.models import OrgRunRow, OrgSubtaskRow

__all__ = [
    "ORG_MANAGER_ID",
    "ORG_MANAGER_NAME",
    "_create_market_task",
    "_memory_row_to_dict",
    "_run_row_to_dict",
    "advance_org_run",
    "approve_procedural_memory",
    "get_graph_topologies",
    "invalidate_org_memory",
    "reconcile_active_runs",
    "replay_dlq_run",
    "run_memory_consolidation",
    "start_org_run",
]


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


async def start_org_run(
    goal: str,
    caller_id: str = "external-caller",
    requested_skills: list[str] | None = None,
    org_id: str = "default",
    max_tokens: int = 8000,
    webhook_url: str | None = None,
) -> dict[str, Any]:
    """Start a workflow and persist its first observable outcome.

    Args:
        goal: Objective to plan or answer from memory.
        caller_id: Identity recorded as the requester.
        requested_skills: Skills preferred during deterministic planning.
        org_id: Organization used for memory retrieval and run ownership.
        max_tokens: Token allowance for model calls in this run.
        webhook_url: Optional destination for run notifications.

    Returns:
        The initial run and subtasks. A direct answer can complete the run immediately,
        while an empty dispatch enters the dead-letter queue.
    """
    run_id = str(uuid.uuid4())
    final_state = await start_graph.ainvoke(
        {
            "run_id": run_id,
            "org_id": org_id,
            "goal": goal,
            "caller_id": caller_id,
            "requested_skills": requested_skills,
            "max_tokens": max_tokens,
            "webhook_url": webhook_url,
            "now": _now_utc(),
        },
        config={"configurable": {"thread_id": f"start:{run_id}"}},
    )
    return final_state["result"]


async def advance_org_run(run_id: str, max_reroutes: int = 2) -> dict[str, Any]:
    """Advance a run under a per-run Redis lease.

    Args:
        run_id: Identifier of the persisted run.
        max_reroutes: Maximum replacement attempts for each subtask.

    Returns:
        The latest run snapshot. If another worker holds the lease, this call reads the
        stored state without advancing the workflow.

    Raises:
        DomainError: The run does not exist.
    """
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
        final_state = await reconcile_graph.ainvoke(
            {"run_id": run_id, "max_reroutes": max_reroutes, "now": _now_utc()},
            config={"configurable": {"thread_id": f"reconcile:{run_id}:{uuid.uuid4().hex[:8]}"}},
        )
        return final_state["result"]
    finally:
        await redis.delete(lock_key)


async def replay_dlq_run(run_id: str, org_id: str = "default") -> dict[str, Any]:
    """Retry unfinished work or replan a dead-lettered run with no stages.

    Args:
        run_id: Run to reset and advance.
        org_id: Organization that owns the run.

    Returns:
        The first snapshot after retry. Delivered stages are retained and unfinished
        stages receive new dispatch keys.

    Raises:
        DomainError: The run is missing from the organization or is not dead-lettered.
    """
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

        # Reuse the original stages when possible. Replanning a partial run
        # could detach delivered evidence from its downstream review.
        if not subtasks:
            active_memories = await load_active_memories(session, org_id=org_id)
            on_duty_nodes = await fetch_on_duty_nodes(session)
            memory_hits, procedural_hits = await retrieve_context(row.goal, org_id, active_memories)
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
    """Expire stale agents and attempt to advance each dispatching run.

    Returns:
        The number of runs selected, including those whose advancement raised a logged
        error.
    """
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
