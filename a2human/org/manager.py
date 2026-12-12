"""Durable multi-stage DAG Org Manager Agent orchestrating BS humans, CS agents, and org memory."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from a2human.domain.dispatch import route_dispatch
from a2human.domain.rules import DomainError, now_iso, remember, score_task
from a2human.org.guardrails import TokenBudget, emit_audit_event
from a2human.org.memory import (
    consolidate_memories,
    distill_memory,
    distill_procedural_memory,
    embed_text_async,
    reap_stale_cs_agents,
    search_memories,
    should_distill_memory,
    update_capability_weight,
)
from a2human.org.planner import aggregate_results, build_handoff_brief, plan_dag
from a2human.org.policy import dispatch_webhook
from a2human.org.repo import fetch_on_duty_nodes, reap_stale_cs_nodes_sql
from a2human.org.tracing import make_span, now_ms
from a2human.persistence.bus import notify, publish_agent_event, publish_org_run_event
from a2human.persistence.db import redis_client, session_maker
from a2human.persistence.models import OrgMemoryRow, OrgRunRow, OrgSubtaskRow
from a2human.persistence.store import update_store

ORG_MANAGER_ID = "org-manager-agent"
ORG_MANAGER_NAME = "Org Manager Agent"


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


def _ensure_manager_agent(store: dict[str, Any]) -> dict[str, Any]:
    existing = next((a for a in store["agents"] if a["id"] == ORG_MANAGER_ID), None)
    if existing:
        return existing
    manager = {
        "id": ORG_MANAGER_ID,
        "name": ORG_MANAGER_NAME,
        "bio": "Server-resident Org Manager Agent coordinating BS humans and CS Personal Agents.",
        "human": False,
        "nodeType": "org_manager",
        "available": False,
        "skills": [],
        "createdAt": now_iso(),
    }
    store["agents"].append(manager)
    remember(store)
    return manager


def _create_market_task(
    store: dict[str, Any],
    node: dict[str, Any],
    skill: str,
    brief: str,
    run_id: str,
    idempotency_key: str,
) -> dict[str, Any]:
    """Create a task in the market store with idempotency protection."""
    existing = next((t for t in store["tasks"] if t.get("a2aMessageId") == idempotency_key), None)
    if existing:
        return existing
    _ensure_manager_agent(store)
    ts = now_iso()
    task_id = str(uuid.uuid4())
    task = {
        "id": task_id,
        "title": f"[Org] {skill}",
        "brief": brief,
        "posterId": ORG_MANAGER_ID,
        "posterName": ORG_MANAGER_NAME,
        "skills": [skill],
        "status": "working",
        "claimantId": node["id"],
        "claimantName": node["name"],
        "artifact": None,
        "createdAt": ts,
        "updatedAt": ts,
        "contextId": run_id,
        "a2aMessageId": idempotency_key,
        "source": "org_manager",
        "targetId": node["id"],
        "senderId": ORG_MANAGER_ID,
    }
    store["tasks"].insert(0, task)
    remember(store)
    return task


def _memory_row_to_dict(row: OrgMemoryRow) -> dict[str, Any]:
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


def _run_row_to_dict(row: OrgRunRow, subtasks: list[OrgSubtaskRow] | None = None) -> dict[str, Any]:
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
        data["subtasks"] = [
            {
                "id": st.id,
                "runId": st.run_id,
                "taskId": st.task_id,
                "assignedNodeId": st.assigned_node_id,
                "nodeType": st.node_type,
                "skill": st.skill,
                "brief": st.brief,
                "stageIndex": st.stage_index,
                "dependsOn": st.depends_on or [],
                "status": st.status,
                "idempotencyKey": st.idempotency_key,
                "slaDeadline": st.sla_deadline.isoformat() if st.sla_deadline else None,
                "rerouteCount": st.reroute_count,
            }
            for st in subtasks
        ]
    return data


async def _load_active_memories(session: AsyncSession, org_id: str = "default") -> list[dict[str, Any]]:
    rows = (
        await session.exec(
            select(OrgMemoryRow).where(OrgMemoryRow.valid_until.is_(None), OrgMemoryRow.org_id == org_id)
        )
    ).all()
    return [_memory_row_to_dict(r) for r in rows]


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

    t_mem = now_ms()
    async with session_maker()() as session:
        active_memories = await _load_active_memories(session, org_id=org_id)
        snapshot_agents = await fetch_on_duty_nodes(session)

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
    spans: list[dict[str, Any]] = [
        make_span(
            run_id,
            "org.memory.retrieve",
            t_mem,
            attributes={"memoryHits": len(memory_hits), "proceduralHits": len(procedural_hits), "onDutyNodes": len(snapshot_agents)},
        )
    ]

    # Reinforce access_count on retrieved memories
    hit_ids = [m["id"] for m in (memory_hits[:2] + procedural_hits[:1])]
    if hit_ids:
        async with session_maker()() as session:
            for mid in hit_ids:
                mrow = await session.get(OrgMemoryRow, mid)
                if mrow:
                    mrow.access_count += 1
                    session.add(mrow)
            await session.commit()

    t_plan = now_ms()
    plan = await plan_dag(
        run_id,
        goal,
        snapshot_agents,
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

    # Fast path: answered directly by organizational shared memory (Containment Hit)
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
            memory_hits=[
                {"id": m["id"], "similarity": m["similarity"], "scope": m["scope"], "snippet": str(m.get("content", ""))[:240]}
                for m in memory_hits
            ],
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

    # Dispatch Stage 0 subtasks (dependsOn == []); keep downstream subtasks as status="blocked"
    stage_entries: list[dict[str, Any]] = []
    cs_pushes: list[tuple[str, dict[str, Any]]] = []

    def _fanout(store: dict[str, Any]) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for item in plan["subtasks"]:
            deps = item.get("dependsOn") or []
            preferred = item.get("preferredNodeType")
            if deps:
                entries.append({
                    "subtaskId": str(uuid.uuid4()),
                    "taskId": None,
                    "assignedNodeId": None,
                    "nodeType": preferred or "human_bs",
                    "skill": item["skill"],
                    "brief": item["brief"],
                    "stageIndex": item["index"],
                    "dependsOn": deps,
                    "status": "blocked",
                    "idempotencyKey": item["idempotencyKey"],
                    "slaSeconds": item["slaSeconds"],
                })
                continue

            node_types = {preferred} if preferred in {"human_bs", "agent_cs"} else None
            try:
                node = route_dispatch(store, item["skill"], ORG_MANAGER_NAME, None, node_types=node_types)
            except DomainError:
                node = route_dispatch(store, item["skill"], ORG_MANAGER_NAME, None)
            task = _create_market_task(store, node, item["skill"], item["brief"], run_id, item["idempotencyKey"])
            node_type = node.get("nodeType") or ("human_bs" if node.get("human") else "agent_cs")
            entries.append({
                "subtaskId": str(uuid.uuid4()),
                "taskId": task["id"],
                "assignedNodeId": node["id"],
                "nodeType": node_type,
                "skill": item["skill"],
                "brief": item["brief"],
                "stageIndex": item["index"],
                "dependsOn": [],
                "status": "working",
                "idempotencyKey": item["idempotencyKey"],
                "slaSeconds": item["slaSeconds"],
            })
            if node_type == "agent_cs":
                cs_pushes.append((
                    node["id"],
                    {
                        "type": "task.assign",
                        "runId": run_id,
                        "taskId": task["id"],
                        "skill": item["skill"],
                        "brief": item["brief"],
                        "idempotencyKey": item["idempotencyKey"],
                    },
                ))
        return entries

    stage_entries = await update_store(_fanout)

    run_row = OrgRunRow(
        id=run_id,
        org_id=org_id,
        goal=goal,
        caller_id=caller_id,
        status="dispatching" if stage_entries else "dead_letter",
        dag_plan=plan,
        memory_hits=[
            {"id": m["id"], "similarity": m["similarity"], "scope": m["scope"], "snippet": str(m.get("content", ""))[:240]}
            for m in memory_hits
        ],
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

    event_name = "org.run.started" if stage_entries else "org.run.dead_letter"
    emit_audit_event(event_name, orgId=org_id, runId=run_id, subtasks=len(stage_entries))
    await _emit_run_push(
        run_id,
        webhook_url,
        "run.started" if stage_entries else "run.dead_letter",
        {"runId": run_id, "orgId": org_id, "status": run_row.status, "goal": goal, "subtasks": len(stage_entries)},
    )
    return _run_row_to_dict(run_row, subtasks=subtask_rows)


async def advance_org_run(run_id: str, max_reroutes: int = 2) -> dict[str, Any]:
    """Reconcile a run: sync artifacts, reroute SLA timeouts, unlock DAG stages, and finalize Fan-In."""
    # Distributed lock prevents concurrent reconciler ticks / API calls from double-advancing
    lock_key = f"org_run_lock:{run_id}"
    redis = redis_client()
    acquired = await redis.set(lock_key, "1", nx=True, ex=15)
    if not acquired:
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
        if run_row.status in {"completed", "failed"}:
            return _run_row_to_dict(run_row, subtasks=subtasks)

    plan_copy = dict(run_row.dag_plan or {})
    failed_nodes_map: dict[str, list[str]] = {
        k: list(v) for k, v in (plan_copy.get("failedNodes") or {}).items() if isinstance(v, list)
    }
    cs_pushes: list[tuple[str, dict[str, Any]]] = []
    reroute_events: list[dict[str, Any]] = []
    delivered_by_stage: dict[int, dict[str, Any]] = {}

    def _sync_reroute_and_unlock(store: dict[str, Any]) -> None:
        tasks_by_id = {t["id"]: t for t in store["tasks"]}
        agents_by_id = {a["id"]: a for a in store["agents"]}

        # 1. Sync delivered artifacts & instant/SLA anti-ping-pong rerouting
        for st in subtasks:
            if st.status == "blocked":
                continue
            task = tasks_by_id.get(st.task_id) if st.task_id else None
            artifact = task.get("artifact") if task else None
            if artifact:
                st.status = "delivered"
                st.updated_at = now
                delivered_by_stage[st.stage_index] = {
                    "subtaskId": st.id,
                    "taskId": st.task_id,
                    "assignedNodeId": st.assigned_node_id,
                    "nodeType": st.node_type,
                    "skill": st.skill,
                    "artifact": artifact,
                    "isArbitration": st.idempotency_key.endswith(":arbitration"),
                }
                continue

            assigned_agent = agents_by_id.get(st.assigned_node_id) if st.assigned_node_id else None
            node_offline = assigned_agent is not None and not assigned_agent.get("available")
            sla_expired = bool(st.sla_deadline and now >= st.sla_deadline)
            if st.status == "working" and (node_offline or sla_expired):
                failed_list = failed_nodes_map.setdefault(st.id, [])
                if st.assigned_node_id and st.assigned_node_id not in failed_list:
                    failed_list.append(st.assigned_node_id)
                if st.reroute_count < max_reroutes:
                    try:
                        replacement = route_dispatch(
                            store,
                            st.skill,
                            ORG_MANAGER_NAME,
                            None,
                            exclude_ids=set(failed_list),
                        )
                    except DomainError:
                        st.status = "timed_out"
                        st.updated_at = now
                        continue
                    prev_node_id = st.assigned_node_id
                    new_key = f"{st.idempotency_key}:r{st.reroute_count + 1}"
                    brief = task["brief"] if task else (st.brief or run_row.goal)
                    new_task = _create_market_task(store, replacement, st.skill, brief, run_id, new_key)
                    st.task_id = new_task["id"]
                    st.assigned_node_id = replacement["id"]
                    st.node_type = replacement.get("nodeType") or ("human_bs" if replacement.get("human") else "agent_cs")
                    st.reroute_count += 1
                    st.sla_deadline = now + timedelta(seconds=30 if st.node_type == "agent_cs" else 60)
                    st.updated_at = now
                    reroute_events.append({
                        "runId": run_id,
                        "subtaskId": st.id,
                        "skill": st.skill,
                        "reason": "node_offline" if node_offline else "sla_timeout",
                        "fromNode": prev_node_id,
                        "toNode": replacement["id"],
                        "cancelledTaskId": task["id"] if task else None,
                    })
                    if st.node_type == "agent_cs":
                        cs_pushes.append((
                            replacement["id"],
                            {
                                "type": "task.assign",
                                "runId": run_id,
                                "taskId": new_task["id"],
                                "skill": st.skill,
                                "brief": brief,
                                "idempotencyKey": new_key,
                            },
                        ))
                else:
                    st.status = "timed_out"
                    st.updated_at = now

        # 2. Unlock blocked downstream DAG stages whose upstream dependencies have settled
        status_by_stage = {st.stage_index: st.status for st in subtasks}
        subtask_by_stage = {st.stage_index: st for st in subtasks}
        for st in subtasks:
            if st.status != "blocked":
                continue
            deps = st.depends_on or []
            if not all(status_by_stage.get(idx) in {"delivered", "timed_out"} for idx in deps):
                continue
            upstream_results = [delivered_by_stage[idx] for idx in deps if idx in delivered_by_stage]
            failed_upstream = [
                {"stageIndex": idx, "skill": subtask_by_stage[idx].skill}
                for idx in deps
                if status_by_stage.get(idx) == "timed_out" and idx in subtask_by_stage
            ]
            handoff_brief = build_handoff_brief(
                st.brief or run_row.goal,
                upstream_results,
                failed_upstream=failed_upstream,
            )
            node_types = {st.node_type} if st.node_type in {"human_bs", "agent_cs"} else None
            try:
                node = route_dispatch(store, st.skill, ORG_MANAGER_NAME, None, node_types=node_types)
            except DomainError:
                try:
                    node = route_dispatch(store, st.skill, ORG_MANAGER_NAME, None)
                except DomainError:
                    st.status = "timed_out"
                    st.updated_at = now
                    continue
            new_task = _create_market_task(store, node, st.skill, handoff_brief, run_id, st.idempotency_key)
            st.task_id = new_task["id"]
            st.assigned_node_id = node["id"]
            st.node_type = node.get("nodeType") or ("human_bs" if node.get("human") else "agent_cs")
            st.brief = handoff_brief
            st.status = "working"
            st.sla_deadline = now + timedelta(seconds=30 if st.node_type == "agent_cs" else 60)
            st.updated_at = now
            if st.node_type == "agent_cs":
                cs_pushes.append((
                    node["id"],
                    {
                        "type": "task.assign",
                        "runId": run_id,
                        "taskId": new_task["id"],
                        "skill": st.skill,
                        "brief": handoff_brief,
                        "idempotencyKey": st.idempotency_key,
                    },
                ))

    t_sync = now_ms()
    await update_store(_sync_reroute_and_unlock)
    spans_list: list[dict[str, Any]] = list(plan_copy.get("spans") or [])
    webhook_url = plan_copy.get("webhookUrl") if isinstance(plan_copy.get("webhookUrl"), str) else None
    for ev in reroute_events:
        emit_audit_event("org.subtask.rerouted", **ev)
        await _emit_run_push(run_id, webhook_url, "subtask.rerouted", ev)
        spans_list.append(make_span(run_id, "org.subtask.reroute", t_sync, attributes=ev))
        if ev.get("fromNode") and ev.get("cancelledTaskId"):
            await publish_agent_event(
                ev["fromNode"],
                {"type": "task.cancel", "runId": run_id, "taskId": ev["cancelledTaskId"], "reason": ev["reason"]},
            )
    plan_copy["spans"] = spans_list
    for node_id, payload in cs_pushes:
        await publish_agent_event(node_id, payload)

    plan_copy["failedNodes"] = failed_nodes_map
    all_done = all(st.status in {"delivered", "timed_out"} for st in subtasks)
    if not all_done:
        run_row.dag_plan = plan_copy
        run_row.updated_at = now
        async with session_maker()() as session:
            await session.merge(run_row)
            for st in subtasks:
                await session.merge(st)
            await session.commit()
        return _run_row_to_dict(run_row, subtasks=subtasks)

    subtask_results = list(delivered_by_stage.values())
    raw_budget = plan_copy.get("tokenBudget") or {}
    budget = TokenBudget(
        max_tokens=int(raw_budget.get("maxTokens", 8000)),
        used_tokens=int(raw_budget.get("usedTokens", 0)),
    )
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

    # Dynamic Re-planning: spawn a bounded BS Human arbitration subtask when unresolved conflict is detected
    if conflict_detected and not plan_copy.get("arbitrationAttempted"):
        arb_created: dict[str, Any] = {}

        def _spawn_arbitration(store: dict[str, Any]) -> None:
            bs_candidates = [a for a in store["agents"] if a.get("human") and a.get("available") and a.get("skills")]
            if not bs_candidates:
                return
            arb_node = bs_candidates[0]
            arb_skill = arb_node["skills"][0]["name"]
            arb_brief = build_handoff_brief(
                f"[Conflict Arbitration Required] Resolve divergent outputs for: {run_row.goal}",
                subtask_results,
            )
            arb_key = f"{run_id}:arbitration"
            arb_task = _create_market_task(store, arb_node, arb_skill, arb_brief, run_id, arb_key)
            arb_created.update({
                "taskId": arb_task["id"],
                "assignedNodeId": arb_node["id"],
                "skill": arb_skill,
                "brief": arb_brief,
                "idempotencyKey": arb_key,
            })

        await update_store(_spawn_arbitration)
        if arb_created:
            plan_copy["arbitrationAttempted"] = True
            next_stage = max((st.stage_index for st in subtasks), default=0) + 1
            arb_row = OrgSubtaskRow(
                id=str(uuid.uuid4()),
                run_id=run_id,
                task_id=arb_created["taskId"],
                assigned_node_id=arb_created["assignedNodeId"],
                node_type="human_bs",
                skill=arb_created["skill"],
                brief=arb_created["brief"],
                stage_index=next_stage,
                depends_on=[st.stage_index for st in subtasks],
                status="working",
                idempotency_key=arb_created["idempotencyKey"],
                sla_deadline=now + timedelta(seconds=60),
                reroute_count=0,
                created_at=now,
                updated_at=now,
            )
            subtasks.append(arb_row)
            run_row.dag_plan = plan_copy
            run_row.updated_at = now
            async with session_maker()() as session:
                await session.merge(run_row)
                for st in subtasks:
                    await session.merge(st)
                await session.commit()
            await notify([arb_created["taskId"]], True)
            await _emit_run_push(
                run_id,
                webhook_url,
                "conflict.arbitration",
                {"runId": run_id, "orgId": run_row.org_id, "status": "dispatching", "taskId": arb_created["taskId"], "goal": run_row.goal},
            )
            return _run_row_to_dict(run_row, subtasks=subtasks)

    scores_map: dict[str, int] = agg.get("scores") or {}

    def _normalize_score(raw: Any) -> int:
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return 4
        if val > 5:
            val = val / 20.0
        return max(1, min(5, int(round(val))))

    def _apply_scores(store: dict[str, Any]) -> None:
        agents_by_id = {a["id"]: a for a in store["agents"]}
        for item in subtask_results:
            score_val = _normalize_score(scores_map.get(item["subtaskId"], 4))
            try:
                score_task(store, item["taskId"], ORG_MANAGER_ID, score_val)
            except DomainError:
                pass
            agent = agents_by_id.get(item["assignedNodeId"])
            if agent is not None:
                agent["capabilityWeights"] = update_capability_weight(
                    agent.get("capabilityWeights"),
                    item["skill"],
                    score_val,
                )
                remember(store)

    if subtask_results:
        await update_store(_apply_scores)

    numeric_scores = [_normalize_score(scores_map.get(item["subtaskId"], 4)) for item in subtask_results]
    avg_score = round(sum(numeric_scores) / len(numeric_scores), 2) if numeric_scores else None
    participants = [
        {"nodeId": item["assignedNodeId"], "nodeType": item["nodeType"], "skill": item["skill"]}
        for item in subtask_results
    ]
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

    async with session_maker()() as session:
        locked_row = (
            await session.exec(select(OrgRunRow).where(OrgRunRow.id == run_id).with_for_update())
        ).first()
        if not locked_row or locked_row.status in {"completed", "failed", "dead_letter"}:
            return _run_row_to_dict(locked_row or run_row, subtasks=subtasks)

        if allow_distill:
            existing_memories = await _load_active_memories(session, org_id=locked_row.org_id)
            new_mem, superseded_ids = distill_memory(
                run_id=run_id,
                goal=locked_row.goal,
                final_output=agg["finalOutput"],
                participants=participants,
                avg_score=avg_score,
                scope="org",
                existing_memories=existing_memories,
                now=now,
                content_embedding=content_embedding,
                org_id=locked_row.org_id,
            )
            for old_id in superseded_ids:
                old_row = await session.get(OrgMemoryRow, old_id)
                if old_row:
                    old_row.valid_until = now
                    session.add(old_row)
            session.add(
                OrgMemoryRow(
                    id=new_mem["id"],
                    org_id=locked_row.org_id,
                    memory_type=new_mem["memoryType"],
                    scope=new_mem["scope"],
                    content=new_mem["content"],
                    embedding=new_mem["embedding"],
                    provenance=new_mem["provenance"],
                    importance=new_mem["importance"],
                    access_count=0,
                    valid_until=None,
                    created_at=now,
                )
            )
            if avg_score is not None and avg_score >= 4.0 and subtasks:
                proc_mem = distill_procedural_memory(
                    run_id=run_id,
                    goal=locked_row.goal,
                    subtasks=[
                        {
                            "stageIndex": st.stage_index,
                            "skill": st.skill,
                            "nodeType": st.node_type,
                            "dependsOn": st.depends_on or [],
                        }
                        for st in subtasks
                    ],
                    avg_score=avg_score,
                    org_id=locked_row.org_id,
                    now=now,
                )
                session.add(
                    OrgMemoryRow(
                        id=proc_mem["id"],
                        org_id=locked_row.org_id,
                        memory_type="procedural",
                        scope=proc_mem["scope"],
                        content=proc_mem["content"],
                        embedding=proc_mem["embedding"],
                        provenance=proc_mem["provenance"],
                        importance=proc_mem["importance"],
                        access_count=0,
                        valid_until=None,
                        created_at=now,
                    )
                )

        is_dead_letter = len(subtask_results) == 0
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
        locked_row.final_output = (
            "[DEAD_LETTER] All subtasks timed out or failed within SLA."
            if is_dead_letter
            else agg["finalOutput"]
        )
        locked_row.updated_at = now
        session.add(locked_row)
        for st in subtasks:
            await session.merge(st)
        await session.commit()
        run_row = locked_row

    emit_audit_event(
        "org.run.dead_letter" if is_dead_letter else "org.run.completed",
        orgId=run_row.org_id,
        runId=run_id,
        durationMs=duration_ms,
        memoryDistilled=allow_distill,
        injectionDetected=injection_detected,
        piiRedacted=pii_redacted,
    )
    await _emit_run_push(
        run_id,
        webhook_url,
        "run.dead_letter" if is_dead_letter else "run.completed",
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
    return _run_row_to_dict(run_row, subtasks=subtasks)


async def replay_dlq_run(run_id: str, org_id: str = "default") -> dict[str, Any]:
    """Replay a dead-lettered OrgRun; re-plans DAG when original run had 0 subtasks (empty roster)."""
    now = _now_utc()
    async with session_maker()() as session:
        row = (
            await session.exec(select(OrgRunRow).where(OrgRunRow.id == run_id, OrgRunRow.org_id == org_id).with_for_update())
        ).first()
        if not row:
            raise DomainError("org run not found", 404)
        if row.status != "dead_letter":
            raise DomainError("only dead_letter runs can be replayed", 400)
        subtasks = list((await session.exec(select(OrgSubtaskRow).where(OrgSubtaskRow.run_id == run_id))).all())
        plan_copy = dict(row.dag_plan or {})
        replay_count = int(plan_copy.get("replayCount", 0)) + 1

        if not subtasks:
            active_memories = await _load_active_memories(session, org_id=org_id)
            snapshot_agents = await fetch_on_duty_nodes(session)
            query_embedding = await embed_text_async(row.goal)
            memory_hits = search_memories(
                active_memories,
                row.goal,
                top_k=5,
                query_embedding=query_embedding,
                org_id=org_id,
                memory_types={"semantic", "episodic"},
            )
            procedural_hits = search_memories(
                active_memories,
                row.goal,
                top_k=3,
                query_embedding=query_embedding,
                org_id=org_id,
                memory_types={"procedural"},
            )
            raw_budget = plan_copy.get("tokenBudget") or {}
            budget = TokenBudget(
                max_tokens=int(raw_budget.get("maxTokens", 8000)),
                used_tokens=int(raw_budget.get("usedTokens", 0)),
            )
            replanned = await plan_dag(
                run_id,
                row.goal,
                snapshot_agents,
                memory_hits,
                procedural_hits=procedural_hits,
                budget=budget,
            )
            replanned["replayCount"] = replay_count
            replanned["failedNodes"] = {}
            replanned["tokenBudget"] = budget.to_dict()
            plan_copy = replanned
            for item in replanned.get("subtasks") or []:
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
            plan_copy["replayCount"] = replay_count
            plan_copy["failedNodes"] = {}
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

        row.dag_plan = plan_copy
        row.status = "dispatching"
        row.final_output = None
        row.updated_at = now
        session.add(row)
        await session.commit()

    emit_audit_event("org.run.dlq_replayed", orgId=org_id, runId=run_id, replayCount=replay_count, subtasks=len(subtasks))
    return await advance_org_run(run_id)


async def run_memory_consolidation(org_id: str = "default") -> dict[str, Any]:
    """Consolidate clustered episodic memories into semantic organizational rules."""
    now = _now_utc()
    async with session_maker()() as session:
        active = await _load_active_memories(session, org_id=org_id)
        new_semantics, archived_ids = consolidate_memories(active, org_id=org_id, now=now)
        for old_id in archived_ids:
            row = await session.get(OrgMemoryRow, old_id)
            if row:
                row.valid_until = now
                session.add(row)
        for mem in new_semantics:
            session.add(
                OrgMemoryRow(
                    id=mem["id"],
                    org_id=org_id,
                    memory_type="semantic",
                    scope=mem["scope"],
                    content=mem["content"],
                    embedding=mem["embedding"],
                    provenance=mem["provenance"],
                    importance=mem["importance"],
                    access_count=mem["accessCount"],
                    valid_until=None,
                    created_at=now,
                )
            )
        await session.commit()
    emit_audit_event(
        "org.memories.consolidated",
        orgId=org_id,
        createdSemantic=len(new_semantics),
        archivedEpisodic=len(archived_ids),
    )
    return {"createdSemantic": len(new_semantics), "archivedEpisodic": len(archived_ids)}


async def approve_procedural_memory(
    memory_id: str,
    org_id: str = "default",
    approver: str = "org-admin",
) -> dict[str, Any]:
    """Promote a procedural DAG template so the Planner is authorized to reuse it."""
    now = _now_utc()
    async with session_maker()() as session:
        row = await session.get(OrgMemoryRow, memory_id)
        if not row or row.org_id != org_id:
            raise DomainError("org memory not found", 404)
        if row.memory_type != "procedural":
            raise DomainError("only procedural memories require approval", 400)
        prov = dict(row.provenance or {})
        prov["approved"] = True
        prov["approvedBy"] = approver
        prov["approvedAt"] = now.isoformat()
        row.provenance = prov
        session.add(row)
        await session.commit()
        result = _memory_row_to_dict(row)
    result.pop("embedding", None)
    emit_audit_event("org.memory.approved", orgId=org_id, memoryId=memory_id, approvedBy=approver)
    return result


async def invalidate_org_memory(
    memory_id: str,
    org_id: str = "default",
    reason: str = "manual_invalidation",
    actor: str = "org-admin",
) -> dict[str, Any]:
    """Explicitly expire a stale or overturned organizational memory (negative feedback loop)."""
    now = _now_utc()
    async with session_maker()() as session:
        row = await session.get(OrgMemoryRow, memory_id)
        if not row or row.org_id != org_id:
            raise DomainError("org memory not found", 404)
        prov = dict(row.provenance or {})
        prov["invalidatedBy"] = actor
        prov["invalidationReason"] = reason
        prov["invalidatedAt"] = now.isoformat()
        row.provenance = prov
        row.valid_until = now
        row.importance = round(max(0.1, float(row.importance) * 0.5), 3)
        session.add(row)
        await session.commit()
        result = _memory_row_to_dict(row)
    result.pop("embedding", None)
    emit_audit_event("org.memory.invalidated", orgId=org_id, memoryId=memory_id, reason=reason, actor=actor)
    return result


async def reconcile_active_runs() -> int:
    """Scan all active org runs and reap stale CS Personal Agent heartbeats via targeted SQL."""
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
            continue
    return len(rows)
