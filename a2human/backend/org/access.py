"""Tenant authentication and audit logging."""

import json
import logging
import os
from typing import Any

logger = logging.getLogger("a2human.org.audit")


def parse_api_keys() -> dict[str, str]:
    """Read organization bindings from A2HUMAN_ORG_API_KEYS.

    Returns:
        A token-to-organization mapping. Comma-separated entries accept org:token or a
        bare token for the default organization.
    """
    raw = os.environ.get("A2HUMAN_ORG_API_KEYS", "").strip()
    if not raw:
        return {}
    mapping: dict[str, str] = {}
    for entry in raw.split(","):
        item = entry.strip()
        if not item:
            continue
        if ":" in item:
            org_id, token = item.split(":", 1)
            if org_id.strip() and token.strip():
                mapping[token.strip()] = org_id.strip()
        else:
            mapping[item] = "default"
    return mapping


def authorize_request(token: str | None, requested_org_id: str | None = None) -> tuple[bool, str]:
    """Resolve an organization for an incoming request.

    Args:
        token: Credential extracted from the request.
        requested_org_id: Optional organization requested by the caller.

    Returns:
        An authorization flag and organization ID. With no configured keys, the
        requested or default organization is accepted. Denials return an empty ID.
    """
    keys = parse_api_keys()
    if not keys:
        org_id = requested_org_id.strip() if isinstance(requested_org_id, str) and requested_org_id.strip() else "default"
        return True, org_id
    if not token or token not in keys:
        return False, ""
    bound_org = keys[token]
    if requested_org_id and requested_org_id.strip() and requested_org_id.strip() != bound_org:
        return False, ""
    return True, bound_org


def emit_audit_event(event: str, **fields: Any) -> None:
    """Log one JSON audit record.

    Args:
        event: Event name.
        **fields: Additional JSON fields to include in the record.
    """
    payload = {"event": event, **fields}
    logger.info(json.dumps(payload, ensure_ascii=False, default=str))
