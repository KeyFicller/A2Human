"""Risk classification and plan constraints."""

import json
import re
from importlib.resources import files
from typing import Any

ORG_TERMS = json.loads(files("a2human.agent").joinpath("terms.json").read_text(encoding="utf-8"))

_HIGH_RISK_RE = re.compile(
    r"(?i)\b(prod|production|rollout|deploy|deployment|payment|refund|billing|migration|failover|delete|drop)\b"
    + "|(?:" + "|".join(map(re.escape, ORG_TERMS["highRiskGoals"])) + ")"
)


def evaluate_policy(goal: str) -> dict[str, Any]:
    """Classify the goal before considering a stored answer.

    Args:
        goal: User objective to scan for configured risk terms.

    Returns:
        Risk tier, matching terms and rules governing memory reuse and human review.
    """
    matches = sorted({m.group(0).lower() for m in _HIGH_RISK_RE.finditer(goal or "")})
    is_high_risk = bool(matches)
    if is_high_risk:
        return {
            "riskTier": "high",
            "allowMemoryContainment": False,
            "requireHumanSignoff": True,
            "matchedKeywords": matches,
            "matchedRules": [
                "HIGH_RISK_DISABLE_MEMORY_SHORTCIRCUIT",
                "HIGH_RISK_REQUIRE_HUMAN_SIGNOFF",
            ],
        }
    return {
        "riskTier": "standard",
        "allowMemoryContainment": True,
        "requireHumanSignoff": False,
        "matchedKeywords": [],
        "matchedRules": ["STANDARD_POLICY"],
    }


def enforce_policy_on_dag(
    subtasks: list[dict[str, Any]],
    policy: dict[str, Any],
    skills_catalog: list[dict[str, Any]],
    goal: str,
    run_id: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Append a human review step when policy requires one and a reviewer is available.

    Args:
        subtasks: Verified steps with stage indices.
        policy: Policy decision for the current goal.
        skills_catalog: Available skills and their supported node types.
        goal: Objective shown to the reviewer.
        run_id: Identifier used to scope the review task key.

    Returns:
        The plan and a list of actions. When no reviewer is online the plan is unchanged
        and the actions include a warning.
    """
    enforced_actions: list[str] = []
    if not policy.get("requireHumanSignoff"):
        return subtasks, enforced_actions

    has_bs = any(st.get("preferredNodeType") == "human_bs" for st in subtasks)
    if has_bs:
        return subtasks, enforced_actions

    bs_skill = next((c for c in skills_catalog if "human_bs" in (c.get("nodeTypes") or [])), None)
    if not bs_skill:
        enforced_actions.append("POLICY_WARNING_NO_ONLINE_BS_HUMAN")
        return subtasks, enforced_actions

    next_idx = len(subtasks)
    upstream_indices = [int(st["index"]) for st in subtasks]
    subtasks = list(subtasks) + [
        {
            "index": next_idx,
            "skill": bs_skill["skill"],
            "brief": f"[Policy-Enforced Human Sign-Off] Review upstream evidence and approve/reject: {goal}",
            "preferredNodeType": "human_bs",
            "slaSeconds": 60,
            "dependsOn": upstream_indices,
            "idempotencyKey": f"{run_id}:{next_idx}:{bs_skill['skill']}",
        }
    ]
    enforced_actions.append(f"INJECTED_HUMAN_SIGNOFF:{bs_skill['skill']}")
    return subtasks, enforced_actions
