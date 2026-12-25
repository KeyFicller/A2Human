"""Human agent listing, publishing, and updates."""

import json

from fastapi import APIRouter, Request
from fastapi.responses import Response

from a2human.backend.domain.rules import (
    DomainError,
    expire_scores,
    present_agent,
    publish_agent,
    set_availability,
    update_agent,
)
from a2human.backend.persistence.store import commit_store, update_store
from a2human.backend.routers.common import domain_response, json_response, read_body
from a2human.i18n.copy import wire

router = APIRouter(prefix="/api/agents")


@router.get("")
async def list_agents() -> Response:
    store = await commit_store(expire_scores)
    return json_response([present_agent(store, agent) for agent in store["agents"] if agent.get("human")])


@router.post("")
async def create_agent(request: Request) -> Response:
    try:
        body = await read_body(request)
        agent = await update_store(lambda store: publish_agent(store, {"name": body.get("name"), "bio": body.get("bio"), "skills": body.get("skills")}))
        return json_response(agent, 201)
    except (DomainError, json.JSONDecodeError) as error:
        return domain_response(error)


@router.get("/{agent_id}")
async def get_agent(agent_id: str) -> Response:
    store = await commit_store(expire_scores)
    agent = next((item for item in store["agents"] if item["id"] == agent_id), None)
    if not agent:
        return json_response({"error": wire("agent.missing")}, 404)
    return json_response(present_agent(store, agent))


@router.post("/{agent_id}")
async def post_agent(agent_id: str, request: Request) -> Response:
    try:
        body = await read_body(request)

        def run(store: dict) -> dict:
            if isinstance(body.get("available"), bool) and body.get("name") is None:
                return set_availability(store, agent_id, body["available"])
            return update_agent(store, agent_id, {"name": body.get("name"), "bio": body.get("bio"), "skills": body.get("skills")})

        return json_response(await update_store(run))
    except (DomainError, json.JSONDecodeError) as error:
        return domain_response(error)
