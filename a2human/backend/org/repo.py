"""Indexed, targeted Postgres queries for A2Human Org (avoids full-table market scans)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import update
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from a2human.agent.memory import update_capability_weight
from a2human.backend.persistence.models import (
    AgentRow,
    OrgMemoryRow,
    OrgRunRow,
    SkillRow,
    TaskRow,
)


async def fetch_on_duty_nodes(session: AsyncSession) -> list[dict[str, Any]]:
    """Load available participants and their skills in roster order.

    Args:
        session: Caller-owned database session.

    Returns:
        Human and client-agent records available to the planner.
    """
    agents = (
        await session.exec(select(AgentRow).where(AgentRow.available.is_(True)).order_by(AgentRow.seq.asc()))
    ).all()
    if not agents:
        return []
    agent_ids = [a.id for a in agents]
    skills = (
        await session.exec(
            select(SkillRow)
            .where(SkillRow.agent_id.in_(agent_ids))
            .order_by(SkillRow.agent_id.asc(), SkillRow.position.asc())
        )
    ).all()
    by_agent: dict[str, list[dict[str, Any]]] = {}
    for sk in skills:
        by_agent.setdefault(sk.agent_id, []).append({
            "name": sk.name,
            "title": sk.title,
            "description": sk.description,
            "inputSchema": sk.input_schema,
            "outputSchema": sk.output_schema,
        })
    result: list[dict[str, Any]] = []
    for row in agents:
        if not (row.human or row.node_type == "agent_cs"):
            continue
        item: dict[str, Any] = {
            "id": row.id,
            "name": row.name,
            "bio": row.bio,
            "human": row.human,
            "available": row.available,
            "nodeType": row.node_type,
            "skills": by_agent.get(row.id, []),
            "createdAt": row.created_at.isoformat(),
        }
        if row.capability_weights is not None:
            item["capabilityWeights"] = row.capability_weights
        if row.last_heartbeat_at is not None:
            item["lastHeartbeatAt"] = row.last_heartbeat_at.isoformat()
        result.append(item)
    return result


async def fetch_tasks_by_ids(session: AsyncSession, task_ids: list[str]) -> dict[str, TaskRow]:
    """Fetch selected market tasks in one query.

    Args:
        session: Caller-owned database session.
        task_ids: Task identifiers to look up.

    Returns:
        Matching task rows keyed by ID. Missing IDs are omitted.
    """
    clean_ids = [tid for tid in task_ids if tid]
    if not clean_ids:
        return {}
    rows = (await session.exec(select(TaskRow).where(TaskRow.id.in_(clean_ids)))).all()
    return {row.id: row for row in rows}


async def reap_stale_cs_nodes_sql(
    session: AsyncSession,
    timeout_seconds: int = 45,
    now: datetime | None = None,
) -> list[str]:
    """Mark expired client agents offline in the caller's transaction.

    Args:
        session: Session responsible for committing the update.
        timeout_seconds: Maximum heartbeat age in seconds.
        now: Reference time, defaulting to UTC now.

    Returns:
        IDs of affected agents.
    """
    current = now or datetime.now(timezone.utc)
    cutoff = current - timedelta(seconds=timeout_seconds)
    stmt = (
        update(AgentRow)
        .where(
            AgentRow.node_type == "agent_cs",
            AgentRow.available.is_(True),
            (AgentRow.last_heartbeat_at.is_(None)) | (AgentRow.last_heartbeat_at < cutoff),
        )
        .values(available=False)
        .returning(AgentRow.id)
    )
    rows = (await session.exec(stmt)).all()
    return [str(r[0]) if hasattr(r, "__getitem__") and not isinstance(r, str) else str(r) for r in rows]


async def update_node_capability_sql(
    session: AsyncSession,
    agent_id: str,
    skill: str,
    score: int,
) -> dict[str, float] | None:
    """Lock a participant row and stage an updated skill weight.

    Args:
        session: Session responsible for committing the update.
        agent_id: Participant whose row to lock.
        skill: Skill being evaluated.
        score: Delivery score on the five-point scale.

    Returns:
        Updated weights or None when the participant does not exist.
    """
    row = (await session.exec(select(AgentRow).where(AgentRow.id == agent_id).with_for_update())).first()
    if not row:
        return None
    updated = update_capability_weight(row.capability_weights, skill, score)
    row.capability_weights = updated
    row.version += 1
    session.add(row)
    return updated


async def collect_org_db_stats(session: AsyncSession, org_id: str | None = None) -> dict[str, Any]:
    """Collect run, memory and roster statistics.

    Args:
        session: Caller-owned database session.
        org_id: Optional filter for runs and memories. Online node counts remain global.

    Returns:
        Counters for status, memory reuse, reroutes, filtering and online members.
    """
    run_stmt = select(OrgRunRow)
    mem_stmt = select(OrgMemoryRow).where(OrgMemoryRow.valid_until.is_(None))
    if org_id is not None:
        run_stmt = run_stmt.where(OrgRunRow.org_id == org_id)
        mem_stmt = mem_stmt.where(OrgMemoryRow.org_id == org_id)

    runs = (await session.exec(run_stmt)).all()
    memories = (await session.exec(mem_stmt)).all()
    agents = (await session.exec(select(AgentRow).where(AgentRow.available.is_(True)))).all()

    status_counts: dict[str, int] = {"dispatching": 0, "completed": 0, "dead_letter": 0, "failed": 0}
    memory_contained = 0
    total_reroutes = 0
    injections_blocked = 0
    pii_redacted = 0

    for r in runs:
        status_counts[r.status] = status_counts.get(r.status, 0) + 1
        metrics = (r.dag_plan or {}).get("metrics") or {}
        if metrics.get("memoryContained"):
            memory_contained += 1
        total_reroutes += int(metrics.get("totalReroutes") or 0)
        if metrics.get("injectionDetected"):
            injections_blocked += 1
        pii_redacted += int(metrics.get("piiRedacted") or 0)

    bs_online = sum(1 for a in agents if a.human)
    cs_online = sum(1 for a in agents if a.node_type == "agent_cs")

    return {
        "runsByStatus": status_counts,
        "activeMemories": len(memories),
        "memoryContainedTotal": memory_contained,
        "reroutesTotal": total_reroutes,
        "injectionsBlockedTotal": injections_blocked,
        "piiRedactedTotal": pii_redacted,
        "activeNodes": {"human_bs": bs_online, "agent_cs": cs_online},
    }
