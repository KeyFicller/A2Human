#!/usr/bin/env python3
"""CS Personal Agent WebSocket Bridge for A2Human Org.

Connects a member's local Personal Agent (behind NAT) to the A2Human Org server
over an outbound WebSocket (/api/ws/agent), sends periodic heartbeats, receives
1-to-Many subtasks (``task.assign``), executes a local handler, and returns
``task.result``.

Usage:
    pip install websockets
    python scripts/cs_agent_client.py \
        --server ws://127.0.0.1:3848/api/ws/agent \
        --name "Alice Code Agent" \
        --skill code_review \
        --bio "Reviews local PR diffs and architecture notes"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys


async def run_client(server: str, name: str, bio: str, skill: str, agent_id: str | None) -> None:
    try:
        import websockets
    except ImportError:
        print("Install websockets first: pip install websockets", file=sys.stderr)
        sys.exit(1)

    async with websockets.connect(server) as ws:
        register_frame = {
            "type": "register",
            "name": name,
            "bio": bio,
            "skills": [{"name": skill, "description": f"CS Personal Agent skill: {skill}"}],
        }
        if agent_id:
            register_frame["agentId"] = agent_id
        await ws.send(json.dumps(register_frame, ensure_ascii=False))

        async def heartbeat_loop() -> None:
            while True:
                await asyncio.sleep(10)
                await ws.send(json.dumps({"type": "ping"}))

        hb_task = asyncio.create_task(heartbeat_loop())
        try:
            async for raw in ws:
                frame = json.loads(raw)
                msg_type = frame.get("type")
                if msg_type == "registered":
                    print(f"[CS Bridge] Online as agentId={frame['agentId']} (skill={skill})")
                elif msg_type == "pong":
                    continue
                elif msg_type == "task.assign":
                    task_id = frame["taskId"]
                    brief = frame.get("brief", "")
                    print(f"[CS Bridge] Received task {task_id}: {brief}")
                    # Replace this line with your local Personal Agent / MCP / LLM invocation
                    answer = f"[{name}] Completed local analysis for: {brief}"
                    await ws.send(json.dumps({"type": "task.result", "taskId": task_id, "text": answer}, ensure_ascii=False))
                elif msg_type == "task.ack":
                    print(f"[CS Bridge] Delivery acknowledged for task {frame['taskId']}")
                elif msg_type == "error":
                    print(f"[CS Bridge] Server error: {frame}", file=sys.stderr)
        finally:
            hb_task.cancel()


def main() -> None:
    parser = argparse.ArgumentParser(description="Connect a local Personal Agent to A2Human Org.")
    parser.add_argument("--server", default="ws://127.0.0.1:3848/api/ws/agent")
    parser.add_argument("--name", default="Personal Agent")
    parser.add_argument("--bio", default="Local CS Personal Agent")
    parser.add_argument("--skill", default="code_review")
    parser.add_argument("--agent-id", default=None)
    args = parser.parse_args()
    asyncio.run(run_client(args.server, args.name, args.bio, args.skill, args.agent_id))


if __name__ == "__main__":
    main()
