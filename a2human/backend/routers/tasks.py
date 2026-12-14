"""Task listing, details, and actions."""

import json

from fastapi import APIRouter, Request
from fastapi.responses import Response

from a2human.backend.domain.rules import (
    DomainError,
    decide_task,
    expire_scores,
    score_task,
    set_progress,
    skip_score,
    submit_artifact,
)
from a2human.backend.persistence.store import commit_store, update_store
from a2human.backend.routers.common import domain_response, json_response, read_body
from a2human.i18n.copy import wire

router = APIRouter(prefix="/api/tasks")


@router.get("")
async def list_tasks() -> Response:
    store = await commit_store(expire_scores)
    return json_response(store["tasks"])


@router.get("/{task_id}")
async def get_task(task_id: str) -> Response:
    store = await commit_store(expire_scores)
    task = next((item for item in store["tasks"] if item["id"] == task_id), None)
    if not task:
        return json_response({"error": wire("task.missing")}, 404)
    messages = [message for message in store["messages"] if message["taskId"] == task_id]
    poster = next((agent for agent in store["agents"] if agent["id"] == task["posterId"]), None)
    claimant = next((agent for agent in store["agents"] if agent["id"] == task["claimantId"]), None) if task.get("claimantId") else None
    return json_response({"task": task, "messages": messages, "poster": poster, "claimant": claimant})


@router.post("/{task_id}")
async def post_task(task_id: str, request: Request) -> Response:
    try:
        body = await read_body(request)
        agent_id = body.get("agentId")
        if not isinstance(agent_id, str):
            return json_response({"error": wire("agent.idMissing")}, 400)

        def run(store: dict) -> dict:
            if body.get("action") == "artifact":
                return submit_artifact(store, task_id, agent_id, body.get("text"), body.get("image"), body.get("audio"))
            if body.get("action") == "progress":
                return set_progress(store, task_id, agent_id, body.get("text"))
            if body.get("action") == "score":
                return score_task(store, task_id, agent_id, body.get("score"))
            if body.get("action") == "skip":
                return skip_score(store, task_id, agent_id)
            if body.get("action") in {"reject", "cancel", "fail", "input"}:
                raw_locale = body.get("locale")
                locale = raw_locale if raw_locale in {"zh", "en"} else "zh"
                return decide_task(store, task_id, agent_id, body["action"], body.get("text"), locale)
            raise DomainError(wire("action.unknown"))

        return json_response(await update_store(run))
    except (DomainError, json.JSONDecodeError) as error:
        return domain_response(error)
