"""HTTP & SSE endpoints for the Hybrid Human-Agent Organization (A2Human Org)."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response, StreamingResponse
from sqlmodel import select

from a2human.agent.tracing import build_trace_report
from a2human.backend.domain.rules import DomainError, expire_scores, present_agent
from a2human.backend.org.access import authorize_request
from a2human.backend.org.audit import build_audit_dossier
from a2human.backend.org.manager import (
    advance_org_run,
    approve_procedural_memory,
    get_graph_topologies,
    invalidate_org_memory,
    replay_dlq_run,
    run_memory_consolidation,
    start_org_run,
)
from a2human.backend.org.metrics import render_prometheus_metrics
from a2human.backend.org.repo import collect_org_db_stats
from a2human.backend.org.serializers import memory_row_to_dict, run_row_to_dict
from a2human.backend.persistence.bus import subscribe_org_run_events
from a2human.backend.persistence.db import session_maker
from a2human.backend.persistence.models import OrgMemoryRow, OrgRunRow, OrgSubtaskRow
from a2human.backend.persistence.store import commit_store
from a2human.backend.routers.common import domain_response, json_response, read_body

router = APIRouter(prefix="/api/org")


def require_org_id(request: Request) -> str:
    """FastAPI dependency enforcing optional multi-tenant Bearer/API-key auth."""
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else request.headers.get("x-api-key")
    ok, org_id = authorize_request(token, request.headers.get("x-org-id"))
    if not ok:
        raise HTTPException(status_code=401, detail="unauthorized")
    return org_id


async def _load_tenant_run(run_id: str, org_id: str) -> dict[str, Any] | None:
    async with session_maker()() as session:
        row = await session.get(OrgRunRow, run_id)
        if not row or row.org_id != org_id:
            return None
        subtasks = list((await session.exec(select(OrgSubtaskRow).where(OrgSubtaskRow.run_id == run_id))).all())
    return run_row_to_dict(row, subtasks=subtasks)


@router.post("/runs")
async def create_org_run(request: Request, org_id: str = Depends(require_org_id)) -> Response:
    try:
        body = await read_body(request)
        goal = body.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            return json_response({"error": "goal is required"}, 400)
        caller_id = body.get("callerId") if isinstance(body.get("callerId"), str) else "external-caller"
        skills = body.get("skills") if isinstance(body.get("skills"), list) else None
        max_tokens = int(body["maxTokens"]) if isinstance(body.get("maxTokens"), int) and body["maxTokens"] > 0 else 8000
        webhook_url = body.get("webhookUrl").strip() if isinstance(body.get("webhookUrl"), str) and body["webhookUrl"].strip() else None
        result = await start_org_run(
            goal.strip(),
            caller_id=caller_id,
            requested_skills=skills,
            org_id=org_id,
            max_tokens=max_tokens,
            webhook_url=webhook_url,
        )
        return json_response(result, 201)
    except (DomainError, json.JSONDecodeError) as error:
        return domain_response(error)


@router.get("/runs")
async def list_org_runs(org_id: str = Depends(require_org_id)) -> Response:
    async with session_maker()() as session:
        rows = (
            await session.exec(
                select(OrgRunRow).where(OrgRunRow.org_id == org_id).order_by(OrgRunRow.created_at.desc()).limit(50)
            )
        ).all()
    return json_response([run_row_to_dict(row) for row in rows])


@router.get("/runs/{run_id}")
async def get_org_run(run_id: str, org_id: str = Depends(require_org_id)) -> Response:
    run = await _load_tenant_run(run_id, org_id)
    return json_response(run) if run else json_response({"error": "org run not found"}, 404)


@router.get("/runs/{run_id}/audit")
async def get_org_run_audit(run_id: str, org_id: str = Depends(require_org_id)) -> Response:
    run = await _load_tenant_run(run_id, org_id)
    return json_response(build_audit_dossier(run)) if run else json_response({"error": "org run not found"}, 404)


@router.get("/runs/{run_id}/trace")
async def get_org_run_trace(run_id: str, org_id: str = Depends(require_org_id)) -> Response:
    run = await _load_tenant_run(run_id, org_id)
    return json_response(build_trace_report(run)) if run else json_response({"error": "org run not found"}, 404)


@router.get("/runs/{run_id}/events")
async def stream_org_run_events(run_id: str, request: Request, org_id: str = Depends(require_org_id)) -> Response:
    snapshot = await _load_tenant_run(run_id, org_id)
    if not snapshot:
        return json_response({"error": "org run not found"}, 404)

    async def _event_stream():
        yield f"event: run.snapshot\ndata: {json.dumps(snapshot, ensure_ascii=False)}\n\n"
        if snapshot["status"] in {"completed", "failed", "dead_letter"}:
            return
        async for raw in subscribe_org_run_events(run_id, heartbeat_seconds=10.0):
            if await request.is_disconnected():
                break
            if raw is None:
                yield ": keepalive\n\n"
                continue
            try:
                parsed = json.loads(raw)
                ev_type = parsed.get("event", "message")
                ev_data = json.dumps(parsed.get("data", {}), ensure_ascii=False)
            except json.JSONDecodeError:
                ev_type, ev_data = "message", raw
            yield f"event: {ev_type}\ndata: {ev_data}\n\n"
            if ev_type in {"run.completed", "run.dead_letter"}:
                break

    return StreamingResponse(_event_stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@router.post("/runs/{run_id}/advance")
async def post_advance_org_run(run_id: str, org_id: str = Depends(require_org_id)) -> Response:
    if not await _load_tenant_run(run_id, org_id):
        return json_response({"error": "org run not found"}, 404)
    try:
        return json_response(await advance_org_run(run_id))
    except DomainError as error:
        return domain_response(error)


@router.get("/dlq")
async def list_org_dlq(org_id: str = Depends(require_org_id)) -> Response:
    async with session_maker()() as session:
        rows = (
            await session.exec(
                select(OrgRunRow)
                .where(OrgRunRow.org_id == org_id, OrgRunRow.status == "dead_letter")
                .order_by(OrgRunRow.created_at.desc())
                .limit(50)
            )
        ).all()
    return json_response([run_row_to_dict(row) for row in rows])


@router.post("/dlq/{run_id}/replay")
async def post_replay_dlq_run(run_id: str, org_id: str = Depends(require_org_id)) -> Response:
    try:
        return json_response(await replay_dlq_run(run_id, org_id=org_id))
    except DomainError as error:
        return domain_response(error)


@router.get("/metrics")
async def get_org_metrics(format: str = "prometheus", org_id: str = Depends(require_org_id)) -> Response:
    async with session_maker()() as session:
        stats = await collect_org_db_stats(session, org_id=org_id)
    if format == "json":
        return json_response(stats)
    return PlainTextResponse(render_prometheus_metrics(stats), media_type="text/plain; version=0.0.4; charset=utf-8")


@router.get("/memories")
async def list_org_memories(include_expired: bool = False, org_id: str = Depends(require_org_id)) -> Response:
    async with session_maker()() as session:
        stmt = select(OrgMemoryRow).where(OrgMemoryRow.org_id == org_id).order_by(OrgMemoryRow.created_at.desc()).limit(100)
        if not include_expired:
            stmt = stmt.where(OrgMemoryRow.valid_until.is_(None))
        rows = (await session.exec(stmt)).all()
    items = []
    for row in rows:
        data = memory_row_to_dict(row)
        data.pop("embedding", None)
        items.append(data)
    return json_response(items)


@router.post("/memories/consolidate")
async def post_consolidate_memories(org_id: str = Depends(require_org_id)) -> Response:
    return json_response(await run_memory_consolidation(org_id=org_id))


@router.post("/memories/{memory_id}/approve")
async def post_approve_memory(memory_id: str, request: Request, org_id: str = Depends(require_org_id)) -> Response:
    try:
        body = await read_body(request)
        approver = body.get("approver").strip() if isinstance(body.get("approver"), str) and body["approver"].strip() else "org-admin"
        return json_response(await approve_procedural_memory(memory_id, org_id=org_id, approver=approver))
    except (DomainError, json.JSONDecodeError) as error:
        return domain_response(error)


@router.post("/memories/{memory_id}/invalidate")
async def post_invalidate_memory(memory_id: str, request: Request, org_id: str = Depends(require_org_id)) -> Response:
    try:
        body = await read_body(request)
        reason = body.get("reason").strip() if isinstance(body.get("reason"), str) and body["reason"].strip() else "manual_invalidation"
        actor = body.get("actor").strip() if isinstance(body.get("actor"), str) and body["actor"].strip() else "org-admin"
        return json_response(await invalidate_org_memory(memory_id, org_id=org_id, reason=reason, actor=actor))
    except (DomainError, json.JSONDecodeError) as error:
        return domain_response(error)


@router.get("/roster")
async def list_org_roster(_org_id: str = Depends(require_org_id)) -> Response:
    store = await commit_store(expire_scores)
    members = [
        present_agent(store, agent)
        for agent in store["agents"]
        if agent.get("human") or agent.get("nodeType") == "agent_cs"
    ]
    return json_response(members)


@router.get("/graph")
async def get_org_graph(_org_id: str = Depends(require_org_id)) -> Response:
    return json_response(get_graph_topologies())
