"""A2A agent discovery and JSON-RPC endpoints."""

from fastapi import APIRouter, Request
from fastapi.responses import Response

from a2human.backend.domain.rules import expire_scores
from a2human.backend.persistence.bus import cached_card, store_card
from a2human.backend.persistence.store import commit_store, read_store, update_store
from a2human.backend.protocols.a2a import dispatch_a2a, rpc_error
from a2human.backend.protocols.card import dispatcher_card, to_agent_card
from a2human.backend.routers.common import PARSE_ERROR, json_response, read_rpc
from a2human.i18n.copy import wire
from a2human.utils.jsonutil import dumps

router = APIRouter()


def _request_origin(request: Request) -> str:
    pinned = request.headers.get("x-a2human-origin")
    if pinned:
        return pinned.split(",")[0].strip().rstrip("/")
    forwarded = request.headers.get("x-forwarded-host")
    if forwarded:
        host = forwarded.split(",")[0].strip()
        proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip() or "https"
        return f"{proto}://{host}"
    return str(request.base_url).rstrip("/")


@router.post("/api/a2a/dispatch")
async def dispatch_rpc(request: Request) -> Response:
    body = await read_rpc(request)
    if body is PARSE_ERROR:
        return json_response(rpc_error(None, -32700, wire("request.body")))
    result = await update_store(
        lambda store: dispatch_a2a(store, {"kind": "dispatch"}, body, {"a2aVersion": request.headers.get("a2a-version")})
    )
    return json_response(result)


@router.get("/api/a2a")
@router.get("/.well-known/agent-card.json")
async def directory_card(request: Request) -> Response:
    origin = _request_origin(request)
    cached = await cached_card(origin, None)
    if cached:
        return json_response(cached)
    store = await commit_store(expire_scores)
    body = dumps(dispatcher_card(origin, store["agents"], store["tasks"], store.get("messages")))
    await store_card(origin, None, body)
    return json_response(body)


@router.post("/api/a2a")
async def directory_rpc(request: Request) -> Response:
    body = await read_rpc(request)
    if body is PARSE_ERROR:
        return json_response(rpc_error(None, -32700, wire("request.body")))
    result = await update_store(lambda store: dispatch_a2a(store, {"kind": "pool"}, body, {"a2aVersion": request.headers.get("a2a-version")}))
    return json_response(result)


@router.get("/api/a2a/{agent_id}")
async def person_card(agent_id: str, request: Request) -> Response:
    origin = _request_origin(request)
    cached = await cached_card(origin, agent_id)
    if cached:
        return json_response(cached)
    store = await commit_store(expire_scores)
    agent = next((item for item in store["agents"] if item["id"] == agent_id), None)
    if not agent:
        return json_response({"error": wire("agent.missing")}, 404)
    body = dumps(to_agent_card(agent, origin, store["tasks"], store.get("messages")))
    await store_card(origin, agent_id, body)
    return json_response(body)


@router.post("/api/a2a/{agent_id}")
async def person_rpc(agent_id: str, request: Request) -> Response:
    body = await read_rpc(request)
    if body is PARSE_ERROR:
        return json_response(rpc_error(None, -32700, wire("request.body")))
    known = await read_store()
    if not any(item["id"] == agent_id for item in known["agents"]):
        return json_response(rpc_error(None, -32001, wire("agent.missing")))
    result = await update_store(
        lambda store: dispatch_a2a(store, {"kind": "human", "agentId": agent_id}, body, {"a2aVersion": request.headers.get("a2a-version")})
    )
    return json_response(result)
