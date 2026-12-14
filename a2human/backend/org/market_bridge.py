"""Bridge between Org Manager orchestration and the underlying A2Human market store.

All mutations that touch ``store["agents"]`` / ``store["tasks"]`` live here as small,
flat, testable functions rather than giant nested closures inside ``manager.py``.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from a2human.agent.memory import update_capability_weight
from a2human.agent.planner import build_handoff_brief
from a2human.backend.domain.dispatch import route_dispatch
from a2human.backend.domain.rules import DomainError, now_iso, remember, score_task
from a2human.backend.org.serializers import normalize_score
from a2human.backend.persistence.models import OrgSubtaskRow

ORG_MANAGER_ID = "org-manager-agent"
ORG_MANAGER_NAME = "Org Manager Agent"


def ensure_manager_agent(store: dict[str, Any]) -> dict[str, Any]:
    """Find or register the service identity used to post tasks.

    Args:
        store: Mutable market state.

    Returns:
        The existing or newly created manager entry.
    """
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


def create_market_task(
    store: dict[str, Any],
    node: dict[str, Any],
    skill: str,
    brief: str,
    run_id: str,
    idempotency_key: str,
) -> dict[str, Any]:
    """Create a working task or return an earlier dispatch with the same key.

    Args:
        store: Mutable market state.
        node: Selected participant record.
        skill: Skill assigned to the participant.
        brief: Instructions shown to the participant.
        run_id: Run identifier used as the task context.
        idempotency_key: Stable message ID shared by retries of the same dispatch.

    Returns:
        The existing task when the key matches, otherwise the newly inserted task.
    """
    existing = next((t for t in store["tasks"] if t.get("a2aMessageId") == idempotency_key), None)
    if existing:
        return existing
    ensure_manager_agent(store)
    ts = now_iso()
    task = {
        "id": str(uuid.uuid4()),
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


def _node_type(node: dict[str, Any]) -> str:
    return node.get("nodeType") or ("human_bs" if node.get("human") else "agent_cs")


def _assign_frame(run_id: str, task_id: str, skill: str, brief: str, idempotency_key: str) -> dict[str, Any]:
    return {
        "type": "task.assign",
        "runId": run_id,
        "taskId": task_id,
        "skill": skill,
        "brief": brief,
        "idempotencyKey": idempotency_key,
    }


def _pick_node(store: dict[str, Any], skill: str, preferred_type: str | None) -> dict[str, Any]:
    node_types = {preferred_type} if preferred_type in {"human_bs", "agent_cs"} else None
    try:
        return route_dispatch(store, skill, ORG_MANAGER_NAME, None, node_types=node_types)
    except DomainError:
        return route_dispatch(store, skill, ORG_MANAGER_NAME, None)


def fanout_initial_stages(
    store: dict[str, Any],
    run_id: str,
    planned_subtasks: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[tuple[str, dict[str, Any]]]]:
    """Start independent tasks and block steps with unresolved dependencies.

    Args:
        store: Mutable market state.
        run_id: Run that owns the assignments.
        planned_subtasks: Verified steps with dependency indices and dispatch keys.

    Returns:
        Stage records and outbound pairs of client IDs and assignment frames.

    Raises:
        DomainError: No eligible participant can take a ready step.
    """
    entries: list[dict[str, Any]] = []
    cs_pushes: list[tuple[str, dict[str, Any]]] = []

    for item in planned_subtasks:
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

        node = _pick_node(store, item["skill"], preferred)
        task = create_market_task(store, node, item["skill"], item["brief"], run_id, item["idempotencyKey"])
        ntype = _node_type(node)
        entries.append({
            "subtaskId": str(uuid.uuid4()),
            "taskId": task["id"],
            "assignedNodeId": node["id"],
            "nodeType": ntype,
            "skill": item["skill"],
            "brief": item["brief"],
            "stageIndex": item["index"],
            "dependsOn": [],
            "status": "working",
            "idempotencyKey": item["idempotencyKey"],
            "slaSeconds": item["slaSeconds"],
        })
        if ntype == "agent_cs":
            cs_pushes.append((node["id"], _assign_frame(run_id, task["id"], item["skill"], item["brief"], item["idempotencyKey"])))

    return entries, cs_pushes


def sync_reroute_and_unlock(
    store: dict[str, Any],
    run_id: str,
    goal: str,
    subtasks: list[OrgSubtaskRow],
    failed_nodes_map: dict[str, list[str]],
    now: datetime,
    max_reroutes: int,
) -> tuple[dict[int, dict[str, Any]], list[dict[str, Any]], list[tuple[str, dict[str, Any]]]]:
    """Advance task assignments in place after a delivery or timeout.

    Args:
        store: Mutable market state.
        run_id: Run that owns the assignments.
        goal: Fallback instructions if the original brief is missing.
        subtasks: Rows whose status, deadlines and assignments may change.
        failed_nodes_map: Mutable mapping from subtask IDs to previously failed node
            IDs.
        now: Timezone-aware instant used to check and renew deadlines.
        max_reroutes: Maximum replacement attempts per subtask.

    Returns:
        Deliveries by stage, reroute events and client assignment frames. A timed-out
        dependency releases its successor with a warning.
    """
    tasks_by_id = {t["id"]: t for t in store["tasks"]}
    agents_by_id = {a["id"]: a for a in store["agents"]}
    delivered_by_stage: dict[int, dict[str, Any]] = {}
    reroute_events: list[dict[str, Any]] = []
    cs_pushes: list[tuple[str, dict[str, Any]]] = []

    # Step 1: Collect delivered artifacts & failover offline/expired working subtasks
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
        if st.status != "working" or not (node_offline or sla_expired):
            continue

        failed_list = failed_nodes_map.setdefault(st.id, [])
        if st.assigned_node_id and st.assigned_node_id not in failed_list:
            failed_list.append(st.assigned_node_id)

        if st.reroute_count >= max_reroutes:
            st.status = "timed_out"
            st.updated_at = now
            continue

        try:
            replacement = route_dispatch(
                store, st.skill, ORG_MANAGER_NAME, None, exclude_ids=set(failed_list),
                node_types={"human_bs"} if st.idempotency_key.endswith(":arbitration") else None,
            )
        except DomainError:
            st.status = "timed_out"
            st.updated_at = now
            continue

        prev_node_id = st.assigned_node_id
        new_key = f"{st.idempotency_key}:r{st.reroute_count + 1}"
        brief = task["brief"] if task else (st.brief or goal)
        new_task = create_market_task(store, replacement, st.skill, brief, run_id, new_key)
        st.task_id = new_task["id"]
        st.assigned_node_id = replacement["id"]
        st.node_type = _node_type(replacement)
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
            cs_pushes.append((replacement["id"], _assign_frame(run_id, new_task["id"], st.skill, brief, new_key)))

    # Step 2: Unlock blocked downstream DAG stages whose upstream dependencies have settled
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
        handoff_brief = build_handoff_brief(st.brief or goal, upstream_results, failed_upstream=failed_upstream)
        try:
            node = _pick_node(store, st.skill, st.node_type)
        except DomainError:
            st.status = "timed_out"
            st.updated_at = now
            continue
        new_task = create_market_task(store, node, st.skill, handoff_brief, run_id, st.idempotency_key)
        st.task_id = new_task["id"]
        st.assigned_node_id = node["id"]
        st.node_type = _node_type(node)
        st.brief = handoff_brief
        st.status = "working"
        st.sla_deadline = now + timedelta(seconds=30 if st.node_type == "agent_cs" else 60)
        st.updated_at = now
        if st.node_type == "agent_cs":
            cs_pushes.append((node["id"], _assign_frame(run_id, new_task["id"], st.skill, handoff_brief, st.idempotency_key)))

    return delivered_by_stage, reroute_events, cs_pushes


def spawn_conflict_arbitration(
    store: dict[str, Any],
    run_id: str,
    goal: str,
    subtask_results: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Create a human arbitration task for conflicting verdicts.

    Args:
        store: Mutable market state.
        run_id: Identifier used to deduplicate arbitration requests.
        goal: Objective under review.
        subtask_results: Delivered evidence to include in the review brief.

    Returns:
        Assignment details or None when no human with a skill is available.
    """
    bs_candidates = [a for a in store["agents"] if a.get("human") and a.get("available") and a.get("skills")]
    if not bs_candidates:
        return None
    arb_node = bs_candidates[0]
    arb_skill = arb_node["skills"][0]["name"]
    arb_brief = build_handoff_brief(
        f"[Conflict Arbitration Required] Resolve divergent outputs for: {goal}",
        subtask_results,
    )
    arb_key = f"{run_id}:arbitration"
    arb_task = create_market_task(store, arb_node, arb_skill, arb_brief, run_id, arb_key)
    return {
        "taskId": arb_task["id"],
        "assignedNodeId": arb_node["id"],
        "skill": arb_skill,
        "brief": arb_brief,
        "idempotencyKey": arb_key,
    }


