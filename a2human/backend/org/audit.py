"""Audit export and webhook delivery for organization runs."""

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

import httpx

from a2human.utils.jsonutil import dumps as wire_dumps


def build_audit_dossier(run_dict: dict[str, Any]) -> dict[str, Any]:
    """Build an audit record with a reproducible content hash.

    Args:
        run_dict: Serialized run containing its plan, subtasks and outcome.

    Returns:
        The wire-normalized audit fields, generation timestamp and SHA-256 digest. The
        digest excludes the generation timestamp.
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
    """Send one best-effort event notification.

    Args:
        webhook_url: HTTP or HTTPS destination, or None to skip delivery.
        event_type: Event name used in the envelope and card title.
        payload: Run details to include in the notification.

    Returns:
        True for a response below status 400. Missing destinations and failed requests
        return False.
    """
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
