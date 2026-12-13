"""Indexed, targeted Postgres queries for A2Human Org (avoids full-table market scans)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import update
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from a2human.org.memory.engine import update_capability_weight
from a2human.persistence.models import AgentRow, OrgMemoryRow, OrgRunRow, OrgSubtaskRow, SkillRow, TaskRow


async def fetch_on_duty_nodes(session: AsyncSession) -> list[dict[str, Any]]:
    """Load only currently available BS/CS nodes and their skills (O(on-duty), not O(history))."""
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
    """Load only the specific TaskRows referenced by an OrgRun."""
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
    """Single indexed SQL UPDATE to evict stale CS Personal Agents without full-table load."""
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
    """Row-locked EMA capability weight update on a single AgentRow."""
    row = (await session.exec(select(AgentRow).where(AgentRow.id == agent_id).with_for_update())).first()
    if not row:
        return None
    updated = update_capability_weight(row.capability_weights, skill, score)
    row.capability_weights = updated
    row.version += 1
    session.add(row)
    return updated


async def collect_org_db_stats(session: AsyncSession, org_id: str | None = None) -> dict[str, Any]:
    """Aggregate live operational metrics for Prometheus / Grafana exposition."""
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