def apply_subtask_scores(
    store: dict[str, Any],
    subtask_results: list[dict[str, Any]],
    scores_map: dict[str, Any],
) -> None:
    """Record delivery scores and update participant skill weights.

    Args:
        store: Mutable market state.
        subtask_results: Delivered tasks and their assigned nodes.
        scores_map: Scores keyed by subtask ID. Missing entries default to four.
    """
    agents_by_id = {a["id"]: a for a in store["agents"]}
    for item in subtask_results:
        score_val = normalize_score(scores_map.get(item["subtaskId"], 4))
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


def reap_stale_cs_agents(
    store: dict[str, Any],
    timeout_seconds: int = 45,
    now: datetime | None = None,
) -> list[str]:
    """Mark agents with missing, invalid or expired heartbeats offline.

    Args:
        store: Market state whose availability flags may change.
        timeout_seconds: Maximum heartbeat age in seconds.
        now: Reference time, defaulting to UTC now.

    Returns:
        IDs of the agents taken offline.
    """
    current = now or datetime.now(timezone.utc)
    cutoff = current - timedelta(seconds=timeout_seconds)
    reaped: list[str] = []
    for agent in store["agents"]:
        if agent.get("nodeType") != "agent_cs" or not agent.get("available"):
            continue
        raw_hb = agent.get("lastHeartbeatAt")
        if not isinstance(raw_hb, str):
            agent["available"] = False
            reaped.append(agent["id"])
            continue
        try:
            hb = datetime.fromisoformat(raw_hb)
            if hb.tzinfo is None:
                hb = hb.replace(tzinfo=timezone.utc)
        except ValueError:
            agent["available"] = False
            reaped.append(agent["id"])
            continue
        if hb < cutoff:
            agent["available"] = False
            reaped.append(agent["id"])
    return reaped
