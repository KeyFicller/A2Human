"""WebSocket reverse-relay gateway for client-side (CS) Personal Agents behind NAT."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from a2human.backend.domain.rules import (
    DomainError,
    register_cs_agent,
    set_cs_heartbeat,
    submit_artifact,
)
from a2human.backend.org.access import authorize_request
from a2human.backend.persistence.bus import (
    notify,
    publish_reconciler_wakeup,
    subscribe_agent_events,
)
from a2human.backend.persistence.store import update_store

router = APIRouter()


@router.websocket("/api/ws/agent")
async def cs_agent_relay(websocket: WebSocket) -> None:
    token = websocket.query_params.get("token")
    org_id = websocket.query_params.get("org_id")
    ok, _bound_org = authorize_request(token, org_id)
    if not ok:
        await websocket.close(code=4401)
        return
    await websocket.accept()
    agent_id: str | None = None
    push_task: asyncio.Task[None] | None = None

    async def _push_loop(target_id: str) -> None:
        async for raw_frame in subscribe_agent_events(target_id):
            await websocket.send_text(raw_frame)

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                frame: dict[str, Any] = json.loads(raw)
            except json.JSONDecodeError:
                await websocket.send_json({"type": "error", "message": "invalid json"})
                continue

            msg_type = frame.get("type")
            if msg_type == "register":
                try:
                    agent = await update_store(lambda store: register_cs_agent(store, frame))
                except DomainError as error:
                    await websocket.send_json({"type": "error", "message": str(error)})
                    continue
                agent_id = agent["id"]
                if push_task is not None:
                    push_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await push_task
                push_task = asyncio.create_task(_push_loop(agent_id))
                await websocket.send_json({"type": "registered", "agentId": agent_id})
                continue

            if not agent_id:
                await websocket.send_json({"type": "error", "message": "register required"})
                continue

            if msg_type == "ping":
                await update_store(lambda store: set_cs_heartbeat(store, agent_id, True))
                await websocket.send_json({"type": "pong"})
            elif msg_type == "task.result":
                task_id = frame.get("taskId")
                if not isinstance(task_id, str) or not task_id:
                    await websocket.send_json({"type": "error", "message": "taskId required"})
                    continue
                try:
                    await update_store(
                        lambda store: submit_artifact(
                            store,
                            task_id,
                            agent_id,
                            frame.get("text"),
                            frame.get("image"),
                            frame.get("audio"),
                        )
                    )
                    await notify([task_id], True)
                    await websocket.send_json({"type": "task.ack", "taskId": task_id})
                except DomainError as error:
                    await websocket.send_json({"type": "error", "taskId": task_id, "message": str(error)})
            else:
                await websocket.send_json({"type": "error", "message": f"unknown frame type: {msg_type}"})
    except WebSocketDisconnect:
        pass
    finally:
        if push_task is not None:
            push_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await push_task
        if agent_id:
            with contextlib.suppress(Exception):
                await update_store(lambda store: set_cs_heartbeat(store, agent_id, False))
                await publish_reconciler_wakeup(f"cs_disconnect:{agent_id}")
