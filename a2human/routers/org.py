"""HTTP endpoints for the Hybrid Human-Agent Organization (A2Human Org)."""

from __future__ import annotations

import json

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, Response
from sqlmodel import select

from a2human.domain.rules import DomainError, expire_scores, present_agent
from a2human.org.guardrails import authorize_request
from a2human.org.manager import (
    _memory_row_to_dict,
    _run_row_to_dict,
    advance_org_run,
    replay_dlq_run,
    run_memory_consolidation,
    start_org_run,
)
from a2human.org.metrics import render_prometheus_metrics
from a2human.org.repo import collect_org_db_stats
from a2human.persistence.db import session_maker
from a2human.persistence.models import OrgMemoryRow, OrgRunRow, OrgSubtaskRow
from a2human.persistence.store import commit_store
from a2human.routers.common import domain_response, json_response, read_body

router = APIRouter(prefix="/api/org")


def _extract_auth(request: Request) -> tuple[bool, str]:
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else request.headers.get("x-api-key")
    org_id = request.headers.get("x-org-id")
    return authorize_request(token, org_id)


@router.post("/runs")
async def create_org_run(request: Request) -> Response:
    ok, org_id = _extract_auth(request)
    if not ok:
        return json_response({"error": "unauthorized"}, 401)
    try:
        body = await read_body(request)
        goal = body.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            return json_response({"error": "goal is required"}, 400)
        caller_id = body.get("callerId") if isinstance(body.get("callerId"), str) else "external-caller"
        skills = body.get("skills") if isinstance(body.get("skills"), list) else None
        max_tokens = int(body.get("maxTokens")) if isinstance(body.get("maxTokens"), int) and body["maxTokens"] > 0 else 8000
        result = await start_org_run(
            goal.strip(),
            caller_id=caller_id,
            requested_skills=skills,
            org_id=org_id,
            max_tokens=max_tokens,
        )
        return json_response(result, 201)
    except (DomainError, json.JSONDecodeError) as error:
        return domain_response(error)


@router.get("/runs")
async def list_org_runs(request: Request) -> Response:
    ok, org_id = _extract_auth(request)
    if not ok:
        return json_response({"error": "unauthorized"}, 401)
    async with session_maker()() as session:
        rows = (
            await session.exec(
                select(OrgRunRow).where(OrgRunRow.org_id == org_id).order_by(OrgRunRow.created_at.desc()).limit(50)
            )
        ).all()
    return json_response([_run_row_to_dict(row) for row in rows])


@router.get("/dlq")
async def list_org_dlq(request: Request) -> Response:
    ok, org_id = _extract_auth(request)
    if not ok:
        return json_response({"error": "unauthorized"}, 401)
    async with session_maker()() as session:
        rows = (
            await session.exec(
                select(OrgRunRow)
                .where(OrgRunRow.org_id == org_id, OrgRunRow.status == "dead_letter")
                .order_by(OrgRunRow.created_at.desc())
                .limit(50)
            )
        ).all()
    return json_response([_run_row_to_dict(row) for row in rows])


@router.post("/dlq/{run_id}/replay")
async def post_replay_dlq_run(run_id: str, request: Request) -> Response:
    ok, org_id = _extract_auth(request)
    if not ok:
        return json_response({"error": "unauthorized"}, 401)
    try:
        result = await replay_dlq_run(run_id, org_id=org_id)
        return json_response(result)
    except DomainError as error:
        return domain_response(error)


@router.get("/metrics")
async def get_org_metrics(request: Request, format: str = "prometheus") -> Response:
    ok, org_id = _extract_auth(request)
    if not ok:
        return json_response({"error": "unauthorized"}, 401)
    async with session_maker()() as session:
        stats = await collect_org_db_stats(session, org_id=org_id)
    if format == "json":
        return json_response(stats)
    return PlainTextResponse(render_prometheus_metrics(stats), media_type="text/plain; version=0.0.4; charset=utf-8")


@router.get("/runs/{run_id}")
async def get_org_run(run_id: str, request: Request) -> Response:
    ok, org_id = _extract_auth(request)
    if not ok:
        return json_response({"error": "unauthorized"}, 401)
    async with session_maker()() as session:
        row = await session.get(OrgRunRow, run_id)
        if not row or row.org_id != org_id:
            return json_response({"error": "org run not found"}, 404)
        subtasks = list((await session.exec(select(OrgSubtaskRow).where(OrgSubtaskRow.run_id == run_id))).all())
    return json_response(_run_row_to_dict(row, subtasks=subtasks))


@router.post("/runs/{run_id}/advance")
async def post_advance_org_run(run_id: str, request: Request) -> Response:
    ok, org_id = _extract_auth(request)
    if not ok:
        return json_response({"error": "unauthorized"}, 401)
    async with session_maker()() as session:
        row = await session.get(OrgRunRow, run_id)
        if not row or row.org_id != org_id:
            return json_response({"error": "org run not found"}, 404)
    try:
        result = await advance_org_run(run_id)
        return json_response(result)
    except DomainError as error:
        return domain_response(error)


@router.get("/memories")
async def list_org_memories(request: Request, include_expired: bool = False) -> Response:
    ok, org_id = _extract_auth(request)
    if not ok:
        return json_response({"error": "unauthorized"}, 401)
    async with session_maker()() as session:
        stmt = select(OrgMemoryRow).where(OrgMemoryRow.org_id == org_id).order_by(OrgMemoryRow.created_at.desc()).limit(100)
        if not include_expired:
            stmt = stmt.where(OrgMemoryRow.valid_until.is_(None))
        rows = (await session.exec(stmt)).all()
    items = []
    for row in rows:
        data = _memory_row_to_dict(row)
        data.pop("embedding", None)
        items.append(data)
    return json_response(items)


@router.post("/memories/consolidate")
async def post_consolidate_memories(request: Request) -> Response:
    ok, org_id = _extract_auth(request)
    if not ok:
        return json_response({"error": "unauthorized"}, 401)
    result = await run_memory_consolidation(org_id=org_id)
    return json_response(result)


@router.get("/roster")
async def list_org_roster(request: Request) -> Response:
    ok, _org_id = _extract_auth(request)
    if not ok:
        return json_response({"error": "unauthorized"}, 401)
    store = await commit_store(expire_scores)
    members = [
        present_agent(store, agent)
        for agent in store["agents"]
        if agent.get("human") or agent.get("nodeType") == "agent_cs"
    ]
    return json_response(members)
