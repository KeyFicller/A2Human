"""Unit tests for hybrid BS/CS node registration and dispatch routing."""

from __future__ import annotations

from a2human.backend.domain.dispatch import route_dispatch
from a2human.backend.domain.rules import register_cs_agent, set_cs_heartbeat


def _empty_store() -> dict:
    return {"agents": [], "tasks": [], "messages": []}


def test_register_and_heartbeat_cs_agent() -> None:
    store = _empty_store()
    agent = register_cs_agent(
        store,
        {
            "name": "Local Code Bot",
            "bio": "Runs local repo checks",
            "skills": [{"name": "code_review", "description": "Review PR diffs"}],
            "capabilityWeights": {"code_review": 0.95},
        },
    )
    assert agent["human"] is False
    assert agent["nodeType"] == "agent_cs"
    assert agent["available"] is True
    assert agent["capabilityWeights"]["code_review"] == 0.95

    set_cs_heartbeat(store, agent["id"], available=False)
    assert agent["available"] is False


def test_route_dispatch_supports_cs_capability_weights_and_exclude() -> None:
    store = _empty_store()
    cs_low = register_cs_agent(
        store,
        {
            "agentId": "cs-1",
            "name": "CS One",
            "bio": "First CS agent",
            "skills": [{"name": "triage", "description": "Triage"}],
            "capabilityWeights": {"triage": 0.6},
        },
    )
    cs_high = register_cs_agent(
        store,
        {
            "agentId": "cs-2",
            "name": "CS Two",
            "bio": "Second CS agent",
            "skills": [{"name": "triage", "description": "Triage"}],
            "capabilityWeights": {"triage": 0.95},
        },
    )

    picked = route_dispatch(store, "triage", caller_name="OrgManager", agent_id=None, node_types={"agent_cs"})
    assert picked["id"] == cs_high["id"]

    rerouted = route_dispatch(
        store,
        "triage",
        caller_name="OrgManager",
        agent_id=None,
        node_types={"agent_cs"},
        exclude_ids={cs_high["id"]},
    )
    assert rerouted["id"] == cs_low["id"]
