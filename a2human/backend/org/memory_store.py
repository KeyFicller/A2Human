"""Database-backed organizational memory lifecycle service (SQLModel + Postgres)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from a2human.agent.memory import (
    consolidate_memories,
    distill_memory,
    distill_procedural_memory,
)
from a2human.backend.domain.rules import DomainError
from a2human.backend.org.access import emit_audit_event
from a2human.backend.org.serializers import memory_row_to_dict
from a2human.backend.persistence.db import session_maker
from a2human.backend.persistence.models import OrgMemoryRow, OrgSubtaskRow


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


async def load_active_memories(session: AsyncSession, org_id: str = "default") -> list[dict[str, Any]]:
    """Read memory records that have no expiration timestamp.

    Args:
        session: Caller-owned database session.
        org_id: Organization whose records to load.

    Returns:
        Serialized records for the requested organization.
    """
    rows = (
        await session.exec(
            select(OrgMemoryRow).where(OrgMemoryRow.valid_until.is_(None), OrgMemoryRow.org_id == org_id)
        )
    ).all()
    return [memory_row_to_dict(r) for r in rows]


async def reinforce_memory_hits(hit_ids: list[str]) -> None:
    """Record access to the memories selected for planning.

    Args:
        hit_ids: Memory identifiers whose access counts should increase.
    """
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
    """Stage new memories and expire superseded records in the caller's transaction.

    Args:
        session: Session committed by the caller together with the run outcome.
        run_id: Run used for provenance.
        org_id: Owner of the memory records.
        goal: Original objective.
        final_output: Aggregated result to retain.
        participants: Contributors to record in provenance.
        avg_score: Mean score. A score of at least four allows template creation when
            steps exist.
        subtasks: Executed stages used to build the template.
        content_embedding: Precomputed vector or None for local embedding.
        now: Timestamp for new records and superseded records.
    """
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
    """Merge related episodes and commit the resulting records.

    Args:
        org_id: Organization whose active memories to consolidate.

    Returns:
        Counts of semantic records created and episodes archived.
    """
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
    """Approve a workflow template for future planning.

    Args:
        memory_id: Template identifier.
        org_id: Organization that owns the template.
        approver: Reviewer identity recorded in provenance.

    Returns:
        The updated memory representation.

    Raises:
        DomainError: The memory is missing or is not a procedural template.
    """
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
    """Expire a memory and record the reason for withdrawal.

    Args:
        memory_id: Record to invalidate.
        org_id: Organization that owns the record.
        reason: Explanation retained for audit.
        actor: Identity making the change.

    Returns:
        The updated memory representation.

    Raises:
        DomainError: The organization has no matching memory.
    """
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
