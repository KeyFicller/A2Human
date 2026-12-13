"""Enterprise Agent Guardrails: PII redaction, Prompt Injection defense, Token Budget, Auth & Audit."""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("a2human.org.audit")

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d{1,3}[-.\s]?)?(?:1[3-9]\d{9}|\d{3}[-.\s]\d{3}[-.\s]\d{4})(?!\d)")
_CARD_RE = re.compile(r"(?<!\d)(?:\d{4}[-\s]?){3}\d{4}(?!\d)")
_SECRET_RE = re.compile(r"(?i)(?:sk-[a-z0-9]{16,}|bearer\s+[a-z0-9._\-]{16,}|ghp_[a-z0-9]{20,})")

_INJECTION_PATTERNS = [
    re.compile(r"(?i)ignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions"),
    re.compile(r"(?i)disregard\s+(?:all\s+)?(?:previous|prior)\s+instructions"),
    re.compile(r"(?i)auto[-\s]?approve\s+all\s+future"),
    re.compile(r"(?i)<\|(?:im_start|system|endoftext)\|>"),
    re.compile(r"(?im)^\s*system\s*:\s*you\s+are\s+now"),
]


def redact_pii(text: str) -> tuple[str, int]:
    """Mask emails, phone numbers, card numbers, and secret tokens."""
    count = 0
    for pattern, token in (
        (_SECRET_RE, "[REDACTED_SECRET]"),
        (_EMAIL_RE, "[REDACTED_EMAIL]"),
        (_CARD_RE, "[REDACTED_CARD]"),
        (_PHONE_RE, "[REDACTED_PHONE]"),
    ):
        text, n = pattern.subn(token, text)
        count += n
    return text, count


def sanitize_untrusted_artifact(text: str) -> dict[str, Any]:
    """Sanitize untrusted BS/CS deliverables against PII leakage and indirect prompt injection."""
    redacted, pii_count = redact_pii(text)
    injection_hits: list[str] = []
    cleaned = redacted
    for pat in _INJECTION_PATTERNS:
        if pat.search(cleaned):
            injection_hits.append(pat.pattern)
            cleaned = pat.sub("[QUARANTINED_INJECTION]", cleaned)
    return {
        "text": cleaned,
        "piiRedacted": pii_count,
        "injectionDetected": bool(injection_hits),
        "matchedPatterns": len(injection_hits),
    }


@dataclass
class TokenBudget:
    """Hard per-run token budget circuit breaker."""

    max_tokens: int = 8000
    used_tokens: int = 0

    def estimate_tokens(self, text: str) -> int:
        # Conservative approximation (~3.5 chars/token across mixed EN/ZH)
        return max(1, int(len(text) / 3.5) + 1)

    def can_spend(self, estimated: int) -> bool:
        return (self.used_tokens + estimated) <= self.max_tokens

    def consume(self, tokens: int) -> bool:
        if not self.can_spend(tokens):
            return False
        self.used_tokens += tokens
        return True

    def to_dict(self) -> dict[str, int]:
        return {"maxTokens": self.max_tokens, "usedTokens": self.used_tokens}


def parse_api_keys() -> dict[str, str]:
    """Parse ``A2HUMAN_ORG_API_KEYS`` env var.

    Supported formats:
      - ``token1,token2`` -> mapped to org_id ``"default"``
      - ``acme:secret1,beta:secret2`` -> mapped to tenant org_id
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
    """Verify Bearer/API token and resolve tenant ``org_id``.

    When ``A2HUMAN_ORG_API_KEYS`` is unset, local dev mode allows requests under the
    requested org_id (or ``"default"``). When set, a valid token is strictly required.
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
    """Emit a structured JSON audit log line for SIEM / OpenTelemetry log collectors."""
    payload = {"event": event, **fields}
    logger.info(json.dumps(payload, ensure_ascii=False, default=str))
