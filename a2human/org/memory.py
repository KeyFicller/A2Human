"""Organizational shared memory, temporal conflict resolution, and capability profiling.

Uses a lightweight deterministic hash-embedding by default so local runs and CI
trajectory evaluations need zero external API keys, while keeping the ``embedding``
column compatible with dense LLM embeddings (e.g. OpenAI / pgvector).
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from a2human.org.guardrails import redact_pii

_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]")
EMBEDDING_DIM = 64


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def embed_text(text: str, dim: int = EMBEDDING_DIM) -> list[float]:
    """Compute a normalized token + bigram + char-trigram hashed embedding."""
    tokens = _TOKEN_RE.findall(text.lower())
    if not tokens:
        return [0.0] * dim
    features = list(tokens)
    features.extend(f"{tokens[i]}_{tokens[i + 1]}" for i in range(len(tokens) - 1))
    for tok in tokens:
        if len(tok) >= 4 and tok.isascii():
            features.extend(f"tri:{tok[i:i + 3]}" for i in range(len(tok) - 2))
    vec = [0.0] * dim
    for feat in features:
        digest = hashlib.sha256(feat.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:4], "big") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        return vec
    return [round(v / norm, 6) for v in vec]


async def embed_text_async(text: str) -> list[float]:
    """Call an OpenAI-compatible /embeddings endpoint when configured, else fallback locally."""
    base_url = os.environ.get("ORG_LLM_BASE_URL", "").strip().rstrip("/")
    api_key = os.environ.get("ORG_LLM_API_KEY", "").strip()
    embed_model = os.environ.get("ORG_EMBED_MODEL", "").strip()
    if base_url and api_key and embed_model:
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    f"{base_url}/embeddings",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={"model": embed_model, "input": text},
                )
                resp.raise_for_status()
                data = resp.json()["data"][0]["embedding"]
                if isinstance(data, list) and data:
                    return [float(x) for x in data]
        except Exception:
            pass
    return embed_text(text)


def cosine_similarity(a: list[float] | None, b: list[float] | None) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def search_memories(
    memories: list[dict[str, Any]],
    query: str,
    scope: str | None = None,
    top_k: int = 5,
    min_score: float = 0.25,
    now: datetime | None = None,
    query_embedding: list[float] | None = None,
    org_id: str | None = None,
) -> list[dict[str, Any]]:
    """Retrieve active (non-expired) organizational memories ranked by similarity and tenant scope."""
    current = now or _now_utc()
    query_vec = query_embedding if query_embedding is not None else embed_text(query)
    hits: list[dict[str, Any]] = []
    for item in memories:
        if org_id is not None and (item.get("orgId") or "default") != org_id:
            continue
        if scope and item.get("scope") != scope:
            continue
        valid_until = item.get("validUntil")
        if isinstance(valid_until, datetime) and valid_until <= current:
            continue
        if isinstance(valid_until, str):
            try:
                if datetime.fromisoformat(valid_until) <= current:
                    continue
            except ValueError:
                pass
        emb = item.get("embedding") or embed_text(item.get("content", ""))
        sim = cosine_similarity(query_vec, emb)
        if sim >= min_score:
            hits.append({**item, "similarity": round(sim, 4)})
    hits.sort(key=lambda m: m["similarity"], reverse=True)
    return hits[:top_k]


def distill_memory(
    run_id: str,
    goal: str,
    final_output: str,
    participants: list[dict[str, Any]],
    avg_score: float | None,
    scope: str = "org",
    existing_memories: list[dict[str, Any]] | None = None,
    supersede_threshold: float = 0.85,
    now: datetime | None = None,
    content_embedding: list[float] | None = None,
    org_id: str = "default",
) -> tuple[dict[str, Any], list[str]]:
    """Create a new distilled organizational memory (PII-redacted) and return superseded IDs."""
    current = now or _now_utc()
    clean_goal, _ = redact_pii(goal.strip())
    clean_output, _ = redact_pii(final_output.strip())
    content = f"Goal: {clean_goal}\nConsensus: {clean_output}"
    vec = content_embedding if content_embedding is not None else embed_text(content)
    superseded_ids: list[str] = []
    for old in existing_memories or []:
        if (old.get("orgId") or "default") != org_id:
            continue
        if old.get("scope") != scope or old.get("validUntil") is not None:
            continue
        old_vec = old.get("embedding") or embed_text(old.get("content", ""))
        if cosine_similarity(vec, old_vec) >= supersede_threshold:
            superseded_ids.append(old["id"])

    record = {
        "id": str(uuid.uuid4()),
        "orgId": org_id,
        "scope": scope,
        "content": content,
        "embedding": vec,
        "provenance": {
            "runId": run_id,
            "participants": participants,
            "avgScore": avg_score,
        },
        "validUntil": None,
        "createdAt": current.isoformat(),
    }
    return record, superseded_ids


def should_distill_memory(
    delivered_count: int,
    total_subtasks: int,
    avg_score: float | None,
    conflict_detected: bool,
    arbitrated_by_human: bool,
    injection_detected: bool = False,
) -> bool:
    """Memory Poisoning Guard: block poisoned, unresolved, or low-confidence runs from org memory."""
    if injection_detected:
        return False
    if delivered_count <= 0 or total_subtasks <= 0:
        return False
    if (delivered_count / total_subtasks) < 0.5:
        return False
    if conflict_detected and not arbitrated_by_human:
        return False
    if avg_score is not None and avg_score < 3.5:
        return False
    return True


def update_capability_weight(
    weights: dict[str, float] | None,
    skill: str,
    score: int,
    alpha: float = 0.35,
) -> dict[str, float]:
    """Update a node's skill specialization score (0.0..1.0) via EMA."""
    updated = dict(weights or {})
    normalized = max(0.0, min(1.0, float(score) / 5.0))
    prev = updated.get(skill)
    if prev is None:
        updated[skill] = round(normalized, 4)
    else:
        updated[skill] = round(alpha * normalized + (1.0 - alpha) * float(prev), 4)
    return updated


def reap_stale_cs_agents(
    store: dict[str, Any],
    timeout_seconds: int = 45,
    now: datetime | None = None,
) -> list[str]:
    """Mark CS Personal Agents whose heartbeat has expired as off-duty."""
    current = now or _now_utc()
    cutoff = current - timedelta(seconds=timeout_seconds)
    reaped: list[str] = []
    for agent in store["agents"]:
        if agent.get("nodeType") != "agent_cs" or not agent.get("available"):
            continue
        raw_hb = agent.get("lastHeartbeatAt")
        if not isinstance(raw_hb, str):
            agent["available"] = False
            reaped.append(agent["id"])
            continue
        try:
            hb = datetime.fromisoformat(raw_hb)
            if hb.tzinfo is None:
                hb = hb.replace(tzinfo=timezone.utc)
        except ValueError:
            agent["available"] = False
            reaped.append(agent["id"])
            continue
        if hb < cutoff:
            agent["available"] = False
            reaped.append(agent["id"])
    return reaped
