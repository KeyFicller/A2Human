"""Deterministic Policy-as-Code engine, audit dossier builder, and webhook push helper."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any

import httpx

from a2human.utils.jsonutil import dumps as wire_dumps

_HIGH_RISK_RE = re.compile(
    r"(?i)\b(prod|production|rollout|deploy|deployment|payment|refund|billing|migration|failover|delete|drop)\b"
    r"|(?:生产|发布|上线|支付|退款|账单|迁移|切换|删库|审批)"
)


def evaluate_policy(goal: str) -> dict[str, Any]:
    """Deterministically evaluate risk tier and hard guardrails for an organizational goal."""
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
    """Deterministically guarantee required human sign-off stages regardless of LLM output."""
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


def build_audit_dossier(run_dict: dict[str, Any]) -> dict[str, Any]:
    """Build a self-contained, tamper-evident compliance audit dossier with stable SHA-256 hash.

    Normalizes numbers via ``a2human.utils.jsonutil.dumps`` before hashing so ``1.0`` vs ``1``
    never drifts between wire JSON and client-side re-hashing, and excludes ``generatedAt``
    from the hash so repeated exports of the same run yield an identical fingerprint.
    """
    dag_plan = run_dict.get("dagPlan") or {}
    body = {
        "schemaVersion": "a2human.audit.v1",
        "orgId": run_dict.get("orgId", "default"),
        "runId": run_dict.get("id"),
        "callerId": run_dict.get("callerId"),
        "goal": run_dict.get("goal"),
        "status": run_dict.get("status"),
        "createdAt": run_dict.get("createdAt"),
        "updatedAt": run_dict.get("updatedAt"),
        "policyDecision": dag_plan.get("policyDecision"),
        "policyEnforcements": dag_plan.get("policyEnforcements") or [],
        "memoryDecision": dag_plan.get("memoryDecision"),
        "memoryHits": run_dict.get("memoryHits") or [],
        "metrics": dag_plan.get("metrics") or {},
        "subtasks": run_dict.get("subtasks") or [],
        "finalOutput": run_dict.get("finalOutput"),
    }
    # Round-trip through wire_dumps so numeric representations match HTTP JSON response verbatim
    wire_normalized = json.loads(wire_dumps(body))
    canonical = json.dumps(wire_normalized, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {
        **wire_normalized,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "integrityHash": f"sha256:{digest}",
    }


async def dispatch_webhook(webhook_url: str | None, event_type: str, payload: dict[str, Any]) -> bool:
    """Best-effort async webhook push (includes Feishu/Slack-compatible card summary)."""
    if not webhook_url or not (webhook_url.startswith("http://") or webhook_url.startswith("https://")):
        return False
    envelope = {
        "event": event_type,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "data": payload,
        "card": {
            "title": f"[A2Human Org] {event_type}",
            "summary": payload.get("goal") or payload.get("finalOutput") or event_type,
            "runId": payload.get("runId"),
            "status": payload.get("status"),
        },
    }
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(webhook_url, json=envelope)
            return resp.status_code < 400
    except Exception:
        return False
