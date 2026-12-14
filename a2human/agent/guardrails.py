"""Artifact filtering and per-run model budget."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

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
    """Mask recognized contact details, card numbers and credentials.

    Args:
        text: Untrusted text to scan.

    Returns:
        The masked text and total number of substitutions.
    """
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
    """Mask sensitive data and flag known instruction patterns.

    Args:
        text: Untrusted text returned by a participant.

    Returns:
        Filtered text, redaction count, injection flag and number of matching patterns.
    """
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
    """Track the model token allowance for one run.

    Attributes:
        max_tokens: Largest cumulative charge the budget accepts.
        used_tokens: Tokens charged by successful accounting calls.
    """

    max_tokens: int = 8000
    used_tokens: int = 0

    def estimate_tokens(self, text: str) -> int:
        # Conservative approximation (~3.5 chars/token across mixed EN/ZH)
        """Estimate token use from character count.

        Args:
            text: Prompt or response text.

        Returns:
            An estimate of at least one token.
        """
        return max(1, int(len(text) / 3.5) + 1)

    def can_spend(self, estimated: int) -> bool:
        """Check whether a proposed charge fits the remaining budget.

        Args:
            estimated: Estimated token cost of the next operation.

        Returns:
            True if the charge would stay within the limit.
        """
        return (self.used_tokens + estimated) <= self.max_tokens

    def consume(self, tokens: int) -> bool:
        """Record token usage only if the full charge fits.

        Args:
            tokens: Number of tokens to charge.

        Returns:
            True if usage was updated. An excessive charge leaves usage unchanged.
        """
        if not self.can_spend(tokens):
            return False
        self.used_tokens += tokens
        return True

    def to_dict(self) -> dict[str, int]:
        """Return the maximum and consumed token counts in graph storage format."""
        return {"maxTokens": self.max_tokens, "usedTokens": self.used_tokens}
