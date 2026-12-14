"""Run both production graphs with in-memory ports and scripted review results."""

import asyncio
import json
import os
from unittest.mock import patch

from a2human.agent.graph import (
    OrgReconcileState,
    OrgStartState,
    build_reconcile_graph,
    build_start_graph,
)


class ReviewReplay:
    """No database, HTTP server or live model. Only the external effects are fixtures."""

    async def load_context(self, org_id: str):
        return [], [
            {"nodeType": kind, "available": True, "skills": [{"name": skill}]}
            for kind, skill in (("agent_cs", "code_review"), ("human_bs", "risk_review"))
        ]

    async def reinforce_memory_hits(self, hit_ids: list[str]):
        if hit_ids:
            raise AssertionError("Unexpected memory retrieval")

    async def finalize_containment(self, state: OrgStartState):
        raise AssertionError("The rollout must go through review")

    async def fanout_dispatch(self, state: OrgStartState):
        return {"result": state["plan"]}

    async def sync_and_unlock(self, state: OrgReconcileState):
        steps = state["plan_copy"]["subtasks"]
        artifacts = {
            "code_review": "Approve: integration checks passed.",
            "risk_review": "Reject: rollback drill still pending.",
        }
        return {
            "all_done": True,
            "memory_hits": [],
            "delivered_by_stage": {
                step["index"]: {
                    "subtaskId": step["idempotencyKey"],
                    "nodeType": step["preferredNodeType"],
                    "skill": step["skill"],
                    "artifact": artifacts[step["skill"]],
                }
                for step in steps
            },
        }

    async def persist_progress(self, state: OrgReconcileState):
        raise AssertionError("Both fixtures have delivered")

    async def spawn_arbitration(self, state: OrgReconcileState):
        return {"result": {"action": "request_human_arbitration"}}

    async def score_and_finalize(self, state: OrgReconcileState):
        raise AssertionError("Contradictory verdicts require arbitration")


async def replay() -> dict:
    ports = ReviewReplay()
    goal = "Review billing rollout"
    with patch.dict(os.environ, ORG_LLM_BASE_URL=""):
        started = await build_start_graph(ports).ainvoke(
            {"run_id": "demo", "org_id": "demo", "goal": goal, "max_tokens": 8000},
            config={"configurable": {"thread_id": "demo-start"}},
        )
        plan = started["result"]
        reconciled = await build_reconcile_graph(ports).ainvoke(
            {"run_id": "demo", "goal": goal, "plan_copy": plan},
            config={"configurable": {"thread_id": "demo-review"}},
        )
    return {
        "mode": "offline",
        "goal": goal,
        "risk": plan["policyDecision"]["riskTier"],
        "steps": [
            {key: step[key] for key in ("skill", "preferredNodeType", "dependsOn")}
            for step in plan["subtasks"]
        ],
        "artifacts": [item["artifact"] for item in reconciled["delivered_by_stage"].values()],
        "conflictDetected": reconciled["agg"]["conflictDetected"],
        **reconciled["result"],
    }


if __name__ == "__main__":
    print(json.dumps(asyncio.run(replay()), indent=2))
