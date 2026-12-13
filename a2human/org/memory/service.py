"""Database-backed organizational memory lifecycle service (SQLModel + Postgres)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from a2human.domain.rules import DomainError
from a2human.org.governance.guardrails import emit_audit_event
from a2human.org.memory.engine import (
    consolidate_memories,
    distill_memory,
    distill_procedural_memory,
)
from a2human.org.runtime.serializers import memory_row_to_dict
from a2human.persistence.db import session_maker
from a2human.persistence.models import OrgMemoryRow, OrgSubtaskRow


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


async def load_active_memories(session: AsyncSession, org_id: str = "default") -> list[dict[str, Any]]:
    rows = (
        await session.exec(
            select(OrgMemoryRow).where(OrgMemoryRow.valid_until.is_(None), OrgMemoryRow.org_id == org_id)
        )
    ).all()
    return [memory_row_to_dict(r) for r in rows]


async def reinforce_memory_hits(hit_ids: list[str]) -> None:
    if not hit_ids:
        return
    async with session_maker()() as session:
        for mid in hit_ids:
            row = await session.get(OrgMemoryRow, mid)
            if row:
                row.access_count += 1
                session.add(row)
        await session.commit()


async def persist_distilled_memories(
    session: AsyncSession,
    *,
    run_id: str,
    org_id: str,
    goal: str,
    final_output: str,
    participants: list[dict[str, Any]],
    avg_score: float | None,
    subtasks: list[OrgSubtaskRow],
    content_embedding: list[float] | None,
    now: datetime,
) -> None:
    """Persist distilled semantic consensus (closing superseded rows) and procedural DAG template."""
    existing = await load_active_memories(session, org_id=org_id)
    new_mem, superseded_ids = distill_memory(
        run_id=run_id,
        goal=goal,
        final_output=final_output,
        participants=participants,
        avg_score=avg_score,
        scope="org",
        existing_memories=existing,
        now=now,
        content_embedding=content_embedding,
        org_id=org_id,
    )
    for old_id in superseded_ids:
        old_row = await session.get(OrgMemoryRow, old_id)
        if old_row:
            old_row.valid_until = now
            session.add(old_row)

    session.add(
        OrgMemoryRow(
            id=new_mem["id"],
            org_id=org_id,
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
        proc = distill_procedural_memory(
            run_id=run_id,
            goal=goal,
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
            org_id=org_id,
            now=now,
        )
        session.add(
            OrgMemoryRow(
                id=proc["id"],
                org_id=org_id,
                memory_type="procedural",
                scope=proc["scope"],
                content=proc["content"],
                embedding=proc["embedding"],
                provenance=proc["provenance"],
                importance=proc["importance"],
                access_count=0,
                valid_until=None,
                created_at=now,
            )
        )


async def run_memory_consolidation(org_id: str = "default") -> dict[str, Any]:
    """Consolidate clustered episodic memories into semantic organizational rules."""
    now = _now_utc()
    async with session_maker()() as session:
        active = await load_active_memories(session, org_id=org_id)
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
        result = memory_row_to_dict(row)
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
        result = memory_row_to_dict(row)
    result.pop("embedding", None)
    emit_audit_event("org.memory.invalidated", orgId=org_id, memoryId=memory_id, reason=reason, actor=actor)
    return result
