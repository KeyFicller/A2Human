"""Production workflow ports against the isolated Postgres and Redis fixtures."""

from a2human.backend.domain.rules import (
    publish_agent,
    register_cs_agent,
    set_availability,
    submit_artifact,
)
from a2human.backend.org.manager import advance_org_run, start_org_run
from a2human.backend.persistence.store import update_store


def _seed(store):
    human = publish_agent(store, {
        "name": "Release lead", "bio": "Review release readiness",
        "skills": [{"name": "risk_review", "description": "Review rollout risks"}],
    })
    set_availability(store, human["id"], True)
    register_cs_agent(store, {
        "name": "Build agent", "bio": "Inspect build results",
        "skills": [{"name": "code_review", "description": "Review changes"}],
    })


async def _deliver(step, text):
    await update_store(lambda store: submit_artifact(store, step["taskId"], step["assignedNodeId"], text))


async def test_persist_resume_and_arbitrate():
    await update_store(_seed)
    run = await start_org_run("Review billing rollout")
    run_id = run["id"]
    pending = await advance_org_run(run_id)
    steps = sorted(pending["subtasks"], key=lambda st: st["stageIndex"])
    assert [st["status"] for st in steps] == ["working", "blocked"]
    await _deliver(steps[0], "Approve: integration checks passed.")
    review = await advance_org_run(run_id)
    human = next(st for st in review["subtasks"] if st["nodeType"] == "human_bs")
    assert "integration checks passed" in human["brief"]
    await _deliver(human, "Reject: rollback drill still pending.")
    conflict = await advance_org_run(run_id)
    assert conflict["status"] == "dispatching"
    arbitration = next(st for st in conflict["subtasks"] if st["idempotencyKey"].endswith(":arbitration"))
    await _deliver(arbitration, "Reject: wait for the rollback drill.")
    done = await advance_org_run(run_id)
    assert done["status"] == "completed"
    assert done["dagPlan"]["metrics"]["arbitratedByHuman"] is True
    repeated = await advance_org_run(run_id)
    assert repeated["finalOutput"] == done["finalOutput"]
    assert len(repeated["subtasks"]) == 3


def test_arbitration_cannot_fail_over_to_a_machine():
    from datetime import datetime, timezone

    from a2human.backend.org.market_bridge import sync_reroute_and_unlock
    from a2human.backend.persistence.models import OrgSubtaskRow

    now = datetime.now(timezone.utc)
    store = {
        "agents": [
            {"id": "lead", "human": True, "available": False},
            {"id": "bot", "nodeType": "agent_cs", "available": True, "skills": [{"name": "risk_review"}]},
        ],
        "tasks": [],
        "messages": [],
    }
    step = OrgSubtaskRow(
        id="review", run_id="run", assigned_node_id="lead", node_type="human_bs",
        skill="risk_review", status="working", idempotency_key="run:arbitration",
        created_at=now, updated_at=now,
    )
    _, events, pushes = sync_reroute_and_unlock(store, "run", "Review", [step], {}, now, 2)
    assert step.status == "timed_out"
    assert not events and not pushes and not store["tasks"]
