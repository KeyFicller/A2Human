"""LangGraph StateGraph definitions for the Server-Resident Org Manager Agent.

Two explicit, inspectable StateGraphs power the Org Manager lifecycle:
  1. ``start_graph``     : retrieve_memory -> plan_dag -> (finalize_containment | fanout_dispatch)
  2. ``reconcile_graph`` : sync_and_unlock -> (persist_progress | fanin_aggregate -> (spawn_arbitration | score_and_finalize))

Both graphs compile with a LangGraph Checkpointer (``MemorySaver``) and expose
native Mermaid topology via ``get_graph_topologies()``.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from sqlmodel import select

from a2human.domain.rules import DomainError
from a2human.org.governance.guardrails import TokenBudget, emit_audit_event
from a2human.org.governance.policy import dispatch_webhook
from a2human.org.memory.engine import embed_text_async, search_memories, should_distill_memory
from a2human.org.memory.service import (
    load_active_memories,
    persist_distilled_memories,
    reinforce_memory_hits,
)
from a2human.org.observability.tracing import make_span, now_ms
from a2human.org.orchestration.market_bridge import (
    apply_subtask_scores,
    fanout_initial_stages,
    spawn_conflict_arbitration,
    sync_reroute_and_unlock,
)
from a2human.org.orchestration.planner import aggregate_results, plan_dag
from a2human.org.runtime.repo import fetch_on_duty_nodes
from a2human.org.runtime.serializers import compact_memory_hits, normalize_score, run_row_to_dict
from a2human.persistence.bus import notify, publish_agent_event, publish_org_run_event
from a2human.persistence.db import session_maker
from a2human.persistence.models import OrgRunRow, OrgSubtaskRow
from a2human.persistence.store import update_store


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


async def _emit_run_push(run_id: str, webhook_url: str | None, event_type: str, payload: dict[str, Any]) -> None:
    try:
        await publish_org_run_event(run_id, event_type, payload)
    except Exception:
        pass
    if webhook_url:
        await dispatch_webhook(webhook_url, event_type, payload)


# ---------------------------------------------------------------------------
# Graph 1: Start & Plan Graph (retrieve_memory -> plan_dag -> containment | fanout)
# ---------------------------------------------------------------------------


class OrgStartState(TypedDict, total=False):
    run_id: str
    org_id: str
    goal: str
    caller_id: str
    requested_skills: list[str] | None
    max_tokens: int
    webhook_url: str | None
    now: datetime
    on_duty_nodes: list[dict[str, Any]]
    memory_hits: list[dict[str, Any]]
    procedural_hits: list[dict[str, Any]]
    spans: list[dict[str, Any]]
    plan: dict[str, Any]
    budget_dict: dict[str, int]
    result: dict[str, Any]


async def _node_retrieve_memory(state: OrgStartState) -> dict[str, Any]:
    t_mem = now_ms()
    org_id = state["org_id"]
    goal = state["goal"]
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
    span = make_span(
        state["run_id"],
        "org.memory.retrieve",
        t_mem,
        attributes={"memoryHits": len(memory_hits), "proceduralHits": len(procedural_hits), "onDutyNodes": len(on_duty_nodes)},
    )
    await reinforce_memory_hits([m["id"] for m in (memory_hits[:2] + procedural_hits[:1])])
    return {
        "on_duty_nodes": on_duty_nodes,
        "memory_hits": memory_hits,
        "procedural_hits": procedural_hits,
        "spans": [span],
    }


async def _node_plan_dag(state: OrgStartState) -> dict[str, Any]:
    t_plan = now_ms()
    budget = TokenBudget(max_tokens=state["max_tokens"])
    plan = await plan_dag(
        state["run_id"],
        state["goal"],
        state["on_duty_nodes"],
        state["memory_hits"],
        requested_skills=state.get("requested_skills"),
        procedural_hits=state["procedural_hits"],
        budget=budget,
    )
    spans = list(state.get("spans") or [])
    spans.append(
        make_span(
            state["run_id"],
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
    if state.get("webhook_url"):
        plan["webhookUrl"] = state["webhook_url"]
    return {"plan": plan, "spans": spans, "budget_dict": budget.to_dict()}


def _route_after_plan(state: OrgStartState) -> str:
    return "finalize_containment" if state["plan"].get("containedByMemory") else "fanout_dispatch"


async def _node_finalize_containment(state: OrgStartState) -> dict[str, Any]:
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


async def _node_fanout_dispatch(state: OrgStartState) -> dict[str, Any]:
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


# ---------------------------------------------------------------------------
# Graph 2: Reconcile & Fan-In Graph
# ---------------------------------------------------------------------------


class OrgReconcileState(TypedDict, total=False):
    run_id: str
    max_reroutes: int
    now: datetime
    run_row: Any
    subtasks: list[Any]
    plan_copy: dict[str, Any]
    webhook_url: str | None
    all_done: bool
    delivered_by_stage: dict[int, dict[str, Any]]
    agg: dict[str, Any]
    budget_dict: dict[str, int]
    needs_arbitration: bool
    result: dict[str, Any]


async def _node_sync_and_unlock(state: OrgReconcileState) -> dict[str, Any]:
    run_id = state["run_id"]
    now = state["now"]
    async with session_maker()() as session:
        run_row = await session.get(OrgRunRow, run_id)
        if not run_row:
            raise DomainError("org run not found", 404)
        subtasks = list((await session.exec(select(OrgSubtaskRow).where(OrgSubtaskRow.run_id == run_id))).all())
        if run_row.status in {"completed", "failed", "dead_letter"}:
            return {"run_row": run_row, "subtasks": subtasks, "all_done": False, "result": run_row_to_dict(run_row, subtasks=subtasks)}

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
    all_done = all(st.status in {"delivered", "timed_out"} for st in subtasks)
    return {
        "run_row": run_row,
        "subtasks": subtasks,
        "plan_copy": plan_copy,
        "webhook_url": webhook_url,
        "delivered_by_stage": delivered_by_stage,
        "all_done": all_done,
    }


def _route_after_sync(state: OrgReconcileState) -> str:
    if state.get("result") is not None:
        return END
    return "fanin_aggregate" if state.get("all_done") else "persist_progress"


async def _node_persist_progress(state: OrgReconcileState) -> dict[str, Any]:
    run_row: OrgRunRow = state["run_row"]
    subtasks: list[OrgSubtaskRow] = state["subtasks"]
    run_row.dag_plan = state["plan_copy"]
    run_row.updated_at = state["now"]
    async with session_maker()() as session:
        await session.merge(run_row)
        for st in subtasks:
            await session.merge(st)
        await session.commit()
    return {"result": run_row_to_dict(run_row, subtasks=subtasks)}


async def _node_fanin_aggregate(state: OrgReconcileState) -> dict[str, Any]:
    run_id = state["run_id"]
    run_row: OrgRunRow = state["run_row"]
    plan_copy = dict(state["plan_copy"])
    spans_list = list(plan_copy.get("spans") or [])
    subtask_results = list((state.get("delivered_by_stage") or {}).values())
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
    needs_arbitration = bool(agg.get("conflictDetected")) and not plan_copy.get("arbitrationAttempted")
    return {"agg": agg, "plan_copy": plan_copy, "budget_dict": budget.to_dict(), "needs_arbitration": needs_arbitration}


def _route_after_fanin(state: OrgReconcileState) -> str:
    return "spawn_arbitration" if state.get("needs_arbitration") else "score_and_finalize"


async def _node_spawn_arbitration(state: OrgReconcileState) -> dict[str, Any]:
    run_id = state["run_id"]
    run_row: OrgRunRow = state["run_row"]
    subtasks: list[OrgSubtaskRow] = list(state["subtasks"])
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
    return {"subtasks": subtasks, "plan_copy": plan_copy, "result": run_row_to_dict(run_row, subtasks=subtasks)}


def _route_after_arbitration(state: OrgReconcileState) -> str:
    return END if state.get("result") is not None else "score_and_finalize"


async def _node_score_and_finalize(state: OrgReconcileState) -> dict[str, Any]:
    run_id = state["run_id"]
    run_row: OrgRunRow = state["run_row"]
    subtasks: list[OrgSubtaskRow] = state["subtasks"]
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
    arbitrated_by_human = any(item.get("isArbitration") for item in subtask_results)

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


def build_start_graph():
    builder = StateGraph(OrgStartState)
    builder.add_node("retrieve_memory", _node_retrieve_memory)
    builder.add_node("plan_dag", _node_plan_dag)
    builder.add_node("finalize_containment", _node_finalize_containment)
    builder.add_node("fanout_dispatch", _node_fanout_dispatch)

    builder.add_edge(START, "retrieve_memory")
    builder.add_edge("retrieve_memory", "plan_dag")
    builder.add_conditional_edges(
        "plan_dag",
        _route_after_plan,
        {"finalize_containment": "finalize_containment", "fanout_dispatch": "fanout_dispatch"},
    )
    builder.add_edge("finalize_containment", END)
    builder.add_edge("fanout_dispatch", END)
    return builder.compile(checkpointer=MemorySaver())


def build_reconcile_graph():
    builder = StateGraph(OrgReconcileState)
    builder.add_node("sync_and_unlock", _node_sync_and_unlock)
    builder.add_node("persist_progress", _node_persist_progress)
    builder.add_node("fanin_aggregate", _node_fanin_aggregate)
    builder.add_node("spawn_arbitration", _node_spawn_arbitration)
    builder.add_node("score_and_finalize", _node_score_and_finalize)

    builder.add_edge(START, "sync_and_unlock")
    builder.add_conditional_edges(
        "sync_and_unlock",
        _route_after_sync,
        {"fanin_aggregate": "fanin_aggregate", "persist_progress": "persist_progress", END: END},
    )
    builder.add_edge("persist_progress", END)
    builder.add_conditional_edges(
        "fanin_aggregate",
        _route_after_fanin,
        {"spawn_arbitration": "spawn_arbitration", "score_and_finalize": "score_and_finalize"},
    )
    builder.add_conditional_edges(
        "spawn_arbitration",
        _route_after_arbitration,
        {END: END, "score_and_finalize": "score_and_finalize"},
    )
    builder.add_edge("score_and_finalize", END)
    return builder.compile(checkpointer=MemorySaver())


start_graph = build_start_graph()
reconcile_graph = build_reconcile_graph()


def get_graph_topologies() -> dict[str, str]:
    """Export live LangGraph Mermaid definitions for architecture inspection."""
    return {
        "engine": "langgraph",
        "startGraphMermaid": start_graph.get_graph().draw_mermaid(),
        "reconcileGraphMermaid": reconcile_graph.get_graph().draw_mermaid(),
    }
